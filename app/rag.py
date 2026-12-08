"""Local RAG lab. Loading a model or generating text requires an explicit CLI command."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]  # the project: .env, data/, reports/, .venv
os.environ.setdefault("HF_HOME", str(ROOT / ".cache" / "huggingface"))
os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", str(ROOT / ".cache" / "sentence-transformers"))
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

from dotenv import load_dotenv
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from file_fingerprints import sha256_file
from index_lock import index_writer
from ollama_http import configured_model, ollama_url, open_ollama
import prompts

load_dotenv(ROOT / ".env", override=False)


@dataclass
class Config:
    db: Path = field(default_factory=lambda: ROOT / "data" / "chroma")
    collection: str = field(default_factory=lambda: os.getenv("RAG_COLLECTION", "documents"))
    embedding_model: str = field(default_factory=lambda: os.getenv("RAG_EMBEDDING_MODEL", "intfloat/multilingual-e5-small"))
    embedding_device: str = field(default_factory=lambda: os.getenv("RAG_EMBEDDING_DEVICE", "cpu"))
    chunk_size: int = field(default_factory=lambda: int(os.getenv("RAG_CHUNK_SIZE", "500")))
    chunk_overlap: int = field(default_factory=lambda: int(os.getenv("RAG_CHUNK_OVERLAP", "80")))
    top_k: int = field(default_factory=lambda: int(os.getenv("RAG_TOP_K", "4")))
    context_chars: int = field(default_factory=lambda: int(os.getenv("RAG_CONTEXT_CHARS", "12000")))

    def __post_init__(self):
        if not 0 <= self.chunk_overlap < self.chunk_size:
            raise ValueError("RAG_CHUNK_OVERLAP must be >= 0 and smaller than RAG_CHUNK_SIZE.")
        if self.top_k < 1 or self.context_chars < 200:
            raise ValueError("RAG_TOP_K must be positive and RAG_CONTEXT_CHARS >= 200.")

    def identity(self):
        return {"embedding_model": self.embedding_model, "normalized": True,
                "metric": "cosine", "prefixes": "e5-query-passage-v1",
                "chunk_size": self.chunk_size, "chunk_overlap": self.chunk_overlap}


def make_embeddings(config: Config, allow_download: bool = False):
    from langchain_huggingface import HuggingFaceEmbeddings

    # E5 was trained with these prefixes, including for Spanish-language text.
    e5 = "e5" in config.embedding_model.lower()
    return HuggingFaceEmbeddings(
        model_name=config.embedding_model,
        model_kwargs={"device": config.embedding_device, "trust_remote_code": False,
                      "local_files_only": not allow_download},
        encode_kwargs={"normalize_embeddings": True, "batch_size": 16,
                       **({"prompt": "passage: "} if e5 else {})},
        query_encode_kwargs={"normalize_embeddings": True,
                             **({"prompt": "query: "} if e5 else {})},
    )


def manifest_path(config: Config):
    return config.db / f"{config.collection}-manifest.json"


def open_store(config: Config, embeddings):
    from vector_store import VectorStore
    path=config.db/f'{config.collection}-vectors.sqlite3'
    if not path.exists() and published_snapshot(config).ids():
        raise ValueError('Falta el almacén SQLite de vectores. Migra el índice anterior con python -m tools.migrate_vectors antes de actualizar las dependencias.')
    return VectorStore(path,embeddings)


def _read_state(config: Config):
    path = manifest_path(config)
    if not path.exists():
        return False, {"config": config.identity(), "files": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("config") != config.identity():
        raise ValueError("Index configuration differs. Use a NEW RAG_COLLECTION for another embedding model or chunking policy.")
    return True, state


def load_state(config: Config):
    """A private, mutable copy of the manifest for a writer. Readers use published_snapshot()."""
    return _read_state(config)[1]


def save_state(config: Config, state):
    config.db.mkdir(parents=True, exist_ok=True)
    path = manifest_path(config)
    pending = path.with_suffix(".pending")
    with pending.open('w',encoding='utf-8') as output:
        json.dump(state,output,ensure_ascii=False,indent=2)
        output.flush()
        os.fsync(output.fileno())
    # Windows can refuse an atomic replacement while another process reads the manifest.
    for attempt in range(6):
        try:
            pending.replace(path)
            break
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in {5, 32, 33} or attempt == 5:
                raise
            time.sleep(0.1)


def published_ids(state, file=None):
    """The manifest is the publication boundary, including for legacy indexes."""
    ids=[]
    for source,record in state.get('files',{}).items():
        name=record.get('file') or source.replace('\\','/')
        if file is None or name==file or name.endswith('/'+file):
            ids.extend(record.get('ids',[]))
    return list(dict.fromkeys(ids))


class Published:
    """One published generation of the manifest: what readers may serve.

    Read-only. A writer never edits it; it publishes a new generation that replaces the file.
    """

    def __init__(self, exists, state):
        self.exists, self.state = exists, state
        self._totals = None

    @property
    def files(self):
        return self.state['files']

    def ids(self, file=None):
        return published_ids(self.state, file)

    def totals(self):
        """(chunks, visuals) across the generation, counted once."""
        if self._totals is None:
            records = self.files.values()
            self._totals = (sum(len(record.get('ids', [])) for record in records),
                            sum(len(record.get('visuals', [])) for record in records))
        return self._totals


_published = OrderedDict()
_published_lock = threading.Lock()


def published_snapshot(config: Config):
    """The published generation, parsed once per manifest file and shared by every reader.

    Publication replaces the file atomically, so a snapshot is always one whole generation and
    needs no lock. Use held_snapshot() when vectors must stay consistent with it.
    """
    path = manifest_path(config)
    try:
        stat = path.stat()
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except OSError:
        signature = None
    key, version = str(path), (signature, json.dumps(config.identity(), sort_keys=True))
    with _published_lock:
        cached = _published.get(key)
        if cached and cached[0] == version:
            _published.move_to_end(key)
            return cached[1]
    # Read after the signature: the content is never older than the key it is cached under.
    snapshot = Published(*_read_state(config))
    with _published_lock:
        _published[key] = (version, snapshot)
        _published.move_to_end(key)
        # A parsed manifest can be large and Laboratory copies come and go: keep only the few in use.
        while len(_published) > 8:
            _published.popitem(last=False)
    return snapshot


@contextmanager
def held_snapshot(config: Config):
    """Hold the writer lock and yield the published generation.

    Nothing is published and no vector is collected until the block ends, so the vectors match it.
    Raises IndexBusyError while another process or thread is writing.
    """
    with index_writer(config):
        yield published_snapshot(config)


def same_parser_policy(previous, current):
    if previous == current:
        return True
    # Legacy visual-v1 manifests included the work limit in their policy key.
    # A completed document below that limit is still complete after raising it.
    if isinstance(previous, str) and isinstance(current, str) and current.startswith("visual-v1:"):
        prefix, _, limit = previous.rpartition(":")
        return prefix == current and limit.isdigit()
    return False


def read_documents(path: Path):
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        return [Document(page_content=page.extract_text() or "", metadata={"page": i + 1})
                for i, page in enumerate(PdfReader(path).pages)]
    return [Document(page_content=path.read_text(encoding="utf-8-sig"), metadata={"page": 0})]


def ingest(config: Config, source: Path, embeddings, *, paths=None, observer=None, cancelled=None,
           loader=None, extensions=None, policy_for=None):
    with index_writer(config):
        return _ingest(config,source,embeddings,paths=paths,observer=observer,cancelled=cancelled,
                       loader=loader,extensions=extensions,policy_for=policy_for)


def _ingest(config, source, embeddings, *, paths=None, observer=None, cancelled=None,
            loader=None, extensions=None, policy_for=None):
    source = source.resolve()
    if not source.is_dir():
        raise ValueError(f"Document directory does not exist: {source}")
    state = load_state(config)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=config.chunk_size, chunk_overlap=config.chunk_overlap,
        add_start_index=True, separators=["\n\n", "\n", ". ", " ", ""],
    )
    store = open_store(config, embeddings)
    summary = {"indexed_files": 0, "skipped_files": 0, "chunks": 0, "errors": 0}
    selected = sorted(paths) if paths is not None else sorted(source.rglob("*"))
    for path in selected:
        if not path.is_file() or path.suffix.lower() not in (extensions or {".txt", ".md", ".markdown", ".pdf"}):
            continue
        # Do not follow a symlink that escapes the document directory.
        if not path.resolve().is_relative_to(source):
            continue
        if cancelled and cancelled():
            raise InterruptedError("Ingesta cancelada antes de modificar el índice.")
        key = str(path.resolve())
        fingerprint = sha256_file(path)
        previous = state["files"].get(key, {})
        policy_key = policy_for(path) if policy_for else None
        if previous.get("sha256") == fingerprint and same_parser_policy(previous.get("parser_policy"), policy_key):
            summary["skipped_files"] += 1
            if observer:
                observer(stage="indexing", stage_progress=100, document=path.name, chunks=len(previous.get("ids", [])), skipped=True)
            continue
        ids=[]
        published=False
        try:
            if loader is None and previous.get("parser_policy"):
                raise ValueError("Este archivo tiene un índice multimodal. Actualízalo desde la interfaz web para conservar sus figuras.")
            if observer:
                observer(stage="chunking", stage_progress=0, document=path.name, chunks=0)
            documents = (loader or read_documents)(path)
            if sha256_file(path)!=fingerprint:
                raise ValueError('El documento cambió durante su lectura. Vuelve a indexarlo cuando termine de guardarse.')
            chunks = splitter.split_documents(documents)
            chunks = [chunk for chunk in chunks if chunk.page_content.strip()]
            if observer:
                observer(stage="chunking", stage_progress=100, document=path.name, chunks=len(chunks))
            if cancelled and cancelled():
                raise InterruptedError("Ingesta cancelada antes de modificar el índice.")
            ids = []
            for index, chunk in enumerate(chunks):
                chunk.metadata.update({"source": key, "file": path.relative_to(source).as_posix(),
                                       "sha256": fingerprint, "chunk": index})
                ids.append(hashlib.sha256(f"{key}:{fingerprint}:{policy_key or ''}:{index}".encode()).hexdigest())
            # Upsert new chunks BEFORE removing obsolete ones. Retry remains idempotent.
            for start in range(0, len(chunks), 64):
                if cancelled and cancelled():
                    raise InterruptedError('Ingesta cancelada antes de confirmar el índice.')
                if observer:
                    observer(stage="indexing", stage_progress=100 * start / len(chunks), document=path.name, chunks=len(chunks))
                store.add_documents(chunks[start:start + 64], ids=ids[start:start + 64])
                if observer:
                    observer(stage="indexing", stage_progress=100 * min(start + 64, len(chunks)) / len(chunks), document=path.name, chunks=len(chunks))
            if cancelled and cancelled():
                raise InterruptedError('Ingesta cancelada antes de confirmar el índice.')
            if sha256_file(path)!=fingerprint:
                raise ValueError('El documento cambió antes de confirmar su índice. Vuelve a indexarlo.')
            visuals = {(doc.metadata["asset_id"], doc.metadata.get("page", 0), doc.metadata.get("item_type", "figure")): doc.metadata
                       for doc in documents if doc.metadata.get("asset_id")}
            state["files"][key] = {"sha256": fingerprint, "ids": ids, "parser_policy": policy_key,
                                    "visuals": list(visuals.values()),"file":path.relative_to(source).as_posix()}
            save_state(config, state)
            published=True
            # Publish first. Readers filter by manifest IDs, so old vectors can be
            # collected afterwards without exposing staged data or losing a version.
            stale=sorted(set(previous.get('ids',[]))-set(ids))
            if stale:
                try:
                    store.delete(ids=stale)
                except Exception:
                    logging.getLogger('rag.index').warning('Índice confirmado; limpieza de vectores antiguos pendiente.',exc_info=True)
            summary["indexed_files"] += 1
            summary["chunks"] += len(chunks)
            if observer:
                observer(stage="indexing", stage_progress=100, document=path.name, chunks=len(chunks), complete=True)
            print(f"{path.name}: {len(chunks)} chunks" + (" (no extractable text; OCR may be required)" if not chunks else ""))
        except Exception as exc:
            if not published:
                if previous:state['files'][key]=previous
                else:state['files'].pop(key,None)
                staged=sorted(set(ids)-set(previous.get('ids',[])))
                if staged:
                    try:store.delete(ids=staged)
                    except Exception:logging.getLogger('rag.index').warning('Limpieza pendiente de vectores no publicados.',exc_info=True)
            if isinstance(exc,InterruptedError):
                raise
            summary["errors"] += 1
            if observer:
                observer(stage="error", stage_progress=0, document=path.name, error=str(exc), code=getattr(exc, "code", "UNEXPECTED"))
            print(f"ERROR {path.name}: {exc}", file=sys.stderr)
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def retrieve(config: Config, question: str, embeddings, k: int, *, files=None):
    published = published_snapshot(config)
    if not published.exists:
        raise ValueError("No index exists for this collection. Run ingest first.")
    if files is not None and not files:
        return []
    ids = published.ids()
    if not ids:
        return []
    store = open_store(config, embeddings)
    # Rank the existing safety window once. The former doubling loop embedded the
    # same question and scanned the matrix repeatedly when empty captions ranked
    # near the top.
    window = max(512, k)
    hits = store.similarity_search_with_score(question, k=window, ids=ids,
        **({'filter': {'file': {'$in': list(files)}}} if files is not None else {}))
    return [(document, distance) for document, distance in hits
            if usable_evidence(document.page_content)][:k]


def usable_evidence(text):
    """Punctuation-only captions such as '---' are not evidence for a question."""
    return any(character.isalnum() for character in text)


def context_fragments(hits, max_chars):
    """The exact source text that fits in the evidence budget (also used by QA)."""
    remaining = max_chars
    for document, distance in hits:
        if remaining <= 0:
            break
        text = document.page_content[:remaining]
        yield Document(page_content=text, metadata=dict(document.metadata)), distance
        remaining -= len(text)


def build_messages(question: str, hits, max_chars: int, language: str = "es"):
    context = []
    sources = []
    for number, (document, distance) in enumerate(context_fragments(hits, max_chars), start=1):
        text = document.page_content
        metadata = document.metadata
        label = f"[{number}] {metadata['file']}"
        if metadata.get("page", 0):
            label += f"; page {metadata['page']}"
        context.append(f"{label}\n{text}")
        sources.append({"citation": number, "file": metadata["file"], "source": metadata["source"],
                        "page": metadata.get("page", 0), "cosine_distance": round(float(distance), 6)})
    return prompts.base_messages(question, context, language), sources


def generate_ollama(messages, model: str, on_chunk=None, cancelled=None, context_length=None, max_output_tokens=None, response_format=None, timeout=600):
    if cancelled and cancelled():
        raise InterruptedError('Generación cancelada antes de contactar con Ollama.')
    endpoint = ollama_url() + "/api/chat"
    options = {"temperature": 0.1, "num_predict": int(os.getenv("RAG_MAX_NEW_TOKENS", "512"))}
    if max_output_tokens is not None:
        if not 1 <= max_output_tokens <= 4096:
            raise ValueError('El límite de salida debe estar entre 1 y 4096 tokens.')
        options['num_predict'] = max_output_tokens
    if context_length is not None:
        if not 1024 <= context_length <= 32768:
            raise ValueError('La ventana de contexto debe estar entre 1024 y 32768 tokens.')
        options['num_ctx'] = context_length
    if context_length is None and any(message.get("images") for message in messages):
        options["num_ctx"] = int(os.getenv("RAG_OLLAMA_VISION_CONTEXT", "8192"))
    body = json.dumps({"model": model, "messages": messages, "stream": on_chunk is not None,
                       "think": False,
                       **({'format': response_format} if response_format is not None else {}),
                       "options": options}).encode()
    request = urllib.request.Request(endpoint, data=body, headers={"Content-Type": "application/json"})
    started = time.perf_counter()
    first_content = None
    thinking_characters = 0
    with open_ollama(request, timeout=timeout) as response:
        if on_chunk is None:
            result = json.load(response)
            answer = result["message"]["content"]
            thinking_characters = len(result.get('message', {}).get('thinking', ''))
        else:
            pieces = []
            result = None
            for line in response:
                if cancelled and cancelled():
                    raise InterruptedError("Generación cancelada.")
                if not line.strip():
                    continue
                item = json.loads(line)
                if item.get("error"):
                    raise RuntimeError(item["error"])
                thinking_characters += len(item.get('message', {}).get('thinking', ''))
                piece = item.get("message", {}).get("content", "")
                if piece:
                    if first_content is None:
                        first_content = time.perf_counter() - started
                    pieces.append(piece)
                    on_chunk(piece)
                if item.get("done"):
                    result = item
                    break
            if result is None:
                raise RuntimeError("Ollama closed the stream before confirming completion.")
            answer = "".join(pieces)
    seconds = result.get("eval_duration", 0) / 1e9
    return answer, {
        "backend": "ollama", "model": model, "output_tokens": result.get("eval_count", 0),
        "generation_tok_s": round(result.get("eval_count", 0) / seconds, 2) if seconds else None,
        "total_seconds": round(time.perf_counter() - started, 2),
        "first_content_seconds": round(first_content, 2) if first_content is not None else None,
        "input_tokens": result.get("prompt_eval_count", 0),
        "done_reason": result.get("done_reason"),
        "thinking_characters": thinking_characters,
    }


def generate_hf(messages, model_id: str, allow_download: bool):
    if not model_id:
        raise ValueError("Set RAG_HF_MODEL or --model to a compatible 4B-8B instruct model first.")
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        raise ValueError("CUDA is unavailable. Run install/verify_env.py.")
    # This backend is explicitly requested; refuse CPU/disk offload and insufficient VRAM.
    free, total = torch.cuda.mem_get_info()
    budget = min(float(os.getenv("RAG_HF_MAX_MEMORY_GIB", "7")), total / 2**30 - 1)
    if free / 2**30 < budget + 0.5:
        raise ValueError(f"Only {free / 2**30:.1f} GiB free. Need {budget + 0.5:.1f}; the active GPU workload was left untouched.")
    tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=False, local_files_only=not allow_download)
    model = AutoModelForCausalLM.from_pretrained(
        model_id, trust_remote_code=False, use_safetensors=True, local_files_only=not allow_download,
        quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                             bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.float16),
        device_map="auto", max_memory={0: f"{budget:g}GiB", "cpu": "0GiB"},
    )
    if any(str(device) in {"cpu", "disk"} for device in model.hf_device_map.values()):
        raise ValueError("The model does not fit entirely in VRAM. Choose a smaller model.")
    encoded = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_tensors="pt", return_dict=True)
    encoded = {key: value.to("cuda:0") for key, value in encoded.items()}
    max_new = int(os.getenv("RAG_MAX_NEW_TOKENS", "512"))
    limit = getattr(model.config, "max_position_embeddings", 4096)
    if encoded["input_ids"].shape[-1] + max_new > limit:
        raise ValueError("Prompt exceeds the model context; reduce RAG_TOP_K or RAG_CONTEXT_CHARS.")
    started = time.perf_counter()
    with torch.inference_mode():
        output = model.generate(**encoded, max_new_tokens=max_new, do_sample=False)
    torch.cuda.synchronize()
    elapsed = time.perf_counter() - started
    new_tokens = output[0, encoded["input_ids"].shape[-1]:]
    return tokenizer.decode(new_tokens, skip_special_tokens=True), {
        "backend": "hf4bit", "model": model_id, "output_tokens": len(new_tokens),
        "prefill_and_generation_tok_s": round(len(new_tokens) / elapsed, 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    ingest_parser = subparsers.add_parser("ingest", help="Index PDF/TXT/Markdown on CPU by default")
    ingest_parser.add_argument("directory", nargs="?", type=Path, default=ROOT / "data" / "documents")
    ingest_parser.add_argument("--download-embeddings", action="store_true", help="Allow the initial embedding model download")
    for name in ("search", "ask"):
        subparser = subparsers.add_parser(name)
        subparser.add_argument("question")
        subparser.add_argument("-k", type=int)
        if name == "ask":
            subparser.add_argument("--preview", action="store_true", help="Print the augmented prompt WITHOUT calling an LLM")
            subparser.add_argument("--backend", choices=["ollama", "hf4bit"], default=os.getenv("RAG_BACKEND", "ollama"))
            subparser.add_argument("--model")
            subparser.add_argument("--download-model", action="store_true", help="Allow Hugging Face LLM download (HF backend only)")
    args = parser.parse_args()
    try:
        config = Config()
        if args.command != "ingest":
            if not args.question.strip():
                raise ValueError("The question must not be blank.")
            if args.k is not None and args.k < 1:
                raise ValueError("k must be positive.")
            load_state(config)
        embeddings = make_embeddings(config, getattr(args, "download_embeddings", False))
        if args.command == "ingest":
            result = ingest(config, args.directory, embeddings)
            return 1 if result["errors"] else 0
        hits = retrieve(config, args.question, embeddings, args.k or config.top_k)
        if not hits:
            print("No evidence found. The LLM was not called.")
            return 0
        messages, sources = build_messages(args.question, hits, config.context_chars)
        if args.command == "search":
            for source, (document, _) in zip(sources, hits):
                print(json.dumps(source, ensure_ascii=False))
                print(document.page_content, "\n")
        elif args.preview:
            print(json.dumps({"messages": messages, "sources": sources}, ensure_ascii=False, indent=2))
        else:
            if args.backend == "ollama":
                model = args.model or configured_model()
                if not model:
                    raise ValueError("Set RAG_OLLAMA_MODEL or --model to an installed Ollama model first.")
                answer, metrics = generate_ollama(messages, model)
            else:
                answer, metrics = generate_hf(messages, args.model or os.getenv("RAG_HF_MODEL", ""), args.download_model)
            print(answer)
            print("\nSOURCES:", json.dumps(sources, ensure_ascii=False, indent=2))
            print("\nMETRICS:", json.dumps(metrics, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
