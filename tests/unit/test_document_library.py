"""The cached library listing: real files, a real manifest and fake embeddings."""
import os
os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["RAG_RERANKER"] = ""

import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import rag
from document_library import store_upload
from jobs_runtime import JobFailure
from tests.unit.test_web import OfflineService


class CatalogTests(unittest.TestCase):
    def setUp(self):
        root = rag.ROOT / 'data' / 'test-chroma'
        root.mkdir(parents=True, exist_ok=True)
        self.case = Path(tempfile.mkdtemp(prefix='catalog-', dir=root))
        self.service = OfflineService(rag.Config(db=self.case / 'db', collection='catalog'), self.case / 'documents')
        self.addCleanup(self.service.close)
        self.docs = self.service.documents

    def write(self, name, text):
        path = self.docs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def index(self):
        rag.ingest(self.service.config, self.docs, self.service.get_embeddings())

    def listing(self):
        return {item['name']: item for item in self.service.list_documents()}

    def finished(self, job_id):
        for _ in range(500):
            if self.service.snapshot(job_id)['status'] not in {'queued', 'running'}:
                return
            time.sleep(0.01)
        self.fail('Job did not finish')

    def test_polling_an_unchanged_library_hashes_and_reads_nothing_again(self):
        self.write('a.txt', 'Alpha.')
        self.write('sub/b.md', '# Beta')
        self.index()
        first = self.service.list_documents()
        self.assertEqual([(item['name'], item['indexed'], item['chunks']) for item in first],
                         [('a.txt', True, 1), ('sub/b.md', True, 1)])
        hashed = self.service.fingerprints.snapshot()
        with patch.object(self.service.topics, 'assignments', wraps=self.service.topics.assignments) as categories:
            for _ in range(3):
                self.assertIs(self.service.list_documents(), first)
            self.assertEqual(self.service.status()['document_count'], 2)
        categories.assert_not_called()
        self.assertEqual(self.service.fingerprints.snapshot(), hashed)

    def test_files_added_edited_or_removed_outside_the_application_are_noticed(self):
        edited = self.write('a.txt', 'Alpha one.')
        self.index()
        self.assertEqual(self.listing()['a.txt']['status'], 'indexed')
        added = self.write('b.txt', 'Beta.')
        state = self.listing()
        self.assertEqual((state['b.txt']['indexed'], state['b.txt']['status'], state['b.txt']['bytes']), (False, 'pending', 5))
        self.assertTrue(state['a.txt']['indexed'])
        edited.write_text('Alpha two, longer.', encoding='utf-8')
        self.assertEqual(self.listing()['a.txt']['status'], 'pending')
        edited.write_text('Alpha one.', encoding='utf-8')
        self.assertEqual(self.listing()['a.txt']['status'], 'indexed')
        # Same length, different words: only the timestamp tells them apart before hashing.
        edited.write_text('Alpha ONE.', encoding='utf-8')
        later = time.time_ns() + 5_000_000_000
        os.utime(edited, ns=(later, later))
        self.assertEqual(self.listing()['a.txt']['status'], 'pending')
        added.unlink()
        self.assertEqual(list(self.listing()), ['a.txt'])

    def test_a_new_publication_shows_without_any_file_changing(self):
        self.write('a.txt', 'Alpha.')
        self.assertEqual(self.listing()['a.txt']['status'], 'pending')
        self.index()
        state = self.listing()['a.txt']
        self.assertEqual((state['status'], state['chunks'], state['error_info']), ('indexed', 1, None))

    def test_the_latest_job_naming_a_document_decides_its_state(self):
        self.write('a.txt', 'Alpha.')
        self.write('b.txt', 'Beta.')
        self.index()
        entered, release = threading.Event(), threading.Event()
        own = {'code': 'VISUAL_IMPORT', 'message': 'Fallo de visión', 'detail': ''}

        def batch(job_id):
            self.service.update(job_id, stage='chunking', stage_progress=40, current_document='b.txt')
            entered.set()
            release.wait(5)
            self.service.update(job_id, documents=[{'name': 'a.txt', 'chunks': 0, 'error_info': own}])
            raise JobFailure('INDEX_BUSY', 'Otro proceso está escribiendo este índice.')

        job_id = self.service.start('index', batch, document_names=['a.txt'])['job_id']
        self.assertTrue(entered.wait(5))
        state = self.listing()
        self.assertEqual({name: (item['status'], item['stage'], item['progress']) for name, item in state.items()},
                         {'a.txt': ('processing', 'chunking', 40), 'b.txt': ('processing', 'chunking', 40)})
        release.set()
        self.finished(job_id)
        state = self.listing()
        self.assertEqual((state['a.txt']['status'], state['a.txt']['error_info']), ('error', own))
        self.assertEqual((state['b.txt']['status'], state['b.txt']['error_info']['code']), ('error', 'INDEX_BUSY'))
        self.finished(self.service.start('index', lambda job_id: {}, document_name='a.txt')['job_id'])
        state = self.listing()
        self.assertEqual((state['a.txt']['status'], state['a.txt']['error_info']), ('indexed', None))
        self.assertEqual(state['b.txt']['status'], 'error')

    def test_categories_created_in_an_empty_library_show_at_once(self):
        self.assertEqual(self.service.library(), {'topics': [], 'unassigned_count': 0})
        first = self.service.topics.create('Manuales')
        self.assertEqual([topic['id'] for topic in self.service.library()['topics']], [first])
        second = self.service.topics.create('Contratos')
        self.assertEqual({topic['id'] for topic in self.service.status()['library']['topics']}, {first, second})
        self.service.topics.remove(first)
        self.assertEqual([topic['id'] for topic in self.service.library()['topics']], [second])
        self.assertEqual(self.service.list_documents(), ())

    def test_a_category_change_shows_in_the_next_listing_and_summary(self):
        self.write('a.txt', 'Alpha.')
        self.index()
        self.assertIsNone(self.listing()['a.txt']['topic_id'])
        topic = self.service.topics.create('Manuales')
        self.service.topics.assign(['a.txt'], topic)
        self.assertEqual(self.listing()['a.txt']['topic_id'], topic)
        summary = self.service.status()['library']
        self.assertEqual((summary['topics'][0]['document_count'], summary['topics'][0]['indexed_count'],
                          summary['unassigned_count']), (1, 1, 0))
        self.service.topics.rename(topic, 'Guías')
        self.assertEqual(self.service.status()['library']['topics'][0]['name'], 'Guías')
        self.service.topics.assign(['a.txt'], None)
        self.assertEqual(self.service.library()['unassigned_count'], 1)

    def test_only_supported_files_are_listed_folder_by_folder(self):
        for name in ('b.txt', 'a.md', 'a-1.txt', 'a/z.txt', 'sub/c.pdf', 'notes.html', 'sub/.gitkeep', 'folder.txt/inner.docx'):
            self.write(name, 'x')
        self.assertEqual(list(self.listing()), ['a/z.txt', 'a-1.txt', 'a.md', 'b.txt', 'sub/c.pdf'])

    def test_a_link_leaving_the_library_is_not_listed(self):
        outside = self.case / 'secret.txt'
        outside.write_text('Outside the library.', encoding='utf-8')
        inside = self.write('real.txt', 'Inside.')
        try:
            os.symlink(outside, self.docs / 'escape.txt')
            os.symlink(inside, self.docs / 'alias.txt')
        except OSError:
            self.skipTest('This account cannot create symbolic links.')
        self.assertEqual(list(self.listing()), ['alias.txt', 'real.txt'])

    def test_an_interrupted_copy_leaves_no_document_behind(self):
        class Broken(io.BytesIO):
            def read(self, *_):
                raise OSError('simulated read failure')

        with self.assertRaises(OSError):
            store_upload(self.docs, 'report.txt', Broken(b'data'), 4)
        self.assertEqual(list(self.docs.iterdir()), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
