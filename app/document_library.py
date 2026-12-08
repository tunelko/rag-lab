"""The library on disk: accepted formats, upload storage and the cached listing behind status polling."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import threading

from file_fingerprints import sha256_file
import multimodal
import rag

# ZIP is a MinerU export, read by the visual importer when multimodal processing is enabled.
ALLOWED = {".pdf", ".txt", ".md", ".markdown", ".zip", *multimodal.IMAGES}
MAX_FILE = 20 * 1024**2
MAX_BATCH = 100 * 1024**2
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name):
    """A plain file name: no path, no control or reserved character, no Windows device name."""
    return not (Path(name).name != name or ".." in name or any(ord(char) < 32 or char in '\\/:*?"<>|' for char in name)
                or name.endswith((".", " ")) or name.split('.')[0].upper() in RESERVED)


def store_upload(directory, name, stream, size):
    """Copy an upload into the library without overwriting anything.

    Returns the stored name and whether a file was created: identical content already kept under
    that name is reused. The stream is copied and hashed in blocks, never held whole in memory.
    """
    original = Path(name)
    digest = None
    for number in range(1, 10000):
        target = directory / (name if number == 1 else f"{original.stem}-{number}{original.suffix}")
        try:
            output = target.open("xb")
        except FileExistsError:
            if target.is_file() and target.stat().st_size == size:
                if digest is None:
                    stream.seek(0)
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                if sha256_file(target) == digest:
                    return target.name, False
            continue
        try:
            with output:
                stream.seek(0)
                shutil.copyfileobj(stream, output, 1024 * 1024)
        except BaseException:
            # A truncated copy must not stay behind as a document.
            target.unlink(missing_ok=True)
            raise
        return target.name, True
    raise FileExistsError(name)


class DocumentCatalog:
    """The library listing, recomputed only for what changed.

    Each call lists the directory, which is how files copied or edited outside the application are
    noticed. A file is hashed again only when its directory entry changes; the manifest, categories
    and parser policy are applied again only when one of them changes; job state is overlaid only
    when a job changed.
    """

    def __init__(self, service):
        self.service = service
        self.lock = threading.Lock()
        self.clear()

    def clear(self):
        with self.lock:
            self.digests = {}    # name -> (directory entry signature, sha256)
            self.rows = None     # (key, rows): one row per file, before job state
            self.listing = None  # (rows, job revision, items)
            self.summary = None  # (rows, category summary)

    def scan(self):
        """Candidate files below the library root, from directory entries alone: no file is opened."""
        root = self.service.documents
        found, pending = [], [(root, '')]
        while pending:
            folder, prefix = pending.pop()
            try:
                entries = os.scandir(folder)
            except OSError:
                continue
            with entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not entry.is_junction():
                                pending.append((entry.path, prefix + entry.name + '/'))
                            continue
                        if os.path.splitext(entry.name)[1].lower() not in ALLOWED or not entry.is_file():
                            continue
                        path = Path(entry.path)
                        if entry.is_symlink():
                            # Do not list a link that escapes the document directory.
                            path = path.resolve()
                            if not path.is_relative_to(root):
                                continue
                        stat = entry.stat()
                    except OSError:
                        continue
                    found.append((prefix + entry.name, entry.name, path, stat.st_size, stat.st_mtime,
                                  (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)))
        # The order of sorted paths: by folder, then name, ignoring case where the file system does.
        found.sort(key=lambda item: os.path.normcase(item[0]).split(os.sep))
        return found

    def _rows(self):
        """One row per file with everything that does not depend on jobs. The caller holds the lock."""
        service = self.service
        published = rag.published_snapshot(service.config)
        policy = multimodal.policy(service.settings.get())
        topics = service.topics
        try:
            stat = os.stat(topics.path)
            stored = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stored = None
        entries = self.scan()
        key = (published, policy, topics, topics.revision, stored, [(item[0], item[5]) for item in entries])
        if self.rows is not None and self.rows[0] == key:
            return self.rows[1]
        assignments = topics.assignments()
        rows, digests = [], {}
        for name, filename, path, size, modified, signature in entries:
            cached = self.digests.get(name)
            digest = cached[1] if cached and cached[0] == signature else service.fingerprints.digest(path)
            digests[name] = (signature, digest)
            record = published.files.get(str(path), {})
            suffix = os.path.splitext(filename)[1].lower()
            current = record.get("sha256") == digest
            chunks = len(record.get("ids", []))
            same_policy = rag.same_parser_policy(record.get("parser_policy"),
                                                 policy if suffix in multimodal.EXTENSIONS else None)
            no_text = None
            if current and not chunks:
                no_text = {"code": "NO_TEXT", "message": "Necesita OCR" if suffix == ".pdf" else "Sin texto extraíble",
                           "detail": "No se han obtenido fragmentos."}
            rows.append(({"name": name, "bytes": size, "indexed": current and bool(chunks) and same_policy,
                          "topic_id": assignments.get(name),
                          "needs_reindex": bool(chunks) and current and not same_policy, "chunks": chunks,
                          "updated_at": datetime.fromtimestamp(modified, timezone.utc).isoformat(),
                          "document_id": hashlib.sha256(name.encode()).hexdigest()[:24]}, filename, no_text))
        self.digests = digests
        self.rows = (key, rows)
        return rows

    def _current(self):
        """(rows, items): the rows identify what the items were built from."""
        service = self.service
        with self.lock:
            rows, listing = self._rows(), self.listing
        with service.lock:
            revision = service.revision
            if listing is not None and listing[0] is rows and listing[1] == revision:
                return rows, listing[2]
            # The latest job that names a document, in submission order.
            by_name, by_filename, jobs = {}, {}, []
            for index, job in enumerate(service.jobs.values()):
                name = job.get("document_name")
                if name is not None:
                    by_name[name] = index
                for member in job.get("document_names", ()):
                    by_name[member] = index
                current = job.get("current_document")
                if current is not None:
                    by_filename[current] = index
                jobs.append((job["status"], job.get("stage"), job.get("stage_progress"), job.get("error_info"),
                             job.get("documents")))
        items, outcomes = [], {}
        for item, filename, no_text in rows:
            index = max(by_name.get(item["name"], -1), by_filename.get(filename, -1))
            status = stage = progress = error = None
            if index >= 0:
                status, stage, progress, failure, documents = jobs[index]
                if status == "error":
                    if index not in outcomes:
                        outcomes[index] = {entry.get("name"): entry for entry in documents or ()}
                    outcome = outcomes[index].get(item["name"]) or outcomes[index].get(filename)
                    error = outcome.get("error_info") if outcome else failure
            error = no_text or error
            items.append({**item, "status": "processing" if status in {"queued", "running"} else (
                              "error" if error else ("indexed" if item["indexed"] else "pending")),
                          "stage": stage, "progress": progress, "error_info": error})
        items = tuple(items)
        with self.lock:
            self.listing = (rows, revision, items)
        return rows, items

    def list(self):
        """Every document with its index and job state. The result is shared: treat it as read-only."""
        return self._current()[1]

    def view(self):
        """The listing and its category summary, from one pass over the directory."""
        rows, items = self._current()
        with self.lock:
            cached = self.summary
        # Keyed by the rows, a list built anew whenever a file, the manifest or a category changes.
        # The items would not do: an empty library is always the same empty tuple.
        if cached is None or cached[0] is not rows:
            cached = (rows, self.service.topics.snapshot(items))
            with self.lock:
                self.summary = cached
        return items, cached[1]

    def library(self):
        return self.view()[1]
