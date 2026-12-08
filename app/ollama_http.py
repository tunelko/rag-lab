"""Direct Ollama transport: no ambient proxy and no redirect of document context."""
import os
import urllib.error
import urllib.request

DEFAULT_URL = 'http://127.0.0.1:11434'


def ollama_url():
    """Base URL of the local Ollama server, without a trailing slash."""
    return os.getenv('RAG_OLLAMA_URL', DEFAULT_URL).rstrip('/')


def configured_model():
    """The local answer model chosen during setup; empty until one is selected."""
    return os.getenv('RAG_OLLAMA_MODEL', '')


class NoOllamaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, target):
        raise urllib.error.URLError('Ollama intentó redirigir la petición; no se reenviará el contexto a otra dirección.')


def open_ollama(request, timeout=600):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoOllamaRedirect())
    return opener.open(request,timeout=timeout)
