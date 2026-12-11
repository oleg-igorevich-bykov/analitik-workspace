import base64
from contextlib import closing, contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw, ImageFont

from server.pii_text import ASSETS, TextDetector
from server.profiles import Profiles
from server.session import ActiveSession


FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'pii' / 'fields.json').read_text(encoding='utf-8'))
EXE = os.environ.get('PII_TEST_EXE')


@contextmanager
def local_sources():
    requests, arrived, release = [], threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            data = json.loads(raw)
            if self.path == '/tokenize':
                requests.append((self.path, raw))
                result = {'count': 256}
            elif self.path == '/v1/chat/completions':
                requests.append((self.path, raw))
                if not arrived.is_set():
                    arrived.set()
                    release.wait(25)
                result = {'choices': [{'message': {'role': 'assistant', 'content': 'Результат [INN_1]'},
                                      'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 256}}
            else:
                identifier = data.get('id')
                if identifier is None:
                    self.send_response(200)
                    self.end_headers()
                    return
                payload = {'protocolVersion': '2025-03-26'} if data.get('method') == 'initialize' else {'tools': []}
                result = {'jsonrpc': '2.0', 'id': identifier, 'result': payload}
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', requests, arrived, release
        finally:
            release.set()
            server.shutdown()
            thread.join()


def image_fixture():
    config = FIXTURE['screen']
    canvas = Image.new('RGB', tuple(config['size']), 'white')
    font = ImageFont.load_default(size=config['font_size'])
    for line in config['lines']:
        ImageDraw.Draw(canvas).text(tuple(line['at']), line['text'], font=font, fill='black')
    buffer = BytesIO()
    canvas.save(buffer, config['format'])
    return base64.b64encode(buffer.getvalue()).decode()


@contextmanager
def packed_worker(executable, work, sources):
    data, run = work / 'profile', work / 'run'
    data.mkdir()
    run.mkdir()
    ready = work / 'address'
    account, repository = 'tester', 'fixture/project'
    scope = json.dumps([sources, account, repository, '/F', 'c:\\fixture'])
    fixture_session = {'user': account, 'git': sources, 'gateway': sources, 'repos': [repository],
                       'scope': scope, 'context': {'repo': repository, 'base': 'Fixture',
                                                  'index': sources + '/mcp', 'project': 'fixture-project-main'},
                       'base': None, 'bases': {}, 'login': {'method': 'password', 'access': 'synthetic',
                                                           'tokens_url': sources + '/tokens', 'token_id': '1'}}
    ActiveSession(run / 'session.dpapi').write(fixture_session)
    Profiles(data).apply({'preset': 'custom', 'model': 'fixture', 'url': sources + '/v1',
                          'context_mode': 'manual', 'tokenizer': 'vllm'})
    env = {key: value for key, value in os.environ.items() if key not in {'TESSDATA_PREFIX', 'PYTHONPATH'}}
    env['PATH'] = str(Path(os.environ['SystemRoot']) / 'System32')
    process = subprocess.Popen([str(executable), '--worker', '--no-browser', '--data-dir', str(data),
                                '--run-dir', str(run), '--ready-file', str(ready)], cwd=work, env=env,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    address = secret = None

    def api(route, body=None):
        req = Request(address + '/api/' + route, data=json.dumps(body or {}).encode(), method='POST',
                      headers={'X-Workspace': secret, 'Content-Type': 'application/json'})
        with urlopen(req, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if response.headers.get_content_type() == 'application/json' else raw

    try:
        deadline = time.monotonic() + 45
        while process.poll() is None and time.monotonic() < deadline:
            if ready.is_file() and ready.stat().st_size:
                break
            time.sleep(0.1)
        if not ready.is_file():
            raise RuntimeError(f'Запуск EXE завершился со статусом {process.poll()}')
        address = ready.read_text(encoding='ascii')
        with urlopen(address, timeout=5) as response:
            html = response.read()
        if b'<div id="root">' not in html:
            raise RuntimeError('EXE не открыл собранный интерфейс')
        secret = re.search(rb'<meta name="workspace" content="([^"]+)"', html)[1].decode()
        yield api, address, data, repository
    finally:
        if process.poll() is None and secret:
            try:
                api('quit')
            except OSError:
                pass
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=6)


class FixtureTests(unittest.TestCase):
    @unittest.skipUnless((ASSETS / 'slovnet_ner_news_v1.tar').is_file(), 'Подготовьте локальные ресурсы')
    def test_text_coverage_and_observed_runtime(self):
        detector = TextDetector()
        misses, false_positives = [], []
        samples = FIXTURE['text']
        start = time.perf_counter()
        for item in samples:
            value = item['source']
            entities = [(finding.kind, value[finding.start:finding.end]) for finding in detector.find(value)]
            if (item['expected'], item['original']) not in entities:
                misses.append(item['expected'])
            false_positives.extend(entity for entity in entities if entity != (item['expected'], item['original']))
        cold = time.perf_counter() - start
        start = time.perf_counter()
        for item in samples:
            detector.find(item['source'])
        warm = time.perf_counter() - start
        false_positives.extend(entity for item in FIXTURE['controls'] for entity in detector.find(item))
        print(f'PII fixtures: text samples={len(samples)} misses={len(misses)} false_positives={len(false_positives)} '
              f'first_batch_seconds={cold:.3f} repeat_batch_seconds={warm:.3f}')
        self.assertEqual(misses, [])
        self.assertEqual(false_positives, [])


@unittest.skipUnless(EXE and os.name == 'nt', 'Укажите PII_TEST_EXE для проверки собранного Windows EXE')
class PackageTests(unittest.TestCase):
    def test_packed_worker_with_image_supplement_exchange_and_archive(self):
        executable = Path(EXE).resolve(strict=True)
        with tempfile.TemporaryDirectory() as directory, local_sources() as (sources, observed, arrived, release):
            work = Path(directory)
            with packed_worker(executable, work, sources) as (api, address, data, repository):
                if note := os.environ.get('PII_INTERACTIVE_READY'):
                    marker = Path(note)
                    screenshot_path = marker.with_suffix('.png')
                    screenshot_path.write_bytes(base64.b64decode(image_fixture()))
                    marker.write_text(address, encoding='ascii')
                    print(f'PII browser fixture: {address} · {screenshot_path}', flush=True)
                    until = time.monotonic() + 600
                    while marker.exists() and time.monotonic() < until:
                        if marker.with_suffix('.release').exists():
                            release.set()
                        time.sleep(0.2)
                    return
                self.assertEqual(api('state')['context']['repo'], repository)
                thread = 'package-thread'
                screenshot = api('attach', {'thread': thread, 'name': 'screenshot.png', 'content': image_fixture()})
                outputs, failures = [], []

                def chat():
                    try:
                        outputs.append(api('chat', {'thread': thread, 'question': 'Проверь ИНН 7707083893',
                                                     'attachment_ids': [screenshot['id']]}))
                    except Exception as error:
                        failures.append(error)

                stream = threading.Thread(target=chat)
                stream.start()
                try:
                    self.assertTrue(arrived.wait(25), f'Запрос не дошёл до приёмника: {outputs} {failures}')
                    target = api('thread', {'thread': thread})['turn']
                    receipt = api('chat/supplement', {'thread': thread, 'id': 'added', 'text': 'Проверь сумму 9999,50', 'turn': target})
                    self.assertEqual(receipt['state'], 'queued')
                finally:
                    release.set()
                    stream.join(35)
                self.assertFalse(failures)
                self.assertFalse(stream.is_alive())
                self.assertIn('Результат 7707083893', outputs[0].decode())
                exchanges = api('thread/exchange', {'thread': thread})['attempts']
                self.assertEqual(len(exchanges), len(observed))
                self.assertGreaterEqual(len(exchanges), 4)
                saved = api('thread/exchange/export', {'thread': thread}).splitlines()
                for line, (route, wire) in zip(saved, observed):
                    entry = json.loads(line)
                    self.assertEqual(entry['route'], route)
                    self.assertEqual(entry['request_body'].encode(), wire)
                    self.assertNotIn('7707083893', entry['request_body'])
                self.assertTrue(any('Проверь сумму' in item[1].decode() for item in observed[2:]))
                api('thread/archive', {'thread': thread, 'archived': True})
                self.assertEqual(api('threads', {'grouped': True})[0]['archive'][0]['id'], thread)
                self.assertTrue(api('thread/exchange', {'thread': thread})['attempts'])
                api('thread/archive', {'thread': thread, 'archived': False})
                self.assertEqual(api('threads', {'grouped': True})[0]['active'][0]['id'], thread)
                self.assertEqual(api('history/limit', {'limit_mib': 80})['limit_mib'], 80)
                api('thread/archive', {'thread': thread, 'archived': True})
                with closing(sqlite3.connect(data / 'history.sqlite')) as db, db:
                    db.execute('UPDATE chats SET archived_at=? WHERE id=?', (time.time() - 14 * 86400, thread))
                with self.assertRaises(HTTPError):
                    api('thread/exchange', {'thread': thread})
                self.assertEqual(api('history/cleanup')['removed'], 1)
                packaged = sum(item.stat().st_size for item in executable.parent.rglob('*') if item.is_file())
                print(f'PII package: {executable.name} bytes={packaged} sha256={sha256(executable.read_bytes()).hexdigest()}')

    @unittest.skipIf(os.environ.get('PII_INTERACTIVE_READY'), 'Запущена ручная проверка интерфейса')
    def test_packed_worker_blocks_missing_language_without_provider_requests(self):
        executable = Path(EXE).resolve(strict=True)
        with tempfile.TemporaryDirectory() as directory, local_sources() as (sources, observed, _, _):
            work = Path(directory)
            package = work / 'packed'
            shutil.copytree(executable.parent, package, ignore=shutil.ignore_patterns('rus.traineddata'))
            with packed_worker(package / executable.name, work, sources) as (api, _, _, _):
                with self.assertRaises(HTTPError) as captured:
                    api('attach', {'thread': 'unavailable', 'name': 'screenshot.png', 'content': image_fixture()})
                self.assertIn('моделей rus и eng', captured.exception.read().decode())
                self.assertEqual(observed, [])
