"""Last known Ollama state for status polling, read off the request path."""
import threading
import time


class OllamaMonitor:
    """Serve the last reading at once while a daemon thread keeps it fresh.

    Only the very first reading blocks its caller. The thread ends after `idle`
    seconds without readers, so an unattended server does not poll Ollama.
    """

    def __init__(self, read, interval=5.0, idle=60.0):
        self.read, self.interval, self.idle = read, interval, idle
        self.lock = threading.Lock()
        self.halt = threading.Event()
        self.value = None
        self.read_at = self.asked_at = 0.0
        self.thread = None

    def latest(self):
        with self.lock:
            now = self.asked_at = time.monotonic()
            if self.value is None:
                self.value, self.read_at = self.read(), now
            if self.thread is None and not self.halt.is_set():
                # A reading left over from an idle period is refreshed at once.
                delay = max(0.0, self.interval - (now - self.read_at))
                self.thread = threading.Thread(target=self._refresh, args=(delay,), name='rag-ollama-status', daemon=True)
                self.thread.start()
            return self.value

    def _refresh(self, delay):
        try:
            while not self.halt.wait(delay):
                delay = self.interval
                with self.lock:
                    if time.monotonic() - self.asked_at > self.idle:
                        # Released under the lock, so the next reader starts a new thread.
                        self.thread = None
                        return
                value = self.read()
                with self.lock:
                    self.value, self.read_at = value, time.monotonic()
        finally:
            with self.lock:
                if self.thread is threading.current_thread():
                    self.thread = None

    def stop(self):
        self.halt.set()
