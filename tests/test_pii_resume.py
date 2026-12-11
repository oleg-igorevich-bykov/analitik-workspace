import base64
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

from server.pii_text import TextDetector
from server.pii_image import Word, mask_image
from server.workplace import Workplace


class ResumeTests(unittest.TestCase):
    def open(self, path):
        app = Workplace(path)
        app.scope = 'owner'
        app.context = {'repo': 'org/erp', 'base': 'Test'}
        app.pii_detector = TextDetector(lambda _: [])
        return app

    def test_interrupted_turn_resumes_with_same_tag(self):
        profile = {'url': 'http://127.0.0.1:1/v1', 'model': 'test'}
        original = 'ООО «Северный маяк»'
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'history.sqlite'
            first = self.open(path)
            first_payload = []

            def fail(_, messages, *_args):
                first_payload.extend(messages)
                raise OSError('Оборвался поток')

            with patch('server.agent.completion', side_effect=fail), self.assertRaises(OSError):
                first.answer({'thread': 'a', 'question': original, 'profile': profile}, lambda *_: None, threading.Event())
            self.assertEqual(first_payload[-1]['content'], '[ORG_1]')
            second = self.open(path)
            visible = []

            def resume(_, messages, _tools, _cancelled, delta, _attempt):
                self.assertEqual(messages[-1]['content'], '[ORG_1]')
                delta('Результат [ORG_1]')
                return {'role': 'assistant', 'content': 'Результат [ORG_1]'}

            with patch('server.agent.completion', side_effect=resume):
                outcome = second.answer({'thread': 'a', 'resume': True, 'profile': profile},
                                        lambda kind, data: visible.append(data.get('text')) if kind == 'text' else None,
                                        threading.Event())
            self.assertEqual(outcome, 'done')
            self.assertEqual(''.join(visible), 'Результат ' + original)

    def test_old_transcript_jpeg_is_prepared_before_any_model_call(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite'
            canvas = Image.new('RGB', (360, 80), 'white')
            buffer = BytesIO()
            canvas.save(buffer, 'JPEG')
            encoded = 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode()
            transcript = [{'role': 'user', 'content': [{'type': 'text', 'text': 'ИНН 7707083893'},
                                                        {'type': 'image_url', 'image_url': {'url': encoded}}]}]
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE chats(id TEXT PRIMARY KEY,scope TEXT,title TEXT,display TEXT,transcript TEXT,updated INTEGER)')
                db.execute('INSERT INTO chats VALUES(?,?,?,?,?,?)', ('old', 'owner', 'Старый', '[]', json.dumps(transcript), 1))
            app = self.open(path)

            def mask(image, vault, detector):
                fixture = [[Word('ИНН', (12, 12, 54, 30), 95), Word('7707083893', (72, 12, 208, 30), 95)]]
                return mask_image(image, vault, detector, lambda _: fixture)

            def completion(_, messages, *_args):
                old = next(item['content'] for item in messages if isinstance(item.get('content'), list))
                self.assertIn('[INN_1]', old[0]['text'])
                self.assertNotEqual(old[1]['image_url']['url'], encoded)
                self.assertIn('[INN_1]', messages[-1]['content'])
                return {'role': 'assistant', 'content': 'Готово'}

            with patch('server.pii_payload.mask_image', side_effect=mask), patch('server.agent.completion', side_effect=completion):
                result = app.answer({'thread': 'old', 'question': 'Проверь ИНН 7707083893',
                                     'profile': {'model': 'fixture'}}, lambda *_: None, threading.Event())
            self.assertEqual(result, 'done')
