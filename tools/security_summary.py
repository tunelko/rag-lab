"""Summarize the reports of a CI job without treating a missing report as a pass.

A table goes to the job summary. On GitHub Actions every failed check, vulnerable package,
failed test and leaked secret is also printed as an error annotation: the cause is then on the
run page itself, and not only inside the uploaded reports.

A problem is (title, message, place): place is None or the (file, line) the annotation points at.
"""
import argparse
import json
import os
from pathlib import Path
import re

AUDIT = {  # check id -> (name in the table, what its count counts, field holding that count)
    'source-bandit': ('Source code scan (Bandit)', None, None),
    'vendor-integrity': ('Vendored files against their recorded hashes', 'files', 'files_checked'),
    'python-advisories': ('Advisories for the installed Python packages', 'packages', 'installed_packages'),
    'pinned-advisories': ('Advisories for the pinned requirements', 'pins', 'pins'),
    'javascript-advisories': ('Advisories for the vendored JavaScript', 'packages', 'vendored_packages'),
}
WEB, MODEL = 'Running application: real HTTP, browser and embeddings', 'Language-model cases'
TESTS, SECRETS = 'Python test suite', 'Secrets in the repository and its history'


def counted(statuses):
    return ', '.join(f'{statuses.count(state)} {word}' for state, word in (('pass', 'passed'), ('fail', 'failed'), ('error', 'errors')))


def package_line(package):
    """What fixes a vulnerable package and how the application comes to have it."""
    severity = ', '.join(f'{count} {level.lower()}' for level, count in package.get('severity', {}).items() if count)
    parts = [f"{package['advisories']} advisories"+(f' ({severity})' if severity else ''),
             'fixed in '+package['fixed_in'] if package.get('fixed_in') else 'no release fixes all of them yet']
    if package.get('declared_in'):
        parts.append('declared in '+', '.join(package['declared_in']))
    parts.append('used by '+', '.join(package['used_by']) if package.get('used_by') else 'no use found in this environment')
    return '; '.join(parts)+'. '+', '.join(package.get('ids', ()))


def application(root):
    reports = sorted((root/'security').glob('*/security-report.json'))
    if not reports:
        return [(WEB, 'not run', 'No report was produced'), (MODEL, 'not run', 'No report was produced')], []
    report = json.loads(reports[-1].read_text(encoding='utf-8'))
    rows, problems = [], []
    for name, cases in ((WEB, [row for row in report['results'] if not row['id'].startswith('llm-')]),
                        (MODEL, [row for row in report['results'] if row['id'].startswith('llm-')])):
        statuses = [row['status'] for row in cases if row['status'] != 'not_run']
        if not statuses:
            rows.append((name, 'not run', 'No model was requested: no verdict on model security' if name == MODEL else 'No check ran'))
            continue
        model = (report.get('model') or {}).get('name')
        rows.append((name, 'failed' if {'fail', 'error'} & set(statuses) else 'passed',
                     counted(statuses)+(f'; model {model}' if name == MODEL and model else '')))
    for row in report['results']:
        if row['status'] in {'fail', 'error'}:
            detail = [row.get('detail') or 'No detail recorded.']
            if row.get('evidence'):
                detail.append('Observed: '+json.dumps(row['evidence'], ensure_ascii=False)[:1500])
            if row.get('server_log'):
                detail.append('Server log, last lines:\n'+row['server_log'])
            problems.append((row['id']+': '+row['status'], '\n'.join(detail), None))
    return rows, problems


def audit(root):
    path = root/'security-audit'/'audit-summary.json'
    if not path.exists():
        return [('Source scan and dependency advisories', 'not run', 'No report was produced')], []
    rows, problems = [], []
    for row in json.loads(path.read_text(encoding='utf-8'))['results']:
        name, unit, field = AUDIT.get(row['id'], (row['id'], None, None))
        packages = row.get('packages', ())
        if row['status'] == 'error':
            detail = 'The scan did not complete'
        elif 'severity' in row:
            detail = ', '.join(f'{count} {level.lower()}' for level, count in row['severity'].items())+' findings'
        elif 'advisories' in row:
            detail = f"{row[field]} {unit}, {row['advisories']} advisories"
        else:
            detail = f"{row[field]} {unit}" if field in row else 'A file does not match its hash'
        rows.append((name, row['status']+'ed' if row['status'] in {'pass', 'fail'} else row['status'], detail))
        for package in packages:
            problems.append((f"{row['id']}: {package['name']} {package['version']}", package_line(package), None))
        if row.get('blocking') and not packages:
            problems.append((row['id']+': '+row['status'], row.get('detail') or row.get('file') or name, None))
    return rows, problems


