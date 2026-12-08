"""Laboratory: retrieval evaluation over a frozen copy of the published index."""
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from index_lock import IndexBusyError
import rag
import retrieval_evaluation as lab_eval


class EvaluationRequest(BaseModel):
    model_config = {'extra': 'forbid'}
    content: str = Field(min_length=1, max_length=lab_eval.MAX_BYTES)
    name: str = Field(default='Evaluación', min_length=1, max_length=80)
    fingerprint: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


def install_routes(router, service, require_local):
    def lab_error(error, status=422):
        return JSONResponse({'detail': error.user_message(), 'lab_error': error.public()}, status_code=status)

    def current_corpus():
        return lab_eval.corpus_identity(service.config, rag.published_snapshot(service.config).state)

    def public_evaluation(run):
        if run is None:
            return None
        run.pop('request', None)
        fingerprint = run['report'].get('corpus', {}).get('fingerprint')
        try:
            run['current_corpus'] = (fingerprint == current_corpus()['fingerprint']) if fingerprint else True
            if fingerprint and run['current_corpus']:
                referenced = {hit['file'] for row in run['report'].get('queries', []) for hit in row['context']}
                for name in referenced:
                    path = (service.documents / name).resolve()
                    if (not path.is_relative_to(service.documents) or not path.is_file()
                            or service.fingerprints.digest(path) != run['report']['corpus']['files'][name]['sha256']):
                        run['current_corpus'] = False
                        break
        except (ValueError, OSError, KeyError):
            run['current_corpus'] = False
        return run

    def snapshot_bytes():
        source = service.config.db / f'{service.config.collection}-vectors.sqlite3'
        try:
            return sum(path.stat().st_size for path in (source, Path(str(source) + '-wal')) if path.is_file())
        except OSError:
            return 0

    @router.get('/api/laboratory')
    def laboratory():
        try:
            corpus = current_corpus()
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {'latest': public_evaluation(service.laboratory.latest()),
                'cleanup_pending': service.laboratory.cleanup_marker.is_file(),
                'configuration': service.effective_retrieval().public(),
                'embedding_device': service.config.embedding_device,
                'corpus': {key: corpus[key] for key in ('collection', 'documents', 'published_chunks', 'identity', 'fingerprint')},
                'snapshot_bytes': snapshot_bytes(),
                'limits': {'bytes': lab_eval.MAX_BYTES, 'questions': lab_eval.MAX_QUESTIONS}}

    @router.post('/api/laboratory/validate')
    def validate_evaluation(body: EvaluationRequest):
        try:
            rows, corpus, _ready = service.validate_evaluation(body.content)
            return {'queries': len(rows), 'annotated': sum('evidence' in row for row in rows),
                    'fingerprint': corpus['fingerprint']}
        except lab_eval.LabError as error:
            return lab_error(error)
        except IndexBusyError:
            return lab_error(lab_eval.LabError('busy'), 409)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    def evaluation_queue_error():
        # Called only under service.lock; no document hashing or model loading.
        if service.closed:
            raise HTTPException(503, 'El servidor se está cerrando.')
        active = [job for job in service.jobs.values() if job['status'] in {'queued', 'running'}]
        if any(job['kind'] in {'index', 'evaluation'} for job in active):
            return lab_error(lab_eval.LabError('busy'), 409)
        if len(active) >= 100:
            raise HTTPException(429, 'La cola del servidor está llena.')
        return None

    @router.post('/api/laboratory/runs', status_code=202)
    def start_evaluation(body: EvaluationRequest):
        with service.lock:
            blocked = evaluation_queue_error()
            if blocked is not None:
                return blocked
        # Keep document hashing outside the lock needed for streaming updates.
        try:
            rows, corpus, ready = service.validate_evaluation(body.content)
            if body.fingerprint and body.fingerprint != corpus['fingerprint']:
                raise lab_eval.LabError('changed')
        except lab_eval.LabError as error:
            return lab_error(error)
        except IndexBusyError:
            return lab_error(lab_eval.LabError('busy'), 409)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        with service.lock:
            blocked = evaluation_queue_error()
            if blocked is not None:
                return blocked
            try:
                with rag.held_snapshot(service.config) as published:
                    if lab_eval.corpus_identity(service.config, published.state)['fingerprint'] != corpus['fingerprint']:
                        raise lab_eval.LabError('changed')
                parameters = service.effective_retrieval()
                request = {'configuration': parameters.public(), 'questions': len(rows),
                           'corpus_fingerprint': corpus['fingerprint'], 'files': sorted(ready)}
                identifier = service.laboratory.create(body.name, body.content, request)
            except lab_eval.LabError as error:
                return lab_error(error)
            except IndexBusyError:
                return lab_error(lab_eval.LabError('busy'), 409)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            try:
                result = service.start('evaluation', lambda job: service.evaluate(job, identifier),
                    lab_run_id=identifier, document_name='Laboratorio', question_count=len(rows))
            except HTTPException:
                service.laboratory.discard_unsubmitted(identifier)
                raise
            return {**result, 'run_id': identifier}

    @router.get('/api/laboratory/runs/{identifier}')
    def evaluation_run(identifier: str):
        run = public_evaluation(service.laboratory.get(identifier))
        if run is None:
            raise HTTPException(404, 'El experimento ya no está disponible.')
        return run
