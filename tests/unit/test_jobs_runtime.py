"""Job records: answers streamed piece by piece and the snapshots readers poll."""
import threading
import time
import unittest

from jobs_runtime import JobFailure, JobRuntime


class JobRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.runtime = JobRuntime()
        self.addCleanup(self.runtime.close)

    def finished(self, job_id):
        for _ in range(500):
            job = self.runtime.snapshot(job_id)
            if job['status'] not in {'queued', 'running'}:
                return job
            time.sleep(0.01)
        self.fail('Job did not finish')

    def test_streamed_pieces_are_readable_while_running_and_the_result_replaces_them(self):
        streamed, release = threading.Event(), threading.Event()

        def work(job_id):
            for piece in ('Se realiza ', 'cada ', 'viernes'):
                self.runtime.append_answer(job_id, piece)
            streamed.set()
            release.wait(5)
            return {'answer': 'Se realiza cada viernes [1].'}

        job_id = self.runtime.start('query', work)['job_id']
        self.assertTrue(streamed.wait(5))
        self.assertEqual(self.runtime.snapshot(job_id)['answer'], 'Se realiza cada viernes')
        self.runtime.append_answer(job_id, ' por la tarde')
        active, = self.runtime.list_jobs(active=True)['jobs']
        self.assertEqual(active['answer'], 'Se realiza cada viernes por la tarde')
        release.set()
        self.assertEqual(self.finished(job_id)['answer'], 'Se realiza cada viernes [1].')

    def test_a_failed_or_cancelled_answer_keeps_what_was_streamed(self):
        def fails(job_id):
            self.runtime.append_answer(job_id, 'Respuesta ')
            self.runtime.append_answer(job_id, 'parcial')
            raise JobFailure('PROVIDER_UNAVAILABLE', 'El proveedor externo no responde.')

        failed = self.finished(self.runtime.start('query', fails)['job_id'])
        self.assertEqual((failed['status'], failed['answer']), ('error', 'Respuesta parcial'))
        self.assertEqual(failed['error_info']['code'], 'PROVIDER_UNAVAILABLE')

        streamed = threading.Event()

        def waits(job_id):
            self.runtime.append_answer(job_id, 'Hasta aquí')
            streamed.set()
            while True:
                self.runtime.check_cancel(job_id)
                time.sleep(0.005)

        job_id = self.runtime.start('query', waits)['job_id']
        self.assertTrue(streamed.wait(5))
        self.runtime.cancel(job_id)
        cancelled = self.finished(job_id)
        self.assertEqual((cancelled['status'], cancelled['answer']), ('cancelled', 'Hasta aquí'))
        recent = {job['id']: job['answer'] for job in self.runtime.list_jobs()['recent']}
        self.assertEqual(recent[job_id], 'Hasta aquí')

    def test_an_explicit_partial_answer_replaces_the_pieces_before_it(self):
        ready, release = threading.Event(), threading.Event()

        def work(job_id):
            self.runtime.append_answer(job_id, '{"1": "da')
            self.runtime.update(job_id, answer='| Documento | Respuesta |')
            ready.set()
            release.wait(5)

        job_id = self.runtime.start('query', work)['job_id']
        self.assertTrue(ready.wait(5))
        self.assertEqual(self.runtime.snapshot(job_id)['answer'], '| Documento | Respuesta |')
        release.set()
        self.assertEqual(self.finished(job_id)['answer'], '| Documento | Respuesta |')

    def test_a_snapshot_is_not_changed_by_later_progress_or_by_its_reader(self):
        ready, release = threading.Event(), threading.Event()

        def work(job_id):
            self.runtime.update(job_id, phase='Recuperando', sources=[{'citation': 1}])
            ready.set()
            release.wait(5)
            self.runtime.update(job_id, phase='Generando', sources=[{'citation': 1}, {'citation': 2}])

        job_id = self.runtime.start('query', work)['job_id']
        self.assertTrue(ready.wait(5))
        before = self.runtime.snapshot(job_id)
        release.set()
        self.finished(job_id)
        self.assertEqual((before['phase'], before['sources'], before['status']), ('Recuperando', [{'citation': 1}], 'running'))
        before['status'] = 'edited by a reader'
        self.assertEqual(self.runtime.snapshot(job_id)['status'], 'done')


if __name__ == '__main__':
    unittest.main(verbosity=2)
