from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

from server.agent import run
from server.pii_payload import PiiPayload
from server.pii_text import PiiPreparationError, TextDetector
from server.pii_vault import Vault


@contextmanager
def provider():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, data))
            if self.path == '/tokenize':
                reply = {'count': 100}
            elif 'stream_options' in data:
                self.send_error(400, 'stream_options rejected')
                return
            else:
                reply = {'choices': [{'message': {'role': 'assistant', 'content': 'Проверено [ORG_1]'},
                                      'finish_reason': 'stop'}]}
            encoded = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield {'url': f'http://127.0.0.1:{server.server_port}/v1', 'model': 'test', 'tokenizer': 'vllm'}, requests
        finally:
            server.shutdown()
            worker.join()


class TransportTests(unittest.TestCase):
    def test_tokenize_and_completion_retry_receive_only_prepared_messages(self):
        results = []
        pii = PiiPayload(Vault(), TextDetector(lambda _: []))
        with provider() as (profile, requests):
            run(profile, [{'role': 'user', 'content': 'ООО «Северный маяк»'}], [], None,
                lambda kind, data: results.append(data['text']) if kind == 'text' else None,
                threading.Event(), pii=pii)
        self.assertEqual([path for path, _ in requests], ['/tokenize', '/v1/chat/completions', '/v1/chat/completions'])
        for _, body in requests:
            self.assertEqual(body['messages'][0]['content'], '[ORG_1]')
            self.assertNotIn('_pii', body['messages'][0])
        self.assertIn('ООО «Северный маяк»', ''.join(results))

    def test_bad_later_image_prevents_both_http_requests(self):
        pii = PiiPayload(Vault(), TextDetector(lambda _: []))
        content = [{'type': 'text', 'text': 'ООО «Северный маяк»'},
                   {'type': 'image_url', 'image_url': {'url': 'https://example.org/untested.jpg'}}]
        with provider() as (profile, requests), self.assertRaises(PiiPreparationError):
            run(profile, [{'role': 'user', 'content': content}], [], None, lambda *_: None, threading.Event(), pii=pii)
        self.assertEqual(requests, [])
