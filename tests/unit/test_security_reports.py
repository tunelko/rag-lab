import json
from pathlib import Path
import tempfile
import unittest

from tools import security_audit, security_summary


def advisory(identifier, severity, *fixed):
    return {'id': identifier, 'database_specific': {'severity': severity}, 'affected': [{
        'package': {'name': 'example'},
        'ranges': [{'type': 'ECOSYSTEM', 'events': [{'introduced': '0'}, *({'fixed': release} for release in fixed)]}]}]}


UNIT_LOG = '''noise printed by a test
======================================================================
FAIL: test_listing (tests.unit.test_library.CatalogTests.test_listing)
A described test adds this second line.
----------------------------------------------------------------------
Traceback (most recent call last):
  File "tests/unit/test_library.py", line 9, in test_listing
    self.assertEqual(found, 2)
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 386 tests in 60.123s

FAILED (failures=1, skipped=2)
'''


class SecurityReportTests(unittest.TestCase):
    def test_a_vulnerable_package_names_the_release_that_fixes_every_advisory(self):
        report = security_audit.package_report('Example', '4.2.4', [
            advisory('GHSA-b', 'LOW', '4.2.12'), advisory('GHSA-a', 'MODERATE', '3.9.1', '4.10.0')],
            ['requirements/lock.txt'], ['torch'])
        # 4.10.0 is above 4.2.12 as a release, not as text; 3.9.1 belongs to an older line and fixes nothing here.
        self.assertEqual(report['fixed_in'], '4.10.0')
        self.assertEqual(report['severity'], {'MODERATE': 1, 'LOW': 1})
        self.assertEqual((report['advisories'], report['ids']), (2, ['GHSA-a', 'GHSA-b']))
        self.assertEqual((report['declared_in'], report['used_by']), (['requirements/lock.txt'], ['torch']))
        unfixed = security_audit.package_report('example', '4.2.4', [advisory('GHSA-b', 'LOW', '4.2.12'), advisory('GHSA-c', 'HIGH')])
        self.assertIsNone(unfixed['fixed_in'])

    def test_the_summary_is_a_table_and_names_everything_that_failed(self):
        package = {'name': 'filelock', 'version': '4.2.4', 'advisories': 30, 'severity': {'MODERATE': 5, 'LOW': 25},
                   'fixed_in': '4.3.0', 'declared_in': ['requirements/lock-windows-cu130.txt'],
                   'used_by': ['huggingface_hub', 'torch'], 'ids': ['GHSA-a', 'and 29 more']}
        leak = {'RuleID': 'github-pat', 'Description': 'A GitHub token.', 'File': 'app/settings.py', 'StartLine': 7,
                'Commit': '6bd38eb8bff160ac4e7e02e72d5a35439685e101', 'Date': '2026-12-09T07:58:00Z', 'Secret': 'REDACTED',
                'Fingerprint': '6bd38eb8bff160ac4e7e02e72d5a35439685e101:app/settings.py:github-pat:7'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root/'security'/'20260101T000000-test'
            run.mkdir(parents=True)
            (run/'security-report.json').write_text(json.dumps({'model': None, 'results': [
                {'id': 'http-ok', 'status': 'pass'},
                {'id': 'http-limits', 'status': 'fail', 'detail': 'line 160: assert response.status_code == 413',
                 'evidence': {'browser': ['refused']}, 'server_log': 'PermissionError: in use\n100% read'},
                {'id': 'llm-grounding', 'status': 'not_run'}]}), encoding='utf-8')
            (root/'security-audit').mkdir()
            (root/'security-audit'/'audit-summary.json').write_text(json.dumps({'results': [
                {'id': 'source-bandit', 'status': 'review', 'blocking': False, 'severity': {'HIGH': 0, 'MEDIUM': 10, 'LOW': 28}},
                {'id': 'vendor-integrity', 'status': 'fail', 'blocking': True, 'file': 'temml/temml.mjs'},
                {'id': 'pinned-advisories', 'status': 'fail', 'blocking': True, 'pins': 140, 'advisories': 30, 'packages': [package]},
                {'id': 'javascript-advisories', 'status': 'pass', 'blocking': False, 'vendored_packages': 3, 'advisories': 0, 'packages': []}]}),
                encoding='utf-8')
            # As written on Windows: the reader must not depend on the line endings.
            (root/'unit-tests.log').write_bytes(UNIT_LOG.replace('\n', '\r\n').encode())
            (root/'secrets').mkdir()
            (root/'secrets'/'gitleaks.json').write_text(json.dumps([leak]), encoding='utf-8')
            lines, problems = security_summary.collect(root)
            secret_lines, leaks = security_summary.collect(root, ['secrets'])
            (root/'secrets'/'gitleaks.json').write_text('[]', encoding='utf-8')
            clean_lines, clean = security_summary.collect(root, ['secrets'])
            missing_lines, _ = security_summary.collect(root/'absent')
        table = [line for line in lines if line.startswith('| ')]
        self.assertEqual(table[1:], [
            '| Running application: real HTTP, browser and embeddings | failed | 1 passed, 1 failed, 0 errors |',
            '| Language-model cases | not run | No model was requested: no verdict on model security |',
            '| Source code scan (Bandit) | review | 0 high, 10 medium, 28 low findings |',
            '| Vendored files against their recorded hashes | failed | A file does not match its hash |',
            '| Advisories for the pinned requirements | failed | 140 pins, 30 advisories |',
            '| Advisories for the vendored JavaScript | passed | 3 packages, 0 advisories |',
            '| Python test suite | failed | 386 tests, 1 failures, 2 skipped |'])
        self.assertNotIn('{', '\n'.join(table))
        messages = {title: message for title, message, _ in problems}
        self.assertEqual(list(messages), ['http-limits: fail', 'vendor-integrity: fail', 'pinned-advisories: filelock 4.2.4',
                                          'Python test suite: FAIL: test_listing (tests.unit.test_library.CatalogTests.test_listing)'])
        for expected in ('assert response.status_code == 413', 'refused', 'PermissionError: in use'):
            self.assertIn(expected, messages['http-limits: fail'])
        self.assertEqual(messages['pinned-advisories: filelock 4.2.4'],
                         '30 advisories (5 moderate, 25 low); fixed in 4.3.0; declared in requirements/lock-windows-cu130.txt; '
                         'used by huggingface_hub, torch. GHSA-a, and 29 more')
        self.assertTrue(messages[list(messages)[-1]].endswith('AssertionError: 1 != 2'))
        # A leaked secret points at its file and line, and its value is never written out.
        self.assertEqual([(title, place) for title, _, place in leaks], [('Secret: github-pat', ('app/settings.py', 7))])
        self.assertIn('| Secrets in the repository and its history | failed | 1 found |', secret_lines)
        self.assertNotIn('REDACTED', '\n'.join(secret_lines))
        self.assertEqual((clean, clean_lines[4]), ([], '| Secrets in the repository and its history | passed | None found |'))
        # A report that was never written is "not run", never a pass.
        self.assertEqual({line.split(' | ')[1] for line in missing_lines if line.startswith('| ')}-{'Result', '---'}, {'not run'})
        # An annotation is one line; a percent sign, and a colon or comma in its title, survive.
        self.assertNotIn('\n', security_summary.escape(messages['http-limits: fail']))
        self.assertEqual(security_summary.escape('a: b,\n100%', True), 'a%3A b%2C%0A100%25')


if __name__ == '__main__':
    unittest.main()
