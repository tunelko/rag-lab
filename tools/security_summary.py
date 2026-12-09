"""Summarize actual security artifacts without treating missing tests as passes.

The Markdown goes to the job summary. On GitHub Actions every failed check and every vulnerable
package is also printed as an error annotation: the cause is then on the run page itself, and
not only inside the uploaded reports.
"""
import json
import os
from pathlib import Path


def package_line(package):
    """What fixes a vulnerable package and how the application comes to have it."""
    severity = ', '.join(f'{count} {level.lower()}' for level, count in package.get('severity', {}).items() if count)
    parts = [f"{package['advisories']} advisories"+(f' ({severity})' if severity else ''),
             'fixed in '+package['fixed_in'] if package.get('fixed_in') else 'no release fixes all of them yet']
    if package.get('declared_in'):
        parts.append('declared in '+', '.join(package['declared_in']))
    parts.append('used by '+', '.join(package['used_by']) if package.get('used_by') else 'no use found in this environment')
    return '; '.join(parts)+'. '+', '.join(package.get('ids', ()))


def collect(root=Path('reports')):
    """(Markdown lines, [(title, message)] for what failed) from the reports under `root`."""
    lines, problems = ['### Actual security results', ''], []
    reports = sorted((root/'security').glob('*/security-report.json'))
    if reports:
        report = json.loads(reports[-1].read_text(encoding='utf-8'))
        lines.append('- HTTP/browser/real embeddings: '+json.dumps(report.get('summary', 'incomplete run'))+'.')
        lines.append('- Real LLM: '+((report.get('model') or {}).get('name') or 'NOT RUN; no model-security verdict')+'.')
        for row in report['results']:
            if row['status'] in {'fail', 'error'}:
                detail = [row.get('detail') or 'No detail recorded.']
                if row.get('evidence'):
                    detail.append('Observed: '+json.dumps(row['evidence'], ensure_ascii=False)[:1500])
                if row.get('server_log'):
                    detail.append('Server log, last lines:\n'+row['server_log'])
                problems.append((row['id']+': '+row['status'], '\n'.join(detail)))
    else:
        lines.append('- HTTP/browser/real embeddings: NOT RUN or failed before producing a report.')
    path = root/'security-audit'/'audit-summary.json'
    if path.exists():
        for row in json.loads(path.read_text(encoding='utf-8'))['results']:
            lines.append('- '+row['id']+': '+row['status']+(' — '+json.dumps(row.get('severity')) if 'severity' in row else '')+'.')
            packages = row.get('packages', ())
            for package in packages:
                problems.append((f"{row['id']}: {package['name']} {package['version']}", package_line(package)))
            if row.get('blocking') and not packages:
                problems.append((row['id']+': '+row['status'], row.get('detail') or row.get('file') or json.dumps(row)))
    else:
        lines.append('- Source/dependency audit: NOT RUN.')
    if problems:
        lines.extend(['', '#### What failed', ''])
        for title, message in problems:
            lines.extend([f'- **{title}**', '', '  ```text', *('  '+line for line in message.splitlines()), '  ```'])
    lines.extend(['', 'A controlled case is not complete OWASP coverage. Medium/low Bandit findings remain review items.'])
    return lines, problems


def escape(text, is_property=False):
    """Workflow-command escaping: an annotation is one line."""
    text = text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    return text.replace(':', '%3A').replace(',', '%2C') if is_property else text


def main():
    lines, problems = collect()
    text = '\n'.join(lines)+'\n'
    target = os.environ.get('GITHUB_STEP_SUMMARY')
    if target:
        with open(target, 'a', encoding='utf-8') as summary:
            summary.write(text)
    else:
        print(text, end='')
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        for title, message in problems:
            print(f'::error title={escape(title, True)}::{escape(message)}', flush=True)


if __name__ == '__main__':
    main()
