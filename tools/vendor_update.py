"""Check or replace the JavaScript libraries served from web/vendor.

    python -m tools.vendor_update                  each library, its release, the newest one and its advisories
    python -m tools.vendor_update dompurify        replace it with the newest stable release
    python -m tools.vendor_update dompurify 3.5.1  replace it with that release

The package comes from the npm registry and its SHA-512 is compared with the one the registry
publishes for that release. Only the files the manifest names are written, each taken from the
path the manifest records as "from"; the manifest then holds the new release and hashes.

The registry's hash proves that the download is the published package, not that the package
deserves trust: read the diff and run the tests before committing.
"""
import argparse
import base64
import hashlib
import io
import json
import tarfile

from vendor_updates import MANIFEST, REGISTRY, fetch, installed, order, release

from tools import security_audit

PACKAGE_LIMIT, FILE_LIMIT = 40 * 1024**2, 8 * 1024**2


def package(published, fetch=fetch):
    """The published package of a release, refused unless it has the SHA-512 the registry gives for it."""
    url, integrity = published['dist']['tarball'], published['dist']['integrity']
    if not url.startswith(REGISTRY):
        raise ValueError('The registry points at another host: '+url)
    expected = next((value[7:] for value in integrity.split() if value.startswith('sha512-')), None)
    if expected is None:
        raise ValueError('The registry publishes no SHA-512 for this release.')
    body = fetch(url, limit=PACKAGE_LIMIT, timeout=120)
    if hashlib.sha512(body).digest() != base64.b64decode(expected):
        raise ValueError('The download does not have the SHA-512 the registry publishes.')
    return body


def update(name, version='latest', manifest=MANIFEST, fetch=fetch):
    """Replace one library. Returns (previous release, new release, files written)."""
    packages = installed(manifest)
    row = next((item for item in packages if item['name'] == name), None)
    if row is None:
        raise ValueError(f"{name} is not vendored. Known: {', '.join(item['name'] for item in packages)}.")
    published = release(name, version, fetch)
    root = manifest.parent.resolve()
    contents = {}
    with tarfile.open(fileobj=io.BytesIO(package(published, fetch)), mode='r:gz') as archive:
        for entry in row['files']:
            target = (root/entry['file']).resolve()
            if not target.is_relative_to(root):
                raise ValueError('A vendored file leaves its directory: '+entry['file'])
            member = archive.getmember('package/'+entry['from'])
            if not member.isfile() or member.size > FILE_LIMIT:
                raise ValueError('Not a regular file of an acceptable size: '+entry['from'])
            contents[target] = archive.extractfile(member).read()
    # Everything was read and checked: only now is anything written.
    previous, newline = row['version'], '\r\n' if b'\r\n' in manifest.read_bytes() else '\n'
    for entry, (target, body) in zip(row['files'], contents.items()):
        target.write_bytes(body)
        entry['sha256'] = hashlib.sha256(body).hexdigest()
    row['version'], row['source'] = published['version'], published['dist']['tarball']
    manifest.write_bytes((json.dumps(packages, indent=2)+'\n').replace('\n', newline).encode())
    return previous, published['version'], [entry['file'] for entry in row['files']]


def listing():
    """One line per library: its release, the newest stable one and the advisories for the one in use."""
    packages = [(item['name'], item['version']) for item in installed()]
    vulnerable = set(security_audit.flagged('npm', packages))
    lines = []
    for name, version in packages:
        newest = release(name)['version']
        line = f'{name} {version}: '+(f'{newest} is available' if order(newest) > order(version) else 'up to date')
        if (name, version) in vulnerable:
            report = security_audit.package_report(name, version, security_audit.advisories('npm', name, version))
            line += f"; {report['advisories']} advisories, "+('fixed in '+report['fixed_in'] if report['fixed_in'] else 'not fixed by any release yet')
        lines.append(line)
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('name', nargs='?', help='library to replace; without it, only list what is available')
    parser.add_argument('version', nargs='?', default='latest', help='release to install (default: the newest stable one)')
    args = parser.parse_args()
    if not args.name:
        print('\n'.join(listing()))
        return 0
    try:
        previous, current, files = update(args.name, args.version)
    except (OSError, KeyError, ValueError, tarfile.TarError) as error:
        print(f'{args.name} was not replaced: {error}')
        return 1
    print(f'{args.name} {previous} -> {current}: '+', '.join(files))
    print('Read the diff and run the tests before committing: the hash proves what was downloaded, not that it can be trusted.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
