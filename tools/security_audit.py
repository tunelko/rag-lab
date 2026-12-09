"""Scan actual source, installed Python packages, pinned requirements and served JavaScript.

Scanners run in a separate tool environment. Nothing is installed or upgraded here.
Network failures, empty inventories and unaudited Python packages fail the audit.

A vulnerable package is reported with what a reviewer asks first: how many advisories and how
severe, the release that fixes them all, where it is declared and what brings it into the
application (its own code, or the installed packages that require it).
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
from functools import cache
import hashlib
from importlib import metadata
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.request

from tools.dependency_snapshot import PIN

ROOT = Path(__file__).resolve().parents[1]
SEVERITIES = ('CRITICAL', 'HIGH', 'MODERATE', 'LOW', 'UNKNOWN')


def canonical(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def order(version):
    """Sort key for release numbers; a part that is not a number counts as zero."""
    return [int(part) if part.isdigit() else 0 for part in re.split(r'[.+-]', version)]


def osv(endpoint, payload):
    request = urllib.request.Request('https://api.osv.dev/v1/'+endpoint, data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json', 'User-Agent': 'Musa-Security-Audit/1.0'}, method='POST')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=60) as response:
        return json.load(response)


def flagged(ecosystem, packages):
    """The (name, version) pairs of `packages` that OSV holds an advisory for, in one request."""
    data = osv('querybatch', {'queries': [{'package': {'name': name, 'ecosystem': ecosystem},
                                           'version': version.split('+')[0]} for name, version in packages]})
    if len(data.get('results', [])) != len(packages):
        raise RuntimeError('The OSV advisory response was incomplete.')
    return [package for package, result in zip(packages, data['results']) if result.get('vulns')]


def advisories(ecosystem, name, version):
    return osv('query', {'package': {'name': name, 'ecosystem': ecosystem}, 'version': version.split('+')[0]}).get('vulns', [])


def package_report(name, version, vulnerabilities, declared_in=(), used_by=()):
    """One vulnerable package: its advisories by severity and the first release that fixes them all."""
    fixes = []
    for vulnerability in vulnerabilities:
        fixed = [event['fixed'] for affected in vulnerability.get('affected', ())
                 if canonical(affected.get('package', {}).get('name', '')) == canonical(name)
                 for span in affected.get('ranges', ()) if span.get('type') in {'ECOSYSTEM', 'SEMVER'}
                 for event in span.get('events', ()) if 'fixed' in event]
        # A fix in an older release line does not help: only releases above this one count.
        fixes.append(min((release for release in fixed if order(release) > order(version)), key=order, default=None))
    levels = Counter((vulnerability.get('database_specific') or {}).get('severity') or 'UNKNOWN'
                     for vulnerability in vulnerabilities)
    identifiers = sorted(vulnerability['id'] for vulnerability in vulnerabilities)
    return {'name': name, 'version': version, 'advisories': len(vulnerabilities),
            'severity': {level: levels[level] for level in SEVERITIES if levels[level]},
            'fixed_in': max(fixes, key=order) if fixes and all(fixes) else None,
            'declared_in': list(declared_in), 'used_by': list(used_by),
            'ids': identifiers[:5]+([f'and {len(identifiers)-5} more'] if len(identifiers) > 5 else [])}


@cache
def modules():
    return metadata.packages_distributions()


def python_users(name):
    """What brings a Python package into the application: its own imports, then the installed packages requiring it."""
    name = canonical(name)
    imported = [module for module, owners in modules().items() if any(canonical(owner) == name for owner in owners)]
    pattern = re.compile(r'^\s*(?:import|from)\s+(?:'+'|'.join(map(re.escape, imported or [name.replace('-', '_')]))+r')\b', re.M)
    users = [path.relative_to(ROOT).as_posix() for folder in ('app', 'install', 'tools')
             for path in sorted((ROOT/folder).rglob('*.py')) if pattern.search(path.read_text(encoding='utf-8', errors='replace'))][:4]
    for distribution in metadata.distributions():
        if any('extra ==' not in requirement and canonical(re.match(r'[A-Za-z0-9_.-]+', requirement)[0]) == name
               for requirement in distribution.requires or ()):
            users.append(distribution.metadata['Name'])
    return users[:10]


def javascript_users(name):
    return sorted(path.relative_to(ROOT).as_posix() for path in (ROOT/'web').glob('*.js')
                  if f'vendor/{name}/' in path.read_text(encoding='utf-8'))


def command(arguments, output):
    with output.open('w', encoding='utf-8') as log:
        result = subprocess.run(arguments, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                timeout=600, check=False)
    return result.returncode


def static_scan(python, output):
    path = output/'bandit.json'
    path.unlink(missing_ok=True)
    code = command([str(python), '-m', 'bandit', '-r', 'app', 'install', 'tools',
                    '-f', 'json', '-o', str(path)], output/'bandit.log')
    if code not in {0, 1} or not path.is_file():
        raise RuntimeError('Bandit failed; see bandit.log.')
    report = json.loads(path.read_text(encoding='utf-8'))
    if report.get('errors') or report.get('metrics', {}).get('_totals', {}).get('loc', 0) < 1:
        raise RuntimeError('Bandit did not scan the source successfully.')
    findings = report['results']
    high = [row for row in findings if row['issue_severity'] == 'HIGH']
    # Medium and low findings remain visible as review items, never a clean scan.
    return {'status': 'fail' if high else 'review' if findings else 'pass',
            'blocking': bool(high), 'risks': ['A03:2025', 'A05:2025', 'LLM04:2026'],
            'gate': 'All HIGH severity findings block, regardless of confidence.',
            'findings': len(findings), 'severity': {
                level: sum(row['issue_severity'] == level for row in findings)
                for level in ['HIGH', 'MEDIUM', 'LOW']}, 'report': path.name}


def dependencies(python, runtime, output):
    probe = subprocess.run([str(runtime), '-c',
        'import json,sysconfig;print(json.dumps(sorted(set(sysconfig.get_paths()[k] for k in ("purelib","platlib")))))'],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=True)
    paths = json.loads(probe.stdout)
    if not paths or any(not Path(path).is_dir() for path in paths):
        raise RuntimeError('Cannot locate the actual application site-packages.')
    # OSV accepts the installed official CPU/CUDA version, including +cpu/+cu130.
    # PyPI's per-release endpoint otherwise skips those builds as unknown releases.
    path = output/'dependencies.json'
    path.unlink(missing_ok=True)
    arguments = [str(python), '-m', 'pip_audit', '--strict', '--vulnerability-service', 'osv', '--format', 'json',
                 '--output', str(path), '--progress-spinner', 'off']
    for site_path in paths:
        arguments.extend(['--path', site_path])
    code = command(arguments, output/'dependencies.log')
    if code not in {0, 1} or not path.is_file():
        raise RuntimeError('pip-audit could not complete; see dependencies.log.')
    report = json.loads(path.read_text(encoding='utf-8'))
    inventory = report.get('dependencies', [])
    if not inventory:
        raise RuntimeError('An empty installed-package inventory is not a successful audit.')
    skipped = [row for row in inventory if row.get('skip_reason')]
    vulnerable = [row for row in inventory if row.get('vulns')]
    if skipped:
        raise RuntimeError('Packages could not be audited: '+', '.join(row['name'] for row in skipped))
    if code and not vulnerable:
        raise RuntimeError('pip-audit failed without a complete vulnerability result; see dependencies.log.')
    packages = [package_report(row['name'], row['version'],
                               advisories('PyPI', row['name'], row['version']) or [{'id': found['id']} for found in row['vulns']],
                               used_by=python_users(row['name'])) for row in vulnerable]
    return {'status': 'fail' if vulnerable else 'pass', 'blocking': bool(vulnerable),
            'risks': ['A03:2025', 'LLM04:2026'], 'installed_packages': len(inventory),
            'service': 'OSV', 'site_packages': paths, 'vulnerable_packages': len(vulnerable),
            'advisories': sum(len(row['vulns']) for row in vulnerable), 'packages': packages, 'report': path.name}


def pinned_advisories(output):
    """Every exact pin of every requirements profile, the Windows lock included: CI installs only some of them."""
    declared = {}
    for path in sorted((ROOT/'requirements').glob('*.txt')):
        for raw in path.read_text('utf-8-sig').splitlines():
            match = PIN.fullmatch(raw.split('#', 1)[0].strip())
            if match:
                declared.setdefault((canonical(match[1]), match[2]), []).append('requirements/'+path.name)
    if not declared:
        raise RuntimeError('No pinned requirements were found.')
    packages = [package_report(name, version, advisories('PyPI', name, version), declared[(name, version)], python_users(name))
                for name, version in flagged('PyPI', list(declared))]
    (output/'pinned-advisories.json').write_text(json.dumps(packages, indent=2), encoding='utf-8')
    return {'status': 'fail' if packages else 'pass', 'blocking': bool(packages), 'risks': ['A03:2025', 'LLM04:2026'],
            'pins': len(declared), 'service': 'OSV', 'advisories': sum(row['advisories'] for row in packages),
            'packages': packages, 'report': 'pinned-advisories.json'}


def vendor_hashes():
    root = ROOT/'web'/'vendor'
    packages = json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    checked = 0
    for package in packages:
        for item in package['files']:
            path = (root/item['file']).resolve()
            if not path.is_relative_to(root.resolve()):
                raise RuntimeError('A vendored asset escapes its directory.')
            if hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
                return {'status': 'fail', 'blocking': True, 'file': item['file'],
                        'risks': ['A03:2025', 'A08:2025', 'LLM04:2026']}
            checked += 1
    if not checked:
        raise RuntimeError('No vendored assets were checked.')
    return {'status': 'pass', 'blocking': False, 'files_checked': checked,
            'risks': ['A03:2025', 'A08:2025', 'LLM04:2026']}


def vendor_advisories(output):
    vendored = [(row['name'], row['version']) for row in json.loads((ROOT/'web'/'vendor'/'manifest.json').read_text(encoding='utf-8'))]
    packages = [package_report(name, version, advisories('npm', name, version), ['web/vendor/manifest.json'], javascript_users(name))
                for name, version in flagged('npm', vendored)]
    (output/'javascript-advisories.json').write_text(json.dumps(packages, indent=2), encoding='utf-8')
    return {'status': 'fail' if packages else 'pass', 'blocking': bool(packages),
            'risks': ['A03:2025', 'LLM04:2026', 'LLM10:2026'], 'vendored_packages': len(vendored),
            'advisories': sum(row['advisories'] for row in packages), 'packages': packages, 'report': 'javascript-advisories.json'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tool-python', type=Path, required=True)
    parser.add_argument('--runtime-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--scope', choices=['all', 'static', 'dependencies'], default='all')
    parser.add_argument('--output-dir', type=Path, default=ROOT/'reports'/'security-audit')
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    checks = []
    if args.scope in {'all', 'static'}:
        # Keep the venv entry point: resolving bin/python follows its symlink to
        # base Python on Linux and discards the tool/runtime environment.
        checks.extend([('source-bandit', lambda: static_scan(args.tool_python.absolute(), output)),
                       ('vendor-integrity', vendor_hashes)])
    if args.scope in {'all', 'dependencies'}:
        checks.extend([('python-advisories', lambda: dependencies(args.tool_python.absolute(), args.runtime_python.absolute(), output)),
                       ('pinned-advisories', lambda: pinned_advisories(output)),
                       ('javascript-advisories', lambda: vendor_advisories(output))])
    results = []
    for identifier, operation in checks:
        try:
            row = {'id': identifier, **operation()}
        except Exception as error:
            row = {'id': identifier, 'status': 'error', 'blocking': True,
                   'detail': type(error).__name__+': '+str(error)[:1500]}
        results.append(row)
        print(json.dumps(row), flush=True)
    report = {'schema': 1, 'tested_at': datetime.now(timezone.utc).isoformat(),
              'results': results, 'blocking': any(row['blocking'] for row in results)}
    (output/'audit-summary.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return int(report['blocking'])


if __name__ == '__main__':
    raise SystemExit(main())
