"""A chat question, stage by stage: route, retrieve, build the prompt, generate.

The route is decided once, when the question is accepted, and travels with the queued job.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import os
from pathlib import Path
import re
import time
from urllib.parse import quote

from credential_store import CredentialError
import generation_providers
from global_answers import GlobalAnswer
import graph_engine
import graph_jobs
from jobs_runtime import JobFailure
from library_queries import Intent, catalog_answer, global_retrieve, query_intent, tokens
from list_queries import ListRequest, enumerate_items, list_request
from localization import text as localized
from model_routing import asks_for_vision, select_external_model, select_model
import prompts
import provider_vision
import rag
import retrieval_pipeline
from shared_queries import named_comparison, shared_answer, wants_intersection
from source_locations import pdf_page_label


@dataclass(frozen=True)
class QueryPlan:
    intent: Intent
    listing: ListRequest | None  # an enumeration to try before retrieval
    shared: bool                 # what two sources have in common, answered from both sides
    graph: bool                  # graph retrieval requested, by the query or by the settings

    @property
    def catalog(self):
        """An inventory question, answered from the library register without a model."""
        return self.intent.mode.startswith('catalog_')

    @property
    def whole_library(self):
        return self.intent.mode == 'global'

    def needs_model(self, query):
        """Whether an answer model may run; an enumeration decides that only after reading the catalogue."""
        return not (query.search_only or self.catalog)

    def defers_provider(self):
        return self.listing is not None and not self.shared


def plan_query(query, settings, document_names=()):
    """The route of a question: a pure function of the question, its options and the documents in scope."""
    graph = settings.graph_retrieval if query.graph_retrieval is None else query.graph_retrieval
    generates_text = not query.search_only and not query.images
    return QueryPlan(
        intent=query_intent(query.question),
        listing=list_request(query.question) if generates_text else None,
        shared=bool(generates_text and graph and (
            wants_intersection(query.question) or named_comparison(query.question, document_names))),
        graph=bool(graph))


@dataclass
class Turn:
    """What every stage of one question shares."""
    service: object
    job_id: str
    query: object
    settings: object
    plan: QueryPlan
    parameters: object   # retrieval parameters captured when the question was accepted
    documents: list      # documents in scope, with their current index state
    scope: dict          # scope facts recorded with every outcome
    scope_label: str | None
    provider_key: str | None
    started: float

    def cancelled(self):
        return self.service.cancelled(self.job_id)


def run(service, job_id, query, document_names=None, scope_label=None, *, preferences=None, provider_key=None,
        retrieval_configuration=None, plan=None):
    started = time.perf_counter()
    settings = preferences or service.settings.get()
    plan = plan or plan_query(query, settings, document_names or ())
    if plan.shared:
        files = document_names if document_names is not None else {item['name'] for item in service.list_documents()}
        answer = shared_answer(service, job_id, query, files, settings, provider_key)
        if answer is not None:
            answer['metrics']['scope_label'] = scope_label
            return answer
    parameters = retrieval_configuration or service.effective_retrieval(query.k)
    documents = service.list_documents()
    if document_names is not None:
        documents = [item for item in documents if item['name'] in document_names]
    scope = {'topic_id': query.topic_id, 'scope_label': scope_label, 'scope_documents': len(documents)}
    if plan.catalog:
        service.update(job_id, phase='Consultando el registro real de la biblioteca')
        answer, metrics = catalog_answer(documents, plan.intent.mode, language=query.language)
        return {'answer': answer, 'sources': [], 'metrics': {**metrics, **scope}}
    if plan.listing:
        result = enumerate_items(service, job_id, query, plan.listing, documents, settings, provider_key)
        if result is not None:
            result['metrics'].update(scope)
            return result
    turn = Turn(service, job_id, query, settings, plan, parameters, documents, scope, scope_label, provider_key, started)
    hits, timings, trace, outcome = retrieve(turn)
    if outcome is not None:
        return outcome
    stage_started = time.perf_counter()
    prompt, sources, images = build_prompt(turn, hits, trace)
    retrieval_seconds = round(time.perf_counter() - started, 2)
    timings["source_preparation_seconds"] = round(time.perf_counter() - stage_started, 6)
    service.update(job_id, sources=sources, metrics={"retrieval_seconds": retrieval_seconds, **timings})
    if query.search_only:
        return {"answer": localized('answer.search_only', query.language), "sources": sources,
                "metrics": {"retrieval_seconds": retrieval_seconds, **timings, "routing_mode": "search_only",
                            "routing_reason": localized('answer.search_only_reason', query.language)}}
    return generate(turn, prompt, hits[:len(sources)], sources, images, timings, retrieval_seconds)


def retrieve(turn):
    """Evidence for the question: (hits, timings, trace, outcome). An outcome ends the turn without a model."""
    service, job_id, query, plan, parameters = turn.service, turn.job_id, turn.query, turn.plan, turn.parameters
    documents, scope = turn.documents, turn.scope
    graph = plan.graph and not plan.whole_library
    has_vectors = rag.published_snapshot(service.config).exists and any(item.get('indexed') for item in documents)
    allowed_files = frozenset(item['name'] for item in documents)
    has_graph = False
    if graph and not has_vectors:
        store = graph_jobs.graph_store(service)
        has_graph = store.path.is_file() and bool(store.accepted_rows(allowed_files))
    if not has_vectors and not has_graph:
        if query.topic_id is not None:
            label = localized('library.unassigned', query.language) if query.topic_id == 'unassigned' else turn.scope_label
            return None, None, None, {'answer': localized('answer.empty_scope', query.language, name=label), 'sources': [],
                                      'metrics': {**scope, 'empty_scope': True}}
        return None, None, None, {'answer': localized('answer.empty', query.language), 'sources': [], 'metrics': scope}
    service.update(job_id, phase="Recuperando fragmentos relevantes en CPU")
    stage_started = time.perf_counter()
    try:
        embeddings = service.get_embeddings() if has_vectors else None
    except Exception as exc:
        raise JobFailure("EMBEDDINGS_NOT_READY", "El modelo de búsqueda no está preparado.", str(exc)) from exc
    timings = {"embedding_setup_seconds": round(time.perf_counter() - stage_started, 6), **scope}
    stage_started = time.perf_counter()
    if plan.whole_library:
        hits, trace = global_retrieve(service.config, documents, embeddings, query.question,
            cancelled=turn.cancelled,
            observer=lambda done, total: service.update(job_id, phase=f'Revisando documentos · {done}/{total}'))
    elif has_vectors:
        hits, retrieval = retrieval_pipeline.retrieve(
            service.config, query.question.strip(), embeddings, parameters.k,
            files=frozenset(item['name'] for item in documents if item.get('indexed')),
            visual=bool(query.images) or asks_for_vision(query.question, query.history),
            reranker=parameters.scorer(), rerank_window=parameters.rerank_window)
        trace = {'retrieval_mode': 'focused', **retrieval_pipeline.trace_metrics(retrieval)}
    else:
        hits, trace = [], {'retrieval_mode': 'graph-only', 'vector_index_available': False}
    if not plan.whole_library:
        hits, graph_trace = graph_engine.augment(service, query.question, hits, files=allowed_files,
            k=parameters.k, hops=turn.settings.graph_hops, enabled=graph)
        trace.update(graph_trace)
    timings.update(trace)
    timings["vector_search_seconds"] = round(time.perf_counter() - stage_started, 6)
    if not hits:
        return hits, timings, trace, {"answer": localized('answer.no_matches', query.language), "sources": [],
                                      "metrics": {**timings, 'no_matches': True}}
    return hits, timings, trace, None


def build_prompt(turn, hits, trace):
    """The prompt, the sources shown to the user and the figures an answer may attach: (prompt, sources, images)."""
    service, query, plan = turn.service, turn.query, turn.plan
    messages, sources = rag.build_messages(query.question.strip(), hits, turn.parameters.context_chars, language=query.language)
    prompt = prompts.Prompt(messages)
    relations = [{'citation': index, **document.metadata['graph_relation']}
                 for index, (document, _) in enumerate(hits[:len(sources)], 1) if 'graph_relation' in document.metadata]
    if relations:
        prompt.graph(relations)
    if plan.whole_library:
        represented = len({source['file'] for source in sources})
        if represented != trace['documents_indexed']:
            raise ValueError('El contexto no incluye todos los documentos. Se ha detenido la respuesta global para evitar omisiones.')
        prompt.whole_library(represented, query.language)
    elif query.history:
        prompt.remember(query.history)
    manifest = rag.published_snapshot(service.config).files
    images = {}  # figure asset -> citation of the source it belongs to
    for source, (document, _) in zip(sources, hits):
        source["text"] = document.page_content
        if "chunk" in document.metadata:
            source["chunk"] = int(document.metadata["chunk"]) + 1
        path = Path(source.pop("source")).resolve()
        source["url"] = "/api/source?file=" + quote(path.relative_to(service.documents).as_posix(), safe="") if path.is_relative_to(service.documents) else None
        if source["url"] and path.suffix.lower() == ".pdf":
            source["page_label"] = pdf_page_label(path, source["page"])
            if source["page"]:
                source["url"] += f"#page={source['page']}"
        source["item_type"] = document.metadata.get("item_type", "text")
        for key in ('graph_assertion', 'graph_unit', 'graph_path', 'graph_relation', 'canonical_subject', 'canonical_object'):
            if key in document.metadata:
                source[key] = document.metadata[key]
        visuals = manifest.get(str(path), {}).get("visuals", [])
        source["figures"] = []
        # Prefer the hit's own figure, then figures from that same page.
        visuals = sorted(visuals, key=lambda value: value.get("asset_id") != document.metadata.get("asset_id"))
        for visual in visuals:
            asset = visual.get("asset_id", "")
            if visual.get("page") != source["page"] or not re.fullmatch(r"[a-f0-9]{64}", asset):
                continue
            if not (service.visual_root / f"{asset}.png").is_file():
                continue
            source["figures"].append({"url": f"/api/figures/{asset}", "page": visual["page"], "kind": visual.get("item_type", "figure")})
            if asset not in images and len(images) < turn.settings.max_images - len(query.images):
                images[asset] = source["citation"]
    return prompt, sources, images


def attach_images(turn, prompt, figures):
    """The user's images first, then the selected source figures as (asset, citation) pairs."""
    root = turn.service.visual_root
    prompt.attach(turn.query.images, [(base64.b64encode((root / f'{asset}.png').read_bytes()).decode(), citation)
                                      for asset, citation in figures])


