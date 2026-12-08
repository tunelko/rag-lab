"""Routing matrix of a chat query: route x answer provider x user images.

Real persistence and a real two-document index; fake embeddings and scripted model replies.
Every case asserts the route the answer took, which generator ran and how many images it received.
"""
import os
os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["RAG_RERANKER"] = ""

import base64
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import rag
from web_app import create_app
from tests.unit.test_query_images import picture
from tests.unit.test_web import OfflineService

SECRET = 'test-only-secret'
TEXT_MODEL, VISION_MODEL = 'openai/gpt-oss-20b', 'qwen/qwen3.8-27b'
FOCUSED = '¿Cuándo entrega Acme el contrato marco?'
SHARED = '¿Qué tienen en común alfa.txt y beta.txt?'
# name, request body, route recorded in the metrics, whether an answer model runs
ROUTES = [
    ('catalog', {'question': '¿Cuántos documentos hay?'}, 'catalog', False),
    ('listing', {'question': 'Lista hasta 5 proveedores'}, 'enumeration', True),
    ('shared', {'question': SHARED}, 'intersection', True),
    ('global', {'question': 'Compara el proveedor de todos los documentos'}, 'global', True),
    ('focused', {'question': FOCUSED}, 'focused', True),
    ('search only', {'question': FOCUSED, 'search_only': True}, 'focused', False),
    ('shared without graph', {'question': SHARED, 'graph_retrieval': False}, 'focused', True),
    ('shared, search only', {'question': SHARED, 'search_only': True}, 'focused', False),
]


def scripted(schema):
    """A valid reply for whatever the route asked the model to produce."""
    if schema is None:
        return 'Cada viernes [1].'
    reply = {}
    for key, field in schema['properties'].items():
        if key == 'matches':
            reply[key] = []
        elif field['type'] == 'array':
            reply[key] = ['Acme']  # present verbatim in both documents
        elif field['type'] == 'string':
            reply[key] = 'dato ' + key
        else:
            reply[key] = None
    return json.dumps(reply)


