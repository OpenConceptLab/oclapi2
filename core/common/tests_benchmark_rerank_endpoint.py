import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from django.test import SimpleTestCase

from core.common.search import Reranker
from tools.benchmark_rerank_endpoint import Endpoint, EndpointError, compare_scores, measure_load


class BenchmarkRerankEndpointTest(SimpleTestCase):
    """The benchmark must refuse every answer that the API's client refuses."""

    def setUp(self):
        test = self
        self.answer = lambda texts: [{'index': index, 'score': 0.5} for index in range(len(texts))]

        class RerankEndpoint(BaseHTTPRequestHandler):
            def do_POST(self):  # pylint: disable=invalid-name
                texts = json.loads(self.rfile.read(int(self.headers['Content-Length'])))['texts']
                body = json.dumps(test.answer(texts)).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # pylint: disable=arguments-differ
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), RerankEndpoint)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {'RERANKER_SERVICE_URL': f'http://127.0.0.1:{server.server_port}', 'RERANKER_SERVICE_TOKEN': ''}
        with patch.dict('os.environ', env):
            self.endpoint = Endpoint(batch_size=2, timeout=5)

    def test_scores_go_to_their_texts_when_answers_are_out_of_order(self):
        scores = {'a': 0.1, 'b': 0.9, 'c': 0, 'd': 1}
        self.answer = lambda texts: sorted(
            [{'index': index, 'score': scores[text]} for index, text in enumerate(texts)],
            key=lambda item: item['score'], reverse=True)

        self.assertEqual(asyncio.run(self.endpoint.score('query', list(scores))), scores)

    def test_refuses_the_answers_the_api_refuses(self):
        valid = {'index': 0, 'score': 0.5}
        answers = {
            'text score': [valid, {'index': 1, 'score': '0.8'}],
            'boolean score': [valid, {'index': 1, 'score': True}],
            'null score': [valid, {'index': 1, 'score': None}],
            'no score': [valid, {'index': 1}],
            'NaN score': [valid, {'index': 1, 'score': float('nan')}],
            'infinite score': [valid, {'index': 1, 'score': float('inf')}],
            'text index': [valid, {'index': '1', 'score': 0.5}],
            'boolean index': [valid, {'index': True, 'score': 0.5}],
            'negative index': [valid, {'index': -1, 'score': 0.5}],
            'index past the end': [valid, {'index': 2, 'score': 0.5}],
            'repeated index': [valid, valid],
            'missing text': [valid],
            'extra text': [valid, {'index': 1, 'score': 0.5}, {'index': 2, 'score': 0.5}],
            'not a list': {'error': 'overloaded'},
            'list of numbers': [0.5, 0.5],
        }
        for label, answer in answers.items():
            with self.subTest(label):
                with self.assertRaises((ValueError, TypeError, KeyError)):
                    Reranker._read_batch_scores(answer, 2)  # pylint: disable=protected-access
                self.answer = lambda texts, answer=answer: answer
                with self.assertRaises(EndpointError):
                    asyncio.run(self.endpoint.score('query', ['a', 'b']))

    def test_refuses_scores_outside_0_to_1(self):
        for score in (-0.1, 1.1, 10 ** 400):
            with self.subTest(score=str(score)[:5]):
                self.answer = lambda texts, score=score: [{'index': 0, 'score': score}]
                with self.assertRaises(EndpointError):
                    asyncio.run(self.endpoint.score('query', ['a']))

    def test_text_scores_stop_the_comparison_and_count_as_failed_calls(self):
        self.answer = lambda texts: [{'index': 0, 'score': '0.8'}]
        cases = {
            'rankings': [{'query': 'query', 'candidates': [['a']]}],
            'scores': [{'query': 'query', 'text': 'a', 'score': 0.8, 'tokens': 4}],
        }

        with self.assertRaises(EndpointError):
            asyncio.run(compare_scores(self.endpoint, cases, [99]))
        with patch('builtins.print') as print_mock:
            self.assertTrue(asyncio.run(measure_load(self.endpoint, cases, 1, 0.1)))
        self.assertIn('1 x invalid score in the answer', print_mock.call_args.args[0])
