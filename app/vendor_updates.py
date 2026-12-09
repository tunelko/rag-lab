"""Newer releases of the JavaScript libraries served from web/vendor.

The running server asks the npm registry once, after it has started and off the request path.
It sends the names of the libraries and nothing else; RAG_UPDATE_CHECK=0 disables the request.
Nothing is downloaded or replaced here: `python -m tools.vendor_update` does that, on request.
"""
import json
import os
from pathlib import Path
import re
import threading
import urllib.request

MANIFEST = Path(__file__).resolve().parents[1] / 'web' / 'vendor' / 'manifest.json'
REGISTRY = 'https://registry.npmjs.org/'
RELEASE = re.compile(r'\d+\.\d+\.\d+')  # A stable release: a pre-release is never proposed.


def order(version):
    """Sort key for release numbers; a part that is not a number counts as zero."""
    return [int(part) if part.isdigit() else 0 for part in re.split(r'[.+-]', version)]


def fetch(url, limit=2 * 1024**2, timeout=10):
    """The body of a GET, refused beyond `limit` bytes. Ambient proxies are not used."""
    request = urllib.request.Request(url, headers={'User-Agent': 'Musa-Vendor-Update/1.0'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f'The answer of {url} is larger than {limit} bytes.')
    return body


def installed(manifest=MANIFEST):
    return json.loads(manifest.read_text(encoding='utf-8'))


def release(name, version='latest', fetch=fetch):
    """What the registry publishes for a release: its number, its package and the hash of that package."""
    published = json.loads(fetch(f'{REGISTRY}{name}/{version}'))
    if not RELEASE.fullmatch(published['version']):
        raise ValueError(f"{name} {published['version']} is not a stable release.")
    return published


def available(manifest=MANIFEST, fetch=fetch):
    """[{name, current, latest}] for every vendored library with a newer stable release."""
    found = []
    for package in installed(manifest):
        try:
            newest = release(package['name'], fetch=fetch)['version']
        except ValueError:
            continue  # Its newest publication is a pre-release: nothing to propose for this one.
        if order(newest) > order(package['version']):
            found.append({'name': package['name'], 'current': package['version'], 'latest': newest})
    return found


class UpdateCheck:
    """One look at the registry per server start, on a daemon thread. `found` is what the status reports."""

    def __init__(self, read=available):
        self.read, self.found = read, []

    def start(self):
        if os.environ.get('RAG_UPDATE_CHECK', '1').strip() != '0':
            threading.Thread(target=self.run, name='rag-update-check', daemon=True).start()

    def run(self):
        try:
            self.found = self.read()
        except (OSError, ValueError, KeyError):
            return  # No network, or an answer that is not the registry's: the server works the same.
        for package in self.found:
            print(f"Actualización disponible: {package['name']} {package['current']} -> {package['latest']}. "
                  f"Para aplicarla: python -m tools.vendor_update {package['name']}", flush=True)