def generate(turn, prompt, evidence, sources, images, timings, retrieval_seconds):
    """Choose the answer model, attach what it can read and stream its answer into the job."""
    service, job_id, query, settings, plan = turn.service, turn.job_id, turn.query, turn.settings, turn.plan
    stage_started = time.perf_counter()
    provider = settings.response_provider
    api_key = None
    visual_mode = "descriptions" if any(document.metadata.get("asset_id") for document, _ in evidence) else "text"
    if provider == "ollama":
        available = service.ollama_status()
        if not available["connected"]:
            raise JobFailure("OLLAMA_UNAVAILABLE", "Ollama no responde.", available.get("error", "Inicia ollama serve."))
        route = select_model(settings, query.question, evidence, bool(images), available,
                             service.model_capabilities, requested=query.model, history=query.history, input_images=bool(query.images))
        if route.images:
            attach_images(turn, prompt, images.items())
            visual_mode = "images"
        routing = {"model": route.model, "provider": "ollama", "cloud": False,
                   "routing_mode": route.mode, "routing_reason": route.reason}
        phase = "Generando respuesta con Ollama"
    else:
        try:
            api_key = turn.provider_key if turn.provider_key is not None else service.credentials.get(provider)
            profile = generation_providers.PROVIDERS[provider]
            route = select_external_model(settings, query.question, evidence, bool(images),
                history=query.history, input_images=bool(query.images))
            if route.images:
                generation_providers.require_vision_model(provider, route.model, api_key)
                limit = min(settings.max_images, provider_vision.image_limit(provider, route.model))
                if len(query.images) > limit:
                    raise ValueError(f'El modelo visual admite como máximo {limit} imágenes por consulta.')
                attach_images(turn, prompt, list(images.items())[:limit - len(query.images)])
                visual_mode = 'images'
        except (CredentialError, KeyError) as exc:
            raise JobFailure("PROVIDER_CREDENTIALS", "El proveedor externo no está preparado.", str(exc)) from exc
        except (ValueError, generation_providers.ProviderError) as exc:
            raise JobFailure('PROVIDER_VISION', 'Revisa los modelos del proveedor en Configuración.', str(exc)) from exc
        routing = {"model": route.model, "provider": provider, "provider_label": profile.label, "cloud": True,
                   "routing_mode": route.mode, "routing_reason": route.reason}
        phase = f"Generando respuesta con {profile.label}"
    model = route.model
    # The answer is the model's own Markdown, shown as written; other routes compose and escape theirs.
    routing["model_markdown"] = not plan.whole_library
    images_used = len(prompt.images)
    timings["routing_seconds"] = round(time.perf_counter() - stage_started, 6)
    service.update(job_id, phase=phase, model=model,
                   metrics={"retrieval_seconds": retrieval_seconds, **timings, **routing, 'images_used': images_used, 'visual_mode': visual_mode})

    structured = None
    if plan.whole_library:
        structured = GlobalAnswer(sources, cpu_guard={'cpu', 'support'}.issubset(tokens(plan.intent.topic)), language=query.language)
        prompt.answer_format(structured.instruction())
    messages = prompt.messages()

    def on_chunk(piece):
        service.check_cancel(job_id)
        if structured:
            partial = structured.feed(piece)
            service.update(job_id, answer=partial, phase=f'Generando tabla · {len(structured.rows)}/{len(sources)} documentos')
            return
        service.append_answer(job_id, piece)

    stage_started = time.perf_counter()
    try:
        options = {
            'context_length': int(os.getenv('RAG_OLLAMA_GLOBAL_CONTEXT', '8192')),
            'max_output_tokens': int(os.getenv('RAG_GLOBAL_MAX_NEW_TOKENS', '2048')),
            'response_format': structured.schema,
        } if structured else {}
        if provider == 'ollama' and not structured and 'thinking' in service.model_capabilities(model):
            # Reasoning shares num_predict with the final answer. A small text
            # budget can end before message.content, even with think=False.
            options['max_output_tokens'] = max(
                int(os.getenv('RAG_MAX_NEW_TOKENS', '512')),
                int(os.getenv('RAG_REASONING_MAX_NEW_TOKENS', '2048')))
        if provider == 'ollama':
            answer, metrics = rag.generate_ollama(messages, model, on_chunk=on_chunk, cancelled=turn.cancelled, **options)
        else:
            answer, metrics = generation_providers.generate(messages, provider, model, api_key,
                on_chunk=on_chunk, cancelled=turn.cancelled, **options)
        if structured:
            answer = structured.finish(answer)
            metrics.update(answer_documents=len(structured.rows), answer_coverage_complete=True)
            metrics['answer_grounding_fallbacks'] = len(structured.grounding_fallbacks)
    except InterruptedError:
        raise
    except generation_providers.ProviderError as exc:
        raise JobFailure("PROVIDER_UNAVAILABLE", "El proveedor externo no pudo generar la respuesta.", str(exc)) from exc
    except OSError as exc:
        code = "OLLAMA_UNAVAILABLE" if provider == "ollama" else "PROVIDER_UNAVAILABLE"
        message = "Ollama no responde." if provider == "ollama" else "El proveedor externo no responde."
        raise JobFailure(code, message, str(exc)) from exc
    if not answer.strip():
        service.update(job_id, metrics={**metrics, **routing, **timings})
        raise JobFailure('EMPTY_RESPONSE', 'El modelo terminó sin devolver una respuesta visible.',
            f"Modelo: {model}. Tokens generados: {metrics.get('output_tokens', 'desconocido')}. "
            f"Motivo de fin: {metrics.get('done_reason', 'desconocido')}. "
            'Un modelo de razonamiento puede agotar el límite antes de responder. Revisa RAG_MAX_NEW_TOKENS.')
    timings["generation_wall_seconds"] = round(time.perf_counter() - stage_started, 6)
    return {"answer": answer, "sources": sources, "metrics": {**metrics, **routing, **timings, "retrieval_seconds": retrieval_seconds,
            "visual_mode": visual_mode, "images_used": images_used, "language": query.language}}
