import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

import vendor_updates
from tools import vendor_update


class Registry:
    """What the npm registry answers, served from memory."""

    def __init__(self):
        self.pages = {}

    def publish(self, name, version, files, host=vendor_updates.REGISTRY, tamper=False):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for path, body in files.items():
                member = tarfile.TarInfo('package/'+path)
                if body is None:
                    member.type, member.linkname = tarfile.SYMTYPE, '/etc/passwd'
                    archive.addfile(member)
                else:
                    member.size = len(body)
                    archive.addfile(member, io.BytesIO(body))
        body = buffer.getvalue()
        url = f'{host}{name}/-/{name}-{version}.tgz'
        published = json.dumps({'version': version, 'dist': {
            'tarball': url, 'integrity': 'sha512-'+base64.b64encode(hashlib.sha512(body).digest()).decode()}}).encode()
        self.pages.update({url: body+(b'tampered' if tamper else b''),
                           f'{vendor_updates.REGISTRY}{name}/{version}': published,
                           f'{vendor_updates.REGISTRY}{name}/latest': published})

    def __call__(self, url, limit=None, timeout=None):
        if url not in self.pages:
            raise OSError('404: '+url)
        return self.pages[url]


class VendorUpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root/'lib').mkdir()
        (self.root/'lib'/'lib.js').write_bytes(b'old code')
        (self.root/'lib'/'LICENSE').write_bytes(b'old licence')
        self.manifest = self.root/'manifest.json'
        packages = [
            {'name': 'lib', 'version': '1.9.0', 'source': 'https://registry.npmjs.org/lib/-/lib-1.9.0.tgz', 'files': [
                {'file': 'lib/lib.js', 'from': 'dist/lib.mjs', 'sha256': hashlib.sha256(b'old code').hexdigest()},
                {'file': 'lib/LICENSE', 'from': 'LICENSE', 'sha256': hashlib.sha256(b'old licence').hexdigest()}]},
            {'name': 'other', 'version': '2.0.0', 'source': 'https://registry.npmjs.org/other/-/other-2.0.0.tgz', 'files': []}]
        self.manifest.write_bytes((json.dumps(packages, indent=2)+'\n').replace('\n', '\r\n').encode())
        self.registry = Registry()
        self.registry.publish('other', '2.0.0', {})

    def state(self):
        return {path.name: path.read_bytes() for path in sorted(self.root.rglob('*')) if path.is_file()}

    def test_only_a_newer_stable_release_is_proposed_and_a_failed_check_is_silent(self):
        self.registry.publish('lib', '1.10.0', {})
        # 1.10.0 is above 1.9.0 as a release, not as text; "other" is already the newest.
        self.assertEqual(vendor_updates.available(self.manifest, self.registry), [{'name': 'lib', 'current': '1.9.0', 'latest': '1.10.0'}])
        self.registry.publish('lib', '2.0.0-beta.1', {})
        self.assertEqual(vendor_updates.available(self.manifest, self.registry), [])

        check, output = vendor_updates.UpdateCheck(lambda: [{'name': 'lib', 'current': '1.9.0', 'latest': '1.10.0'}]), io.StringIO()
        with contextlib.redirect_stdout(output):
            check.run()
        self.assertEqual(check.found[0]['latest'], '1.10.0')
        self.assertIn('python -m tools.vendor_update lib', output.getvalue())

        def offline():
            raise OSError('no network')
        down = vendor_updates.UpdateCheck(offline)
        down.run()
        self.assertEqual(down.found, [])
        # RAG_UPDATE_CHECK=0: the registry is never asked.
        asked = []
        with mock.patch.dict(os.environ, {'RAG_UPDATE_CHECK': '0'}):
            vendor_updates.UpdateCheck(lambda: asked.append(1) or []).start()
        self.assertEqual(asked, [])

    def test_a_library_is_replaced_from_the_published_package_and_the_manifest_follows(self):
        self.registry.publish('lib', '1.10.0', {'dist/lib.mjs': b'new code', 'LICENSE': b'new licence', 'dist/extra.js': b'not vendored'})
        self.assertEqual(vendor_update.update('lib', manifest=self.manifest, fetch=self.registry),
                         ('1.9.0', '1.10.0', ['lib/lib.js', 'lib/LICENSE']))
        self.assertEqual((self.root/'lib'/'lib.js').read_bytes(), b'new code')
        self.assertEqual(sorted(path.name for path in (self.root/'lib').iterdir()), ['LICENSE', 'lib.js'])
        raw = self.manifest.read_bytes()
        self.assertEqual(raw.count(b'\r\n'), raw.count(b'\n'))  # The line endings of the manifest are kept.
        lib, other = json.loads(raw)
        self.assertEqual((lib['version'], lib['source']), ('1.10.0', 'https://registry.npmjs.org/lib/-/lib-1.10.0.tgz'))
        self.assertEqual(lib['files'], [
            {'file': 'lib/lib.js', 'from': 'dist/lib.mjs', 'sha256': hashlib.sha256(b'new code').hexdigest()},
            {'file': 'lib/LICENSE', 'from': 'LICENSE', 'sha256': hashlib.sha256(b'new licence').hexdigest()}])
        self.assertEqual(other['version'], '2.0.0')

    def test_a_package_that_cannot_be_trusted_or_read_changes_nothing(self):
        before = self.state()
        cases = {
            'the download is not the package the registry published':
                lambda: self.registry.publish('lib', '1.10.0', {'dist/lib.mjs': b'x', 'LICENSE': b'y'}, tamper=True),
            'the registry points at another host':
                lambda: self.registry.publish('lib', '1.10.0', {'dist/lib.mjs': b'x', 'LICENSE': b'y'}, host='https://example.invalid/'),
            'a named file is missing from the package':
                lambda: self.registry.publish('lib', '1.10.0', {'dist/lib.mjs': b'x'}),
            'a named file is a link':
                lambda: self.registry.publish('lib', '1.10.0', {'dist/lib.mjs': b'x', 'LICENSE': None}),
            'the newest publication is a pre-release':
                lambda: self.registry.publish('lib', '2.0.0-rc.1', {'dist/lib.mjs': b'x', 'LICENSE': b'y'}),
        }
        for reason, publish in cases.items():
            with self.subTest(reason):
                publish()
                with self.assertRaises((ValueError, KeyError)):
                    vendor_update.update('lib', manifest=self.manifest, fetch=self.registry)
                self.assertEqual(self.state(), before)
        with self.assertRaises(ValueError):
            vendor_update.update('unknown', manifest=self.manifest, fetch=self.registry)


if __name__ == '__main__':
    unittest.main()