def tests(root):
    path = root/'unit-tests.log'
    if not path.exists():
        return [(TESTS, 'not run', 'No log was produced')], []
    text = path.read_text(encoding='utf-8', errors='replace')
    ran = re.findall(r'^Ran (\d+) tests? in', text, re.M)
    verdict = re.findall(r'^(OK|FAILED)(?: \((.*)\))?$', text, re.M)
    if not ran or not verdict:
        return [(TESTS, 'error', 'The run did not finish')], [(TESTS+': error', text[-1500:].strip() or 'Empty log.', None)]
    extras = ', '.join(' '.join(reversed(pair.split('='))) for pair in verdict[-1][1].split(', ') if pair)
    problems = [(TESTS+': '+title, body.strip()[-1500:], None)
                # unittest prints a described test on two lines: its name, then its description.
                for title, body in re.findall(r'^={70}\n((?:ERROR|FAIL): [^\n]+)\n(?:[^\n]*\n)?-{70}\n(.*?)(?=^={70}\n|^-{70}\nRan )', text, re.M | re.S)]
    return [(TESTS, 'passed' if verdict[-1][0] == 'OK' else 'failed', f'{ran[-1]} tests'+(', '+extras if extras else ''))], problems


def secrets(root):
    path = root/'secrets'/'gitleaks.json'
    if not path.exists():
        return [(SECRETS, 'not run', 'No report was produced')], []
    findings = json.loads(path.read_text(encoding='utf-8'))
    # The scanner redacts the value; nothing here prints it either.
    problems = [('Secret: '+row['RuleID'],
                 f"{row['Description']}\n{row['File']} line {row['StartLine']}, commit {row['Commit'][:10]} of {row['Date'][:10]}.\n"
                 f"Revoke the secret first: it stays in the history. Fingerprint: {row['Fingerprint']}",
                 (row['File'], row['StartLine'])) for row in findings]
    return [(SECRETS, 'failed' if findings else 'passed', f'{len(findings)} found' if findings else 'None found')], problems


SECTIONS = {'application': application, 'audit': audit, 'tests': tests, 'secrets': secrets}


def collect(root=Path('reports'), sections=('application', 'audit', 'tests')):
    """(Markdown lines, problems) from the reports under `root`."""
    rows, problems = [], []
    for section in sections:
        found, failed = SECTIONS[section](root)
        rows.extend(found)
        problems.extend(failed)
    lines = ['### Results', '', '| Check | Result | Detail |', '|---|---|---|',
             *('| '+' | '.join(cell.replace('|', '\\|') for cell in row)+' |' for row in rows)]
    if problems:
        lines.extend(['', '### What failed', ''])
        for title, message, _ in problems:
            lines.extend([f'**{title}**', '', '```text', *message.splitlines(), '```', ''])
    if 'application' in sections:
        lines.extend(['', 'A controlled case is not complete OWASP coverage. Medium and low Bandit findings remain review items.'])
    return lines, problems


def escape(text, is_property=False):
    """Workflow-command escaping: an annotation is one line."""
    text = text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    return text.replace(':', '%3A').replace(',', '%2C') if is_property else text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sections', nargs='*', help='any of: '+', '.join(SECTIONS)+' (default: all but secrets)')
    sections = parser.parse_args().sections or ['application', 'audit', 'tests']
    if set(sections)-set(SECTIONS):
        parser.error('unknown section: '+', '.join(sorted(set(sections)-set(SECTIONS))))
    lines, problems = collect(sections=sections)
    text = '\n'.join(lines)+'\n'
    target = os.environ.get('GITHUB_STEP_SUMMARY')
    if target:
        with open(target, 'a', encoding='utf-8') as summary:
            summary.write(text)
    else:
        print(text, end='')
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        for title, message, place in problems:
            where = f'file={escape(place[0], True)},line={place[1]},' if place else ''
            print(f'::error {where}title={escape(title, True)}::{escape(message)}', flush=True)


if __name__ == '__main__':
    main()