class RoutingMatrixTests(unittest.TestCase):
    def setUp(self):
        root = rag.ROOT / 'data' / 'test-chroma'
        root.mkdir(parents=True, exist_ok=True)
        case = Path(tempfile.mkdtemp(prefix='routing-', dir=root))
        self.service = OfflineService(rag.Config(db=case / 'db', collection='routing'), case / 'documents')
        self.client = TestClient(create_app(self.service), client=('127.0.0.1', 50000))
        self.client.__enter__()
        self.headers = {'X-RAG-Token': self.client.get('/api/session').json()['token']}
        self.service.settings.save(self.service.settings.get().model_copy(update={
            'response_model': 'test-local:latest', 'vision_model': 'test-local:latest',
            'external_model': TEXT_MODEL, 'external_vision_model': VISION_MODEL}))
        uploaded = self.client.post('/api/admin/upload', headers=self.headers, data={'auto_index': 'true'}, files=[
            ('files', ('alfa.txt', 'El proveedor Acme entrega el contrato marco cada viernes.'.encode(), 'text/plain')),
            ('files', ('beta.txt', 'El proveedor Acme renueva el contrato marco en enero.'.encode(), 'text/plain'))])
        self.wait(uploaded.json()['job_id'])
        self.calls = []
        self.image = 'data:image/png;base64,' + base64.b64encode(picture()).decode()

    def tearDown(self):
        self.client.__exit__(None, None, None)

    def wait(self, job_id):
        for _ in range(400):
            job = self.client.get(f'/api/jobs/{job_id}').json()
            if job['status'] in {'done', 'error'}:
                self.assertEqual(job['status'], 'done', job)
                return job
            time.sleep(0.02)
        self.fail('Job did not complete')

    def provider(self, name):
        self.service.settings.save(self.service.settings.get().model_copy(update={'response_provider': name}))

    def local(self, messages, model, on_chunk=None, **options):
        reply = scripted(options.get('response_format'))
        self.calls.append({'provider': 'ollama', 'model': model, 'images': len(messages[-1].get('images', [])),
                           'structured': options.get('response_format') is not None})
        if on_chunk:
            on_chunk(reply)
        return reply, {'output_tokens': 3, 'done_reason': 'stop'}

    def cloud(self, messages, provider, model, api_key, on_chunk=None, **options):
        reply = scripted(options.get('response_format'))
        self.calls.append({'provider': provider, 'model': model, 'images': len(messages[-1].get('images', [])),
                           'structured': options.get('response_format') is not None, 'key': api_key})
        if on_chunk:
            on_chunk(reply)
        return reply, {'output_tokens': 3, 'done_reason': 'stop'}

    def ask(self, body):
        del self.calls[:]
        response = self.client.post('/api/query', headers=self.headers, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        return self.wait(response.json()['job_id'])

    def test_each_route_runs_on_local_ollama(self):
        with patch.object(rag, 'generate_ollama', side_effect=self.local), \
             patch('generation_providers.generate', side_effect=AssertionError('No cloud call with Ollama selected')):
            for name, body, route, generates in ROUTES:
                with self.subTest(route=name):
                    job = self.ask(body)
                    self.assertEqual(job['metrics']['retrieval_mode'], route)
                    self.assertEqual(bool(self.calls), generates)
                    self.assertEqual({call['provider'] for call in self.calls}, {'ollama'} if generates else set())
                    self.assertFalse(job['metrics'].get('cloud', False))
                    self.assertEqual(job['metrics'].get('images_used', 0), 0)

    def test_each_route_runs_on_a_cloud_provider_and_only_generation_reads_its_key(self):
        self.provider('groq')
        with patch.object(self.service.credentials, 'get', return_value=SECRET) as credential, \
             patch('generation_providers.generate', side_effect=self.cloud), \
             patch.object(rag, 'generate_ollama', side_effect=AssertionError('No local fallback')):
            for name, body, route, generates in ROUTES:
                with self.subTest(route=name):
                    credential.reset_mock()
                    job = self.ask(body)
                    self.assertEqual(job['metrics']['retrieval_mode'], route)
                    self.assertEqual(bool(self.calls), generates)
                    self.assertEqual(bool(credential.call_count), generates)
                    self.assertEqual({(call['provider'], call['model'], call['key']) for call in self.calls},
                                     {('groq', TEXT_MODEL, SECRET)} if generates else set())
                    self.assertEqual(bool(job['metrics'].get('cloud', False)), generates)

    def test_structured_routes_ask_for_a_schema_and_plain_answers_do_not(self):
        with patch.object(rag, 'generate_ollama', side_effect=self.local):
            for name, body, _route, generates in ROUTES:
                if generates:
                    with self.subTest(route=name):
                        self.ask(body)
                        self.assertEqual({call['structured'] for call in self.calls},
                                         {name in ('listing', 'shared', 'global')})

    def test_route_outputs(self):
        with patch.object(rag, 'generate_ollama', side_effect=self.local):
            catalog = self.ask(ROUTES[0][1])
            self.assertEqual((catalog['metrics']['documents_indexed'], catalog['sources']), (2, []))
            listing = self.ask(ROUTES[1][1])
            self.assertEqual((listing['metrics']['routing_mode'], listing['metrics']['distinct_items']), ('extraction', 1))
            self.assertIn('Acme', listing['answer'])
            shared = self.ask(ROUTES[2][1])
            self.assertEqual(shared['metrics']['intersection_sides'], ['alfa.txt', 'beta.txt'])
            self.assertEqual(shared['metrics']['intersection_passages'], [1, 1])
            table = self.ask(ROUTES[3][1])
            self.assertEqual((table['metrics']['answer_documents'], table['metrics']['answer_coverage_complete']), (2, True))
            self.assertEqual({source['file'] for source in table['sources']}, {'alfa.txt', 'beta.txt'})
            self.assertIn('| alfa\\.txt [1] | dato 1 |', table['answer'])
            focused = self.ask(ROUTES[4][1])
            self.assertEqual((focused['answer'], focused['metrics']['routing_mode']), ('Cada viernes [1].', 'automatic'))
            self.assertTrue(focused['metrics']['graph_enabled'])
            self.assertTrue(focused['sources'])
            search = self.ask(ROUTES[5][1])
            self.assertEqual(search['metrics']['routing_mode'], 'search_only')
            self.assertTrue(search['sources'])
            plain = self.ask(ROUTES[6][1])
            self.assertFalse(plain['metrics']['graph_enabled'])

    def test_user_images_always_take_the_focused_route_with_a_vision_model(self):
        cases = [('focused', {'question': '¿Qué conector aparece?'}), ('shared', {'question': SHARED})]
        with patch.object(self.service, 'model_capabilities', return_value=['vision']), \
             patch.object(rag, 'generate_ollama', side_effect=self.local):
            for name, body in cases:
                with self.subTest(provider='ollama', question=name):
                    job = self.ask({**body, 'images': [self.image]})
                    self.assertEqual(self.calls, [{'provider': 'ollama', 'model': 'test-local:latest', 'images': 1, 'structured': False}])
                    self.assertEqual((job['metrics']['retrieval_mode'], job['metrics']['images_used'], job['metrics']['visual_mode']),
                                     ('focused', 1, 'images'))
        self.provider('groq')
        with patch.object(self.service.credentials, 'get', return_value=SECRET), \
             patch('generation_providers.generate', side_effect=self.cloud), \
             patch.object(rag, 'generate_ollama', side_effect=AssertionError('No local fallback')):
            for name, body in cases:
                with self.subTest(provider='groq', question=name):
                    job = self.ask({**body, 'images': [self.image]})
                    self.assertEqual(self.calls, [{'provider': 'groq', 'model': VISION_MODEL, 'images': 1, 'structured': False, 'key': SECRET}])
                    self.assertEqual((job['metrics']['retrieval_mode'], job['metrics']['routing_mode'], job['metrics']['images_used']),
                                     ('focused', 'external_vision', 1))

    def test_images_are_refused_on_routes_that_generate_nothing(self):
        with patch.object(rag, 'generate_ollama', side_effect=self.local):
            for body in ({'question': '¿Cuántos documentos hay?'}, {'question': FOCUSED, 'search_only': True}):
                response = self.client.post('/api/query', headers=self.headers, json={**body, 'images': [self.image]})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.calls, [])

    def test_a_cloud_answer_without_a_usable_key_is_refused_before_queueing(self):
        from credential_store import CredentialError
        self.provider('groq')
        with patch.object(self.service.credentials, 'get', side_effect=CredentialError('Sin credencial.')), \
             patch('generation_providers.generate', side_effect=self.cloud):
            for name in ('shared', 'global', 'focused'):
                body = next(body for route, body, _mode, _generates in ROUTES if route == name)
                with self.subTest(route=name):
                    self.assertEqual(self.client.post('/api/query', headers=self.headers, json=body).status_code, 409)
            # Inventory and retrieval-only questions never need the provider.
            self.assertEqual(self.ask(ROUTES[0][1])['metrics']['retrieval_mode'], 'catalog')
            self.assertEqual(self.ask(ROUTES[5][1])['metrics']['routing_mode'], 'search_only')
        self.assertEqual(self.calls, [])

    def test_only_an_answer_written_by_the_model_is_marked_as_its_own_markdown(self):
        seen = []

        def generating(messages, model, on_chunk=None, **options):
            # Known before the first piece arrives, so a streamed answer is already rendered accordingly.
            seen.append(self.service.snapshot(self.service.active)['metrics'].get('model_markdown'))
            return self.local(messages, model, on_chunk=on_chunk, **options)

        with patch.object(rag, 'generate_ollama', side_effect=generating):
            marked = {name: self.ask(body)['metrics'].get('model_markdown') for name, body, _route, _generates in ROUTES}
        self.assertEqual(marked, {'catalog': None, 'listing': None, 'shared': None, 'global': False, 'focused': True,
                                  'search only': None, 'shared without graph': True, 'shared, search only': None})
        self.assertEqual([flag for flag in seen if flag is not None], [False, True, True])

    def test_on_a_lan_bind_only_the_server_host_spends_the_cloud_key(self):
        self.provider('groq')
        with patch.dict(os.environ, {'RAG_WEB_HOST': '192.168.1.111'}):
            app = create_app(self.service)

        def peer(address):
            client = TestClient(app, client=(address, 50001))
            self.addCleanup(client.close)
            return client, {'X-RAG-Token': client.get('/api/session').json()['token']}

        bodies = {name: body for name, body, _mode, _generates in ROUTES}
        remote, token = peer('192.168.1.25')
        with patch.object(self.service.credentials, 'get', return_value=SECRET) as credential, \
             patch('generation_providers.generate', side_effect=self.cloud):
            for name in ('listing', 'shared', 'global', 'focused'):
                with self.subTest(peer='remote', route=name):
                    self.assertEqual(remote.post('/api/query', headers=token, json=bodies[name]).status_code, 403)
            with_image = {'question': FOCUSED, 'images': [self.image]}
            self.assertEqual(remote.post('/api/query', headers=token, json=with_image).status_code, 403)
            # Inventory and retrieval alone stay available to the network.
            for name in ('catalog', 'search only'):
                response = remote.post('/api/query', headers=token, json=bodies[name])
                self.assertEqual(response.status_code, 202, response.text)
                self.wait(response.json()['job_id'])
            self.assertEqual((credential.call_count, self.calls), (0, []))
            for address in ('127.0.0.1', '192.168.1.111'):
                with self.subTest(peer=address):
                    local, own = peer(address)
                    response = local.post('/api/query', headers=own, json=bodies['focused'])
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(self.wait(response.json()['job_id'])['metrics']['provider'], 'groq')
            self.assertEqual([call['key'] for call in self.calls], [SECRET, SECRET])
        # A local model has no key to protect: the network keeps asking it.
        self.provider('ollama')
        with patch.object(rag, 'generate_ollama', side_effect=self.local):
            response = remote.post('/api/query', headers=token, json=bodies['focused'])
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.wait(response.json()['job_id'])['metrics']['provider'], 'ollama')


if __name__ == '__main__':
    unittest.main(verbosity=2)
