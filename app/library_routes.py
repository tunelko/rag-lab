"""The document library: categories, uploads, indexing and source files."""
import hashlib
import mimetypes
from pathlib import Path
import re
from typing import Annotated, Literal

from fastapi import File, Form, HTTPException, Query as QueryParameter, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import document_library
from document_library import ALLOWED
import document_preview
from library_topics import TopicError


class IndexRequest(BaseModel):
    file: str | None = None


class TopicRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    parent_id: str | None = Field(default=None, max_length=64)


class AssignmentRequest(BaseModel):
    names: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(min_length=1, max_length=500)
    topic_id: str | None = Field(default=None, max_length=64)


class EmptyLibraryRequest(BaseModel):
    confirm: Literal["empty-library"]
    keep_captions: bool = False


def upload_error(status, detail, code, message, extra):
    return JSONResponse({"detail": detail, "error_info": {"code": code, "message": message, "detail": extra}}, status_code=status)


def install_routes(router, service, require_local):
    def archived_evidence(version):
        from document_evidence import EvidenceStore
        try:
            return EvidenceStore(service.config.db.parent / 'evidence-cache.sqlite3').get(version)
        except ValueError:
            raise HTTPException(404, 'Evidencia no disponible.') from None

    # Previously saved chat citations carry a version and resolve within their collection.
    @router.get('/api/knowledge/source')
    def knowledge_source(version: str = QueryParameter(pattern=r'^[a-f0-9]{64}$')):
        return Response(archived_evidence(version)['text'], media_type='text/plain; charset=utf-8')

    @router.get('/api/knowledge/preview')
    def knowledge_preview(version: str = QueryParameter(pattern=r'^[a-f0-9]{64}$')):
        return {'kind': 'text', **archived_evidence(version), 'truncated': False}

    @router.get("/api/figures/{asset}")
    def figure(asset: str):
        if not re.fullmatch(r"[a-f0-9]{64}", asset):
            raise HTTPException(404, "Figura no disponible.")
        path = (service.visual_root / f"{asset}.png").resolve()
        if not path.is_relative_to(service.visual_root.resolve()) or not path.is_file():
            raise HTTPException(404, "Figura no disponible.")
        return FileResponse(path, media_type="image/png")

    @router.get('/api/library')
    def library():
        return service.library()

    @router.post('/api/admin/topics', status_code=201)
    def create_topic(body: TopicRequest):
        try:
            return {'id': service.topics.create(body.name, body.parent_id)}
        except TopicError as error:
            raise HTTPException(409, str(error)) from error

    @router.patch('/api/admin/topics/{topic_id}')
    def rename_topic(topic_id: str, body: TopicRequest):
        if body.parent_id is not None:
            raise HTTPException(422, 'Para organizar documentos, usa la acción Mover.')
        try:
            service.topics.rename(topic_id, body.name)
            return {'ok': True}
        except TopicError as error:
            raise HTTPException(409, str(error)) from error

    @router.delete('/api/admin/topics/{topic_id}')
    def remove_topic(topic_id: str):
        try:
            service.topics.remove(topic_id,existing_names={item['name'] for item in service.list_documents()})
            return {'ok': True}
        except TopicError as error:
            raise HTTPException(409, str(error)) from error

    @router.post('/api/admin/library/assign')
    def assign_documents(body: AssignmentRequest):
        available = {item['name'] for item in service.list_documents()}
        if not set(body.names) <= available:
            raise HTTPException(404, 'Algún documento ya no está disponible. Actualiza la biblioteca.')
        try:
            service.topics.assign(body.names, body.topic_id)
            return {'ok': True, 'assigned': len(set(body.names))}
        except TopicError as error:
            raise HTTPException(409, str(error)) from error

    @router.post('/api/admin/library/empty')
    def empty_library(body: EmptyLibraryRequest, request: Request):
        require_local(request, "La biblioteca solo puede vaciarse desde el propio equipo que ejecuta RAG Local.")
        return service.empty_library(keep_captions=body.keep_captions)

    @router.post("/api/admin/prepare", status_code=202)
    def prepare():
        return service.start("prepare", service.prepare)

    @router.post("/api/admin/index", status_code=202)
    def index(body: IndexRequest | None = None):
        if not service.list_documents():
            raise HTTPException(409, "Añade documentos antes de indexar.")
        name = body.file if body else None
        if name:
            path = (service.documents / name).resolve()
            if not path.is_relative_to(service.documents) or not path.is_file() or path.suffix.lower() not in ALLOWED:
                raise HTTPException(404, "Documento no disponible.")
        preferences=service.settings.get()
        return service.start("index", lambda job_id: service.index(job_id, name,preferences=preferences), document_name=name)

    # Not async: copying and hashing the spooled uploads runs in a worker thread, off the event loop.
    @router.post("/api/admin/upload")
    def upload(files: Annotated[list[UploadFile], File()], auto_index: Annotated[bool, Form()] = True,
               batch_id: Annotated[str, Form()] = "", topic_id: Annotated[str, Form(max_length=64)] = ""):
        if not 1 <= len(files) <= 20:
            raise HTTPException(422, "Selecciona entre 1 y 20 documentos.")
        if topic_id:
            try:
                service.topics.scope(topic_id, [])
            except TopicError as error:
                raise HTTPException(422, str(error)) from error
            if topic_id == 'unassigned':
                raise HTTPException(422, 'Selecciona una categoría o subcategoría como destino.')
        # Validate every name and size before saving any file. Existing documents are never overwritten.
        for file in files:
            name = file.filename or ""
            if Path(name).suffix.lower() not in ALLOWED:
                return upload_error(422, "Formato no compatible.", "UNSUPPORTED_TYPE",
                                    f"Formato no compatible ({Path(name).suffix}).", "PDF, TXT o Markdown.")
            if not document_library.safe_name(name):
                return upload_error(422, "Nombre de archivo no válido.", "INVALID_NAME",
                                    "El nombre contiene caracteres o rutas no válidos.", name)
        total = 0
        for file in files:
            total += file.size
            if file.size > document_library.MAX_FILE or total > document_library.MAX_BATCH:
                return upload_error(413, "Límite: 20 MB por documento y 100 MB por lote.", "FILE_TOO_LARGE",
                                    "Supera el límite de 20 MB por archivo.", file.filename)
        preferences = service.settings.get()
        saved = []
        created = []
        for file in files:
            try:
                name, new = document_library.store_upload(service.documents, file.filename, file.file, file.size)
            except FileExistsError:
                raise HTTPException(409, "Demasiados documentos con el mismo nombre.") from None
            finally:
                file.file.close()
            saved.append(name)
            if new:
                created.append(name)
        if topic_id:
            try:
                # Re-uploading identical content keeps the existing organization.
                service.topics.assign(created, topic_id)
            except TopicError as error:
                raise HTTPException(409, str(error)) from error
        result = {"saved": saved, "document_id": hashlib.sha256(saved[0].encode()).hexdigest()[:24]}
        if auto_index:
            name = saved[0] if len(saved) == 1 else None
            result.update(service.start("index", lambda job_id: service.index(job_id, name,files=frozenset(saved),preferences=preferences),
                document_name=name, document_id=result["document_id"], batch_id=batch_id[:100], bytes=total))
        return result

    def preview_path(file):
        try:
            return document_preview.resolve_document(service.documents, file)
        except (OSError, ValueError):
            raise HTTPException(404, "Documento no disponible.") from None

    @router.get('/api/source/preview')
    def source_preview(file: str, page: int = QueryParameter(default=1, ge=1)):
        path = preview_path(file)
        try:
            return document_preview.describe(path, file, page)
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(422, 'No se puede previsualizar este documento o la página solicitada.') from None

    @router.get('/api/source/page')
    def source_page(file: str, page: int = QueryParameter(default=1, ge=1)):
        path = preview_path(file)
        try:
            return Response(document_preview.render_page(path, page), media_type='image/png')
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(422, 'No se puede previsualizar este documento o la página solicitada.') from None

    @router.get("/api/source")
    def source(file: str):
        path = (service.documents / file).resolve()
        if not path.is_relative_to(service.documents) or not path.is_file() or path.suffix.lower() not in ALLOWED:
            raise HTTPException(404, "Documento no disponible.")
        return FileResponse(path, filename=path.name,
                            content_disposition_type="inline" if path.suffix.lower() == ".pdf" else "attachment",
                            media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
