"""Additive job observation, structured errors and cooperative cancellation."""
from concurrent.futures import ThreadPoolExecutor
import logging
from datetime import datetime, timezone
import secrets
import threading
import time

from fastapi import HTTPException


def now():
    return datetime.now(timezone.utc).isoformat()


class JobFailure(RuntimeError):
    def __init__(self, code, message, detail=""):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail


def error_info(exc):
    if isinstance(exc, JobFailure):
        return {"code": exc.code, "message": exc.message, "detail": exc.detail}
    return {"code": "UNEXPECTED", "message": "Error inesperado al procesar el archivo.", "detail": str(exc)}


class JobRuntime:
    """Job records are replaced field by field, never edited in place.

    A value handed to `update` (a list of sources, a metrics dict) must not be mutated afterwards:
    snapshots share it with the live record instead of copying it.
    """

    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-job")
        self.lock = threading.RLock()
        self.jobs = {}
        self.cancels = {}
        self.enqueued_at = {}
        self.active = None
        self.closed = False
        self.activity = []
        # Grows under the lock whenever a job is added, changed or pruned: a cheap cache key for job-derived views.
        self.revision = 0
        # Streamed answer pieces not yet joined into job['answer'], by job id.
        self.streams = {}

    def close(self):
        with self.lock:
            self.closed = True
            for event in self.cancels.values():
                event.set()
        if getattr(self, 'owns_executor', True):
            self.executor.shutdown(wait=True, cancel_futures=True)

    def _settled(self, job_id):
        """The live record with its streamed pieces joined. The caller holds the lock."""
        job = self.jobs[job_id]
        pieces = self.streams.get(job_id)
        if pieces:
            job["answer"] += "".join(pieces)
            pieces.clear()
        return job

    def append_answer(self, job_id, piece):
        """Stream one piece of the answer: O(1), joined when somebody reads the job."""
        with self.lock:
            self.streams.setdefault(job_id, []).append(piece)

    def snapshot(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise HTTPException(404, "La tarea ya no está disponible.")
            return dict(self._settled(job_id))

    def record_job(self, job):
        """Optional history sink; subclasses keep it independent from job execution."""

    def _record_job(self, job):
        try:
            self.record_job(job)
        except Exception:
            logging.getLogger('rag.history').exception('No se han podido guardar las estadísticas de la tarea.')

    def update(self, job_id, **changes):
        with self.lock:
            if "answer" in changes:
                # An explicit answer replaces whatever was streamed before it.
                self.streams.pop(job_id, None)
            old = self._settled(job_id)
            if changes.get("phase") and changes["phase"] != old.get("phase"):
                logger = logging.getLogger("rag.jobs")
                message = f"{old.get('document_name') or changes.get('current_document') or old.get('kind', 'tarea')} · {changes['phase']}"
                logger.log(logging.ERROR if changes.get("status") == "error" else logging.INFO, message)
                self.activity.append({"time": now(), "text": changes["phase"], "document": old.get("document_name", "")})
                self.activity = self.activity[-6:]
            old.update(changes)
            old["updated_at"] = now()
            self.revision += 1
            if 'status' in changes:
                self._record_job(old)

    def start(self, kind, work, **metadata):
        with self.lock:
            if self.closed:
                raise HTTPException(503, "El servidor se está cerrando.")
            active_count = sum(job["status"] in {"queued", "running"} for job in self.jobs.values())
            if active_count >= 100:
                raise HTTPException(429, "La cola del servidor está llena. Espera antes de añadir más documentos.")
            job_id = secrets.token_hex(12)
            if kind == 'graph':
                metadata.setdefault('graph_budget_seconds', 600)
            self.jobs[job_id] = {"id": job_id, "kind": kind, "status": "queued", "state": "queued",
                "phase": "En cola", "stage": "upload" if kind == "index" else kind,
                "progress": 0 if kind == "index" else None, "stage_progress": 0,
                "chunks": 0, "created_at": now(), "updated_at": now(), "answer": "", "sources": [],
                "metrics": {}, "cancel_requested": False, "cancellable": True, **metadata}
            self.cancels[job_id] = threading.Event()
            self.enqueued_at[job_id] = time.perf_counter()
            self.revision += 1
            self._record_job(self.jobs[job_id])
            self.executor.submit(self._run, job_id, work)
            return {"job_id": job_id}

    def cancelled(self, job_id):
        deadline = self.jobs[job_id].get('graph_deadline')
        return self.cancels[job_id].is_set() or (deadline is not None and time.monotonic() >= deadline)

    def check_cancel(self, job_id):
        if self.cancelled(job_id):
            raise InterruptedError("Trabajo cancelado.")

    def cancel(self, job_id):
        with self.lock:
            job = self.snapshot(job_id)
            if job["status"] not in {"queued", "running"}:
                return job
            if job["stage"] == "indexing" and job["status"] == "running":
                raise HTTPException(409, "La escritura del índice ya ha empezado. Espera a que termine.")
            self.cancels[job_id].set()
            self.update(job_id, cancel_requested=True, phase="Cancelando…", cancellable=False)
            if job["status"] == "queued":
                self.update(job_id, status="cancelled", state="cancelled", phase="Cancelado",
                            queue_seconds=round(time.perf_counter() - self.enqueued_at[job_id], 6), elapsed_seconds=0)
            result = self.snapshot(job_id)
        # Outside the runtime lock: controller callbacks acquire their own lock
        # before interacting with the runtime, like timer-based submission does.
        continuation = getattr(self, 'graph_continuation', None)
        if job['status'] == 'queued' and continuation is not None:
            continuation.cancelled_queued(job_id)
        return result

    def list_jobs(self, active=False):
        with self.lock:
            jobs = [dict(self._settled(job_id)) for job_id in self.jobs]
            running = [job for job in jobs if job["status"] in {"queued", "running"}]
            recent = [job for job in jobs if job["status"] not in {"queued", "running"}][-30:]
            return {"jobs": running if active else jobs, "recent": recent, "active_job": self.active}

    def _run(self, job_id, work):
        started = time.perf_counter()
        with self.lock:
            if self.jobs[job_id]["status"] == "cancelled":
                return
            self.active = job_id
        self.update(job_id, status="running", state="processing", phase="Preparando", started_at=now(),
                    queue_seconds=round(started - self.enqueued_at[job_id], 6))
        if self.jobs[job_id].get('graph_budget_seconds'):
            self.update(job_id, graph_deadline=started + self.jobs[job_id]['graph_budget_seconds'])
        try:
            self.check_cancel(job_id)
            result = work(job_id) or {}
            self.check_cancel(job_id)
            self.update(job_id, **result, status="done", state="done", phase="Completado", progress=100,
                        stage_progress=100, cancellable=False, elapsed_seconds=round(time.perf_counter() - started, 2))
        except InterruptedError:
            self.update(job_id, status="cancelled", state="cancelled", phase="Cancelado", cancellable=False,
                        elapsed_seconds=round(time.perf_counter() - started, 2))
        except Exception as exc:
            info = error_info(exc)
            self.update(job_id, status="error", state="error", phase="No se pudo completar",
                        error=info["message"], error_info=info, cancellable=False,
                        elapsed_seconds=round(time.perf_counter() - started, 2))
        finally:
            with self.lock:
                job = self.jobs[job_id]
                status, kind = job['status'], job['kind']
                queue_seconds, elapsed_seconds = job.get('queue_seconds', 0), job.get('elapsed_seconds', 0)
                stages = {key: value for key, value in job.get('metrics', {}).items()
                          if key in {'embedding_setup_seconds', 'vector_search_seconds', 'source_preparation_seconds',
                                     'routing_seconds', 'generation_wall_seconds'}}
                self.active = None
                # Keep active jobs and the last 200 terminal records for browser recovery.
                terminal = [key for key, job in self.jobs.items() if job["status"] not in {"queued", "running"}]
                for key in terminal[:-200]:
                    self.jobs.pop(key, None)
                    self.cancels.pop(key, None)
                    self.enqueued_at.pop(key, None)
                    self.streams.pop(key, None)
                self.revision += 1
            # Numeric diagnostics only: prompts, documents, tokens and credentials are not logged.
            logging.getLogger('rag.performance').info(
                'job_finished id=%s kind=%s status=%s queue_s=%.3f work_s=%.3f stages=%s',
                job_id, kind, status, queue_seconds, elapsed_seconds, stages)
