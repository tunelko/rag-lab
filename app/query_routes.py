"""Chat questions and the jobs that answer them."""
from typing import Annotated, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

import chat_pipeline
from credential_store import CredentialError
import generation_providers
import graph_jobs
from library_topics import TopicError
import provider_vision
from query_images import normalize_query_images
import rag


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=3000)


class Query(BaseModel):
    question: str = Field(min_length=1, max_length=6000)
    language: Literal["es", "en"] = "es"
    images: list[Annotated[str, Field(max_length=4*1024**2+100)]] = Field(default_factory=list, max_length=4)
    model: str | None = Field(default=None, max_length=300)
    k: int = Field(default=4, ge=1, le=12)
    search_only: bool = False
    history: list[ChatMessage] = Field(default_factory=list, max_length=6)
    topic_id: str | None = Field(default=None, max_length=64)
    graph_retrieval: bool | None = None


def install_routes(router, service, require_local):
    @router.get("/api/jobs/{job_id}")
    def job(job_id: str):
        return service.snapshot(job_id)

    @router.get("/api/jobs")
    def jobs(active: int = 0, all_collections: int = 0):
        if all_collections:
            return {'jobs': service.collection_pool.active_jobs()}
        return service.list_jobs(active=bool(active))

    @router.delete("/api/jobs/{job_id}")
    def cancel(job_id: str):
        return service.cancel(job_id)

    @router.post("/api/query", status_code=202)
    def query(body: Query, request: Request):
        if not body.question.strip():
            raise HTTPException(422, "Escribe una pregunta.")
        try:
            documents, scope_label = service.topics.scope(body.topic_id, service.list_documents())
        except TopicError as error:
            raise HTTPException(404, str(error)) from error
        # Freeze membership when accepted: moving files while queued cannot broaden a query.
        document_names = frozenset(item['name'] for item in documents)
        settings = service.settings.get()
        if body.graph_retrieval is None:
            body.graph_retrieval = settings.graph_retrieval
        if "search_only" not in body.model_fields_set:
            body.search_only = settings.search_only
        # The route is decided here, once; the queued job follows it.
        plan = chat_pipeline.plan_query(body, settings, document_names)
        if not rag.published_snapshot(service.config).exists and not (plan.catalog or plan.listing or plan.shared):
            store = graph_jobs.graph_store(service)
            if not body.graph_retrieval or not store.path.is_file() or not store.accepted_rows(document_names):
                raise HTTPException(409, "Añade e indexa documentos o modeliza evidencias del grafo antes de consultar.")
        if "k" not in body.model_fields_set:
            body.k = settings.k
        if body.images:
            if body.search_only or plan.catalog:
                raise HTTPException(422,'Las imágenes adjuntas necesitan una consulta con generación, no solo recuperación o inventario.')
            try:
                body.images=normalize_query_images(body.images,settings.max_images)
            except ValueError as error:
                raise HTTPException(422,str(error)) from error
        provider_key = None
        cloud = settings.response_provider != 'ollama'
        if cloud and service.lan_access and plan.needs_model(body):
            # On a LAN bind the session token is readable by any peer: a stored cloud key answers only its own machine.
            require_local(request, 'Las respuestas con un proveedor en la nube solo pueden pedirse desde el propio equipo '
                                   'que ejecuta RAG Local. Desde la red, usa Ollama local o la búsqueda sin generación.')
        # General enumerations only need provider credentials after looking for typed catalogue records.
        if cloud and plan.needs_model(body) and not plan.defers_provider():
            if not settings.external_model.strip() and not (body.images and settings.external_vision_model):
                raise HTTPException(422, 'Escribe el identificador exacto del modelo externo en Configuración.')
            try:
                provider_key = service.credentials.get(settings.response_provider)
                if body.images:
                    generation_providers.require_vision_model(settings.response_provider, settings.external_vision_model, provider_key)
                    limit = provider_vision.image_limit(settings.response_provider, settings.external_vision_model)
                    if len(body.images) > limit:
                        raise HTTPException(422, f'El modelo visual admite como máximo {limit} imágenes por consulta.')
            except CredentialError as error:
                raise HTTPException(409, str(error)) from error
            except generation_providers.ProviderError as error:
                raise HTTPException(422, str(error)) from error
        captured = service.effective_retrieval(body.k)
        return service.start("query", lambda job_id: service.query(job_id, body, document_names, scope_label,
                             preferences=settings, provider_key=provider_key, retrieval_configuration=captured, plan=plan),
                             question=body.question, search_only=body.search_only, k=body.k, language=body.language,
                             image_count=len(body.images), topic_id=body.topic_id, scope_label=scope_label)
