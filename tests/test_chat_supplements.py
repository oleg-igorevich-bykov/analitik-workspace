from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from server.pii_text import TextDetector
from server.workplace import Workplace


class SupplementTests(unittest.TestCase):
    def test_stale_target_cannot_join_a_later_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            app.context, app.scope = {'repo': 'one/a', 'base': 'Test'}, 'owner'
            old = app.journal.begin('owner', 'test', 'Рабочий чат', {}, {}, {})
            app.supplement('test', 'original', 'Первая правка', target=old)
            following = app.journal.finish('owner', 'test', old, [], [])['id']
            self.assertNotEqual(old, following)
            self.assertEqual(app.supplement('test', 'original', 'Первая правка', target=old)['id'], 'original')
            with self.assertRaisesRegex(ValueError, 'Ход изменился'):
                app.supplement('test', 'stale', 'Ответ для старого хода', target=old)
            fresh = app.supplement('test', 'fresh', 'Для текущего хода', target=following)
            self.assertEqual(fresh['turn'], following)

    def test_supplements_are_idempotent_and_join_the_next_model_step(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            app.context, app.scope = {'repo': 'one/a', 'base': 'Test'}, 'owner'
            app.pii_detector = TextDetector(lambda _: [])
            waiting, proceed = threading.Event(), threading.Event()
            calls, failures = [], []

            def provider(_, messages, *_args):
                calls.append(messages)
                if len(calls) == 1:
                    waiting.set()
                    if not proceed.wait(8):
                        raise TimeoutError('Тест задержал работу')
                return {'role': 'assistant', 'content': 'Готово'}

            def answer():
                try:
                    with app.run_lock:
                        app.answer({'thread': 'test', 'question': 'Начало', 'profile': {'model': 'test'}},
                                   lambda *_: None, threading.Event())
                except Exception as error:
                    failures.append(error)

            with patch('server.agent.completion', side_effect=provider):
                worker = threading.Thread(target=answer)
                worker.start()
                try:
                    self.assertTrue(waiting.wait(8))
                    first = app.supplement('test', 'a', 'ООО «Северный маяк»')
                    self.assertEqual(app.supplement('test', 'a', 'ООО «Северный маяк»'), first)
                    app.supplement('test', 'b', 'Уточнение 2')
                finally:
                    proceed.set()
                    worker.join(8)
            self.assertFalse(failures)
            self.assertEqual(len(calls), 2)
            self.assertIn('[ORG_1]', str(calls[1]))
            self.assertLess(str(calls[1]).index('[ORG_1]'), str(calls[1]).index('Уточнение 2'))
            self.assertEqual(str(app.thread('test')['messages']).count('Северный маяк'), 1)
