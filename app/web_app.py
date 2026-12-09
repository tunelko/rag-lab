"""Loopback-only web UI for the local RAG lab. No models are loaded on startup."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import ipaddress
import json
import logging
import mimetypes
import os
import secrets
import time
from urllib.parse import urlsplit
import urllib.request

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import rag
from jobs_runtime import JobFailure, JobRuntime
from settings_store import SettingsStore
import multimodal
import retrieval_pipeline
from server_console import ConsoleBuffer, ConsoleCapture
from hardware_monitor import HardwareMonitor
from file_fingerprints import FileFingerprints
from statistics_store import StatisticsStore, RETENTION
from server_control import validate_host
from library_topics import TopicStore
from index_lock import IndexBusyError, index_writer
import library_reset
from ollama_http import configured_model, ollama_url, open_ollama
from ollama_monitor import OllamaMonitor
from vendor_updates import UpdateCheck
from credential_store import CredentialStore
import generation_providers
from laboratory_store import LaboratoryStore
import retrieval_evaluation as lab_eval
import chat_pipeline
from document_library import ALLOWED, DocumentCatalog
import graph_jobs
import laboratory_routes
import library_routes
import monitor_routes
import query_routes
import settings_routes

# Each module registers its endpoints on its own router: install_routes(router, service, require_local).
ROUTES = (graph_jobs, library_routes, settings_routes, laboratory_routes, monitor_routes, query_routes)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class CollectionRequest(BaseModel):
    model_config = {'extra': 'forbid'}
    id: str
    name: str
    adapter: None = Field(default=None, deprecated=True)


class RagService(JobRuntime):
    def __init__(self, config=None, documents=None):
        self.config = config or rag.Config()
        self.documents = (documents or rag.ROOT / "data" / "documents").resolve()
        self.documents.mkdir(parents=True, exist_ok=True)
        self.embeddings = None
        self.settings = SettingsStore(self.config.db.parent / "settings.json")
        self.credentials = CredentialStore(self.config.db.parent / "credentials.sqlite3")
        self.visual_root = self.config.db.parent / "visual"
        self.capabilities_cache = {}
        self.console = ConsoleBuffer()
        self.statistics_archive = StatisticsStore(self.config.db.parent / 'statistics.sqlite3')
        self.hardware = HardwareMonitor(archive=self.statistics_archive)
        self.fingerprints = FileFingerprints()
        self.topics = TopicStore(self.config.db / f'{self.config.collection}-topics.sqlite3')
        self.laboratory = LaboratoryStore(self.config.db.parent / 'lab')
        self.catalog = DocumentCatalog(self)
        # Resolved at call time, so a replaced ollama_status is the one that is read.
        self.ollama = OllamaMonitor(lambda: self.ollama_status())
        self.updates = UpdateCheck()
        super().__init__()

    def record_job(self, job):
        self.statistics_archive.save_job(job)
        self.laboratory.observe(job)

    def effective_retrieval(self, k=None):
        return retrieval_pipeline.capture_effective(self.config, self.settings.get().k if k is None else k)

    def validate_evaluation(self, content):
        rows = lab_eval.parse_dataset(content)
        if not rag.manifest_path(self.config).is_file():
            raise lab_eval.LabError('no_index')
        with rag.held_snapshot(self.config) as published:
            if not published.ids():
                raise lab_eval.LabError('no_index')
            ready = frozenset(document['name'] for document in self.list_documents() if document['indexed'])
            if not ready:
                raise lab_eval.LabError('no_index')
            eligible = [identifier for record in published.files.values() if record.get('file') in ready
                        for identifier in record.get('ids', [])]
            lab_eval.validate_references(rows, rag.open_store(self.config, None), eligible)
            corpus = lab_eval.corpus_identity(self.config, published.state)
        return rows, corpus, ready

    def evaluate(self, job_id, identifier):
        stored = self.laboratory.get(identifier)
        request = stored['request']
        parameters = retrieval_pipeline.EffectiveRetrieval(**request['configuration'])
        try:
            ready = frozenset(document['name'] for document in self.list_documents() if document['indexed'])
            if ready != frozenset(request['files']):
                raise lab_eval.LabError('changed')
            self.update(job_id, phase='Laboratorio · Copiando el índice publicado', stage='evaluation', progress=None)
            content = self.laboratory.dataset(request['dataset_sha256'])
            with self.laboratory.snapshot(self.config, request['corpus_fingerprint'],
                                         lambda: self.cancelled(job_id),
                                         cleanup_pending=lambda: self.laboratory.mark_cleanup_pending(identifier)) as frozen:
                frozen = replace(frozen, context_chars=parameters.context_chars)
                snapshot_at = utc_now()
                def embeddings():
                    self.check_cancel(job_id)
                    self.update(job_id, phase='Laboratorio · Preparando modelos locales', progress=None)
                    try:
                        return self.get_embeddings()
                    except Exception as error:
                        raise lab_eval.LabError('embeddings') from error
                def scorer():
                    self.check_cancel(job_id)
                    value = parameters.scorer()
                    if parameters.reranker and value is None:
                        raise lab_eval.LabError('reranker')
                    return value
                def save(report):
                    self.laboratory.save_report(identifier, {**report,
                        'configuration': parameters.public(), 'snapshot_at': snapshot_at})
                    done, total = report['summary']['completed'], report['summary']['total']
                    if not self.cancelled(job_id) and done:
                        self.update(job_id, phase=f'Laboratorio · Preguntas evaluadas · {done}/{total}',
                            progress=round(100 * done / total), stage_progress=round(100 * done / total),
                            completed_questions=done)
                lab_eval.evaluate_snapshot(frozen, content, embeddings, k=parameters.k,
                    get_reranker=scorer, rerank_window=parameters.rerank_window,
                    cancelled=lambda: self.cancelled(job_id), on_report=save, files=ready)
            self.check_cancel(job_id)
            return {'lab_run_id': identifier}
        except (lab_eval.LabError, IndexBusyError) as error:
            if isinstance(error, IndexBusyError):
                error = lab_eval.LabError('busy')
            self.laboratory.fail(identifier, {'message': error.user_message(), 'lab_error': error.public()})
            raise JobFailure('LAB_EVALUATION', error.user_message()) from error

    def snapshot(self, job_id):
        try:
            return super().snapshot(job_id)
        except HTTPException as error:
            if error.status_code!=404:raise
            archived=self.statistics_archive.index_job(job_id)
            if archived:return archived
            raise

    def close(self):
        if hasattr(self, 'graph_continuation'):
            self.graph_continuation.close()
        super().close()
        if getattr(self, 'owns_hardware', True):
            self.hardware.stop()
        if getattr(self, 'owns_ollama', True):
            self.ollama.stop()
        self.statistics_archive.close()
        self.credentials.close()

    def get_embeddings(self, download=False):
        if self.embeddings is None:
            self.embeddings = rag.make_embeddings(self.config, allow_download=download)
        return self.embeddings

    def prepare(self, job_id):
        self.update(job_id, phase="Preparando embeddings en CPU · primera descarga si hace falta", stage="prepare", progress=None)
        try:
            self.get_embeddings(download=True)
        except Exception as exc:
            raise JobFailure("EMBEDDINGS_NOT_READY", "El modelo de búsqueda no está preparado.", str(exc)) from exc
        return {"message": "Modelo de búsqueda preparado en CPU."}

    def index(self, job_id, only_file=None, *, files=None, preferences=None, progress_range=(0, 100)):
        progress_start, progress_end = progress_range
        def overall_progress(percent):
            return progress_start + (progress_end - progress_start) * percent / 100
        if only_file or files is not None:
            names = [only_file] if only_file else sorted(files)
            documents = []
            for name in names:
                self.check_cancel(job_id)
                path = (self.documents / name).resolve()
                if path.is_relative_to(self.documents) and path.is_file() and path.suffix.lower() in ALLOWED:
                    documents.append({'name': path.relative_to(self.documents).as_posix()})
        else:
            documents = self.list_documents()
        if not documents:
            raise ValueError("Añade documentos PDF, TXT o Markdown antes de indexar.")
        rag.published_snapshot(self.config)
        self.update(job_id, document_names=[document["name"] for document in documents])
        self.update(job_id, phase="Cargando embeddings en CPU")
        self.update(job_id, stage="chunking", stage_progress=0, progress=progress_start)
        try:
            embeddings = self.get_embeddings(download=True)
        except Exception as exc:
            self.update(job_id, documents=[{"name": document["name"], "chunks": 0,
                "error_info": {"code": "EMBEDDINGS_NOT_READY", "message": "El modelo de búsqueda no está preparado.", "detail": str(exc)}} for document in documents])
            raise JobFailure("EMBEDDINGS_NOT_READY", "El modelo de búsqueda no está preparado.", str(exc)) from exc
        finished = set()
        outcomes = {}

        def observe(**event):
            document = event["document"]
            stage, percent = event["stage"], event["stage_progress"]
            part = percent / 2 if stage == "chunking" else 50 + percent / 2
            if event.get("skipped") or event.get("complete") or stage == "error":
                record = {"name": document, "chunks": event.get("chunks", 0), "skipped": event.get("skipped", False)}
                if stage == "error":
                    record["error_info"] = {"code": event.get("code", "UNEXPECTED"), "message": event.get("error") if event.get("code") == "VISUAL_IMPORT" else "No se ha podido procesar el archivo.", "detail": event.get("error", "")}
                elif not record["chunks"]:
                    record["error_info"] = {"code": "NO_TEXT", "message": "No se ha podido extraer texto: parece un PDF escaneado.", "detail": "El documento no contiene texto extraíble. No hay OCR instalado."}
                outcomes[document] = record
                finished.add(document)
                overall = ((self.snapshot(job_id).get('progress', progress_start) - progress_start) * 100 / max(1, progress_end - progress_start) if stage == 'error'
                           else 100 * len(finished) / len(documents))
            else:
                overall = 100 * (len(finished) + part / 100) / len(documents)
            self.update(job_id, stage=stage, stage_progress=percent, progress=overall_progress(min(overall, 100)),
                phase=("Fragmentando" if stage == "chunking" else "Indexando") + f" · {document}",
                current_document=document, chunks=event.get("chunks", 0), documents=list(outcomes.values()),
                cancellable=stage != "indexing")
            if stage == 'chunking' and percent == 0:
                self.update(job_id, reading_progress=None)

        settings = preferences or self.settings.get()
        reading_document = ''

        def reading_progress(**event):
            self.check_cancel(job_id)
            percent = 100 * event['completed'] / event['total'] if event['total'] else 0
            overall = 100 * (len(finished) + percent / 200) / len(documents)
            phase = (f"Describiendo imágenes en local · página {event['page']}/{event['total']}"
                     if event['phase'] == 'vision' else
                     f"Leyendo PDF · {event['completed']}/{event['total']} páginas procesadas")
            self.update(job_id, stage='chunking', stage_progress=percent, progress=overall_progress(overall),
                        current_document=reading_document, phase=phase, cancellable=True,
                        reading_progress={**event, 'document': reading_document})

        def describe(data, model):
            self.check_cancel(job_id)
            if "vision" not in self.model_capabilities(model):
                raise multimodal.VisualError("Selecciona un modelo visual instalado en Configuración.")
            if not self.snapshot(job_id).get('reading_progress'):
                self.update(job_id, phase="Describiendo imágenes en local con Ollama", cancellable=True)
            return multimodal.describe_image(data, model, ollama_url(), cancelled=lambda: self.cancelled(job_id))

        reader = multimodal.VisualReader(self.visual_root, settings, describe,
                                        lambda: self.cancelled(job_id), progress=reading_progress)

        def loader(path):
            nonlocal reading_document
            reading_document = path.relative_to(self.documents).as_posix()
            if path.suffix.lower() in multimodal.EXTENSIONS:
                if settings.multimodal:
                    return reader.load(path)
                if path.suffix.lower() != ".pdf":
                    raise multimodal.VisualError("Activa el procesamiento multimodal en Configuración para indexar imágenes o exportaciones MinerU.")
            return rag.read_documents(path)

        try:
            summary = rag.ingest(self.config, self.documents, embeddings,
                paths=[self.documents / document["name"] for document in documents], observer=observe,
                cancelled=lambda: self.cancelled(job_id), loader=loader, extensions=ALLOWED,
                policy_for=lambda path: multimodal.policy(settings) if path.suffix.lower() in multimodal.EXTENSIONS else None)
        except IndexBusyError as error:
            raise JobFailure('INDEX_BUSY',str(error)) from error
        self.update(job_id, summary=summary, documents=list(outcomes.values()))
        failures = [item for item in outcomes.values() if item.get("error_info")]
        if failures:
            first = failures[0]["error_info"]
            raise JobFailure(first["code"], first["message"], first["detail"])
        return {"summary": summary, "documents": list(outcomes.values()), "message": "Índice actualizado"}

    def empty_library(self, keep_captions=False):
        """Move the whole library to a dated backup folder and start from an empty one."""
        # The job lock is held throughout, so no upload, index or query can start meanwhile.
        with self.lock:
            if self.closed:
                raise HTTPException(503, "El servidor se está cerrando.")
            continuation = getattr(self, 'graph_continuation', None)
            if continuation is not None and continuation.active_tasks():
                raise HTTPException(409, 'Hay un procesamiento continuo de grafos activo. Páusalo antes de vaciar la biblioteca.')
            if any(job["status"] in {"queued", "running"} for job in self.jobs.values()):
                if any(job['kind'] == 'evaluation' and job['status'] in {'queued', 'running'} for job in self.jobs.values()):
                    raise HTTPException(409, 'Hay un experimento del Laboratorio activo. Cancélalo en Laboratorio antes de vaciar la biblioteca.')
                raise HTTPException(409, "Hay tareas en curso o en cola. Espera a que terminen o cancélalas antes de vaciar la biblioteca.")
            manifest = rag.manifest_path(self.config)
            # Counted from disk: this must also work when the manifest belongs to another configuration.
            names = [path for path in self.documents.rglob("*") if path.is_file() and path.suffix.lower() in ALLOWED]
            if not names and not manifest.exists():
                raise HTTPException(409, "La biblioteca ya está vacía.")
            try:
                chunks = sum(len(item.get("ids", [])) for item in json.loads(manifest.read_text(encoding="utf-8")).get("files", {}).values())
            except (OSError, ValueError, AttributeError):
                chunks = 0
            try:
                with index_writer(self.config):
                    # Include legacy dataset files in an explicit library backup.
                    extra = [self.config.db.parent / name for name in (
                        'knowledge.sqlite3', 'knowledge.sqlite3-wal', 'knowledge.sqlite3-shm',
                        'evidence-cache.sqlite3', 'evidence-cache.sqlite3-wal', 'evidence-cache.sqlite3-shm',
                        'dataset-status.json', 'managed-documents.json', 'licenses',
                        'graph.sqlite3', 'graph.sqlite3-wal', 'graph.sqlite3-shm'
                    ) if (self.config.db.parent / name).exists()]
                    result = library_reset.empty_library(self.config, self.documents, self.visual_root,
                        self.config.db.parent / "library-backups", keep_captions=keep_captions, extra_paths=extra)
            except IndexBusyError as error:
                raise HTTPException(409, str(error)) from error
            except library_reset.LibraryBusyError as error:
                raise HTTPException(409, f"No se ha vaciado nada: hay un archivo en uso ({error}). Cierra los documentos abiertos y vuelve a intentarlo.") from error
            finally:
                # Also after a failed attempt: a concurrent reader may have seen a half-moved state.
                from vector_store import VectorStore
                VectorStore.clear_cache(self.config.db / f"{self.config.collection}-vectors.sqlite3")
                retrieval_pipeline.clear_catalogs()
                self.fingerprints.clear()
                self._embedding_dimensions = None
                self.catalog.clear()
                self.topics = TopicStore(self.config.db / f"{self.config.collection}-topics.sqlite3")
            path = result["path"]
            logging.getLogger("rag.jobs").info("Biblioteca vaciada · %d documentos y %d fragmentos movidos a %s", len(names), chunks, path.name)
            return {"documents": len(names), "chunks": chunks, "kept_captions": keep_captions,
                    "backup": path.relative_to(rag.ROOT).as_posix() if path.is_relative_to(rag.ROOT) else str(path)}

    def list_documents(self):
        """Every document with its index and job state. Shared with other readers: never edit the result."""
        return self.catalog.list()

    def library(self):
        return self.catalog.library()

    def ollama_status(self):
        base = ollama_url()
        try:
            with open_ollama(base + "/api/tags", timeout=3) as response:
                models = json.load(response).get("models", [])
            with open_ollama(base + "/api/ps", timeout=3) as response:
                loaded = json.load(response).get("models", [])
            names = [item["name"] for item in models if not item["name"].lower().endswith(":cloud")
                     and not item.get("remote_host") and not item.get("remote_model")]
            default = configured_model()
            return {"connected": True, "models": names, "default_model": default if default in names else (names[0] if names else ""),
                    "loaded": [{"name": item.get("name"), "vram_bytes": item.get("size_vram", 0)} for item in loaded]}
        except (OSError, ValueError) as exc:
            return {"connected": False, "models": [], "default_model": "", "loaded": [], "error": str(exc)}

    @property
    def lan_access(self):
        """Whether the server listens beyond loopback, where other machines share this interface."""
        return not getattr(self, 'bind_host', '127.0.0.1').startswith('127.')

    def status(self):
        chunks, visuals = rag.published_snapshot(self.config).totals()
        dimensions=getattr(self,'_embedding_dimensions',None)
        if dimensions is None and chunks:
            try:
                vectors=rag.open_store(self.config,None).get(limit=1,include=['embeddings']).get('embeddings')
                if vectors is not None and len(vectors):
                    dimensions=self._embedding_dimensions=len(vectors[0])
            except (OSError,RuntimeError,ValueError):
                pass
        documents, library = self.catalog.view()
        with self.lock:
            ingestions = [job for job in self.jobs.values() if job['kind'] == 'index']
            ingestion = next((job for job in ingestions if job['status'] == 'running'), None)
            ingestion = ingestion or next((job for job in ingestions if job['status'] == 'queued'), None)
            ingestion = ingestion or (ingestions[-1] if ingestions else None)
            ingestion = self.snapshot(ingestion['id']) if ingestion else None
        pool = getattr(self, 'collection_pool', None)
        global_jobs = pool.active_jobs() if pool is not None else self.list_jobs(active=True)['jobs']
        return {"documents": documents, "document_count": len(documents), "chunk_count": chunks,
                "global_jobs": global_jobs,
                "ingestion": ingestion,
                "features": {"laboratory": True},
                "library": library,
                "server": {"bind_host": getattr(self,'bind_host','127.0.0.1'),
                           "access": 'lan' if self.lan_access else 'loopback',
                           "updates": self.updates.found},
                "collection": self.config.collection, "embedding_model": self.config.embedding_model,
                "embedding_device": self.config.embedding_device, "embedding_loaded": self.embeddings is not None,
                "chunk_size": self.config.chunk_size, "chunk_overlap": self.config.chunk_overlap,
                "embedding_dimensions": dimensions,
                "reranker": retrieval_pipeline.reranker_status(),
                "visual_count": visuals,
                "last_index_at": self.statistics_archive.last_index_time(),
                # The last reading: polling never waits for Ollama.
                "active_job": self.active, "ollama": self.ollama.latest(),
                "activity": self.activity[-6:], "jobs": self.list_jobs(active=True)["jobs"]}

    def model_capabilities(self, model):
        cached = self.capabilities_cache.get(model)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        base = ollama_url()
        request = urllib.request.Request(base + "/api/show", data=json.dumps({"model": model}).encode(), headers={"Content-Type": "application/json"})
        try:
            with open_ollama(request, timeout=5) as response:
                capabilities = json.load(response).get("capabilities", [])
        except (OSError, ValueError):
            capabilities = []
        self.capabilities_cache[model] = (time.monotonic(), capabilities)
        return capabilities

    def preferences(self):
        value = self.settings.get()
        available = self.ollama_status()
        if not value.response_model:
            value.response_model = available["default_model"]
        return {"settings": value.model_dump(), "models": [{"name": name, "vision": "vision" in self.model_capabilities(name)} for name in available["models"]],
                "connected": available["connected"], "providers": generation_providers.provider_info(),
                "credentials": self.credentials.status()}

    def statistics(self, seconds=RETENTION, page=1, per_page=50, ingestion_page=1, query_id=None):
        label='1 día' if seconds==86400 else f'{seconds//86400} días'
        return {"scope": f'Histórico local en disco · últimos {label}. Ejecución y espera en cola por separado.',
                **self.statistics_archive.queries(seconds,page=page,per_page=per_page,query_id=query_id),
                'ingestions':self.statistics_archive.ingestions(seconds,page=ingestion_page,per_page=per_page),
                "visuals": rag.published_snapshot(self.config).totals()[1],
                "diagnostics": {"fingerprints": self.fingerprints.snapshot()}}

    def query(self, job_id, query, document_names=None, scope_label=None, **options):
        return chat_pipeline.run(self, job_id, query, document_names, scope_label, **options)


def create_app(service=None, *, _enable_collections=True, collection_pool=None):
    background_monitor = service is None
    service = service or RagService()
    if _enable_collections:
        from document_collections import CollectionPool
        collection_pool = CollectionPool(service, lambda child, pool: create_app(
            child, _enable_collections=False, collection_pool=pool))
    token = secrets.token_urlsafe(32)

    def require_local_credentials(request: Request, detail="Las credenciales solo pueden administrarse desde el propio equipo que ejecuta RAG Local."):
        host = request.client.host if request.client else ""
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        same_host = host == getattr(service, "bind_host", None)
        if not local and not same_host:
            raise HTTPException(403, detail)

    @asynccontextmanager
    async def lifespan(app):
        service.statistics_archive.mark_interrupted()
        service.laboratory.recover()
        if background_monitor:
            service.hardware.start()
        with ConsoleCapture(service.console):
            if background_monitor:
                # Inside the capture, so that what it finds also reaches the server console.
                service.updates.start()
            try:
                yield
            finally:
                if _enable_collections:
                    collection_pool.close()
                service.close()

    app = FastAPI(title="RAG Local", docs_url=None, redoc_url=None, lifespan=lifespan)
    bind_host=validate_host(os.getenv('RAG_WEB_HOST','127.0.0.1'))
    service.bind_host=bind_host
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver",bind_host])
    app.state.service = service
    app.state.collections = collection_pool

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and (urlsplit(origin).scheme not in {'http','https'} or urlsplit(origin).netloc != request.headers.get("host")):
                return JSONResponse({"detail": "Origen no permitido."}, status_code=403)
            if not secrets.compare_digest(request.headers.get("x-rag-token", ""), token):
                return JSONResponse({"detail": "Recarga esta página antes de continuar."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
        response.headers["Cache-Control"] = "no-store"
        return response

    # Windows takes file types from its registry, where .mjs or .js can be mapped to plain text.
    # A browser refuses to run a module, or to apply a style sheet, served as anything else.
    for extension, kind in ((".js", "text/javascript"), (".mjs", "text/javascript"), (".css", "text/css")):
        mimetypes.add_type(kind, extension)
    app.mount("/assets", StaticFiles(directory=str(rag.ROOT / "web")), name="assets")

    @app.get("/")
    @app.get("/admin")
    @app.get("/biblioteca")
    @app.get("/configuracion")
    @app.get("/estadisticas")
    @app.get("/consola")
    @app.get("/laboratorio")
    @app.get("/grafo")
    def page():
        return FileResponse(rag.ROOT / "web" / "index.html")

    @app.get("/api/session")
    def session():
        return {"token": token}

    @app.get('/api/collections')
    def collections():
        return collection_pool.snapshot(getattr(service, 'collection_key', 'default'))

    @app.post('/api/collections', status_code=201)
    def create_collection(body: CollectionRequest, request: Request):
        require_local_credentials(request, 'Las colecciones solo pueden crearse desde el equipo que ejecuta RAG Local.')
        try:
            return collection_pool.create(body.id, body.name)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    for module in ROUTES:
        router = APIRouter()
        module.install_routes(router, service, require_local_credentials)
        app.include_router(router)

    if _enable_collections:
        from document_collections import CollectionDispatch
        app.add_middleware(CollectionDispatch, pool=collection_pool)
    return app


app = create_app()
