import json
from pathlib import Path
import tempfile
import unittest

from tools import security_audit, security_summary


def advisory(identifier, severity, *fixed):
    return {'id': identifier, 'database_specific': {'severity': severity}, 'affected': [{
        'package': {'name': 'example'},
        'ranges': [{'type': 'ECOSYSTEM', 'events': [{'introduced': '0'}, *({'fixed': release} for release in fixed)]}]}]}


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

    def test_the_summary_names_each_failed_check_and_vulnerable_package(self):
        package = {'name': 'filelock', 'version': '4.2.4', 'advisories': 30, 'severity': {'MODERATE': 5, 'LOW': 25},
                   'fixed_in': '4.3.0', 'declared_in': ['requirements/lock-windows-cu130.txt'],
                   'used_by': ['huggingface_hub', 'torch'], 'ids': ['GHSA-a', 'and 29 more']}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root/'security'/'20260101T000000-test'
            run.mkdir(parents=True)
            (run/'security-report.json').write_text(json.dumps({'summary': {'pass': 1, 'fail': 1}, 'results': [
                {'id': 'http-ok', 'status': 'pass'},
                {'id': 'http-limits', 'status': 'fail', 'detail': 'line 160: assert response.status_code == 413',
                 'server_log': 'PermissionError: in use\n100% read'}]}), encoding='utf-8')
            (root/'security-audit').mkdir()
            (root/'security-audit'/'audit-summary.json').write_text(json.dumps({'results': [
                {'id': 'source-bandit', 'status': 'review', 'blocking': False, 'severity': {'HIGH': 0}},
                {'id': 'vendor-integrity', 'status': 'fail', 'blocking': True, 'file': 'temml/temml.mjs'},
                {'id': 'pinned-advisories', 'status': 'fail', 'blocking': True, 'packages': [package]}]}), encoding='utf-8')
            lines, problems = security_summary.collect(root)
        self.assertEqual([title for title, _ in problems],
                         ['http-limits: fail', 'vendor-integrity: fail', 'pinned-advisories: filelock 4.2.4'])
        messages = dict(problems)
        self.assertIn('assert response.status_code == 413', messages['http-limits: fail'])
        self.assertIn('PermissionError: in use', messages['http-limits: fail'])
        self.assertEqual(messages['vendor-integrity: fail'], 'temml/temml.mjs')
        self.assertEqual(messages['pinned-advisories: filelock 4.2.4'],
                         '30 advisories (5 moderate, 25 low); fixed in 4.3.0; declared in requirements/lock-windows-cu130.txt; '
                         'used by huggingface_hub, torch. GHSA-a, and 29 more')
        self.assertIn('- **http-limits: fail**', lines)
        # An annotation is one line; a percent sign, and a colon or comma in its title, survive.
        self.assertNotIn('\n', security_summary.escape(messages['http-limits: fail']))
        self.assertEqual(security_summary.escape('a: b,\n100%', True), 'a%3A b%2C%0A100%25')


if __name__ == '__main__':
    unittest.main()
