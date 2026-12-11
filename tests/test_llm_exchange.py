import json
from pathlib import Path
import tempfile
import threading
import unittest

from server.agent import run
from server.llm_exchange import LlmExchange
from server.workplace import Workplace
from test_pii_transport import provider


class ExchangeTests(unittest.TestCase):
    def test_captures_prepared_bodies_and_retries_in_the_owning_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            exchange = LlmExchange(app.db)
            with provider() as (profile, requests), exchange.capture('scope', 'chat', 'turn'):
                run({**profile, 'key': 'local-test-key'}, [{'role': 'user', 'content': 'control'}], [], None,
                    lambda *_: None, threading.Event())
            entries = exchange.list('scope', 'chat')
            self.assertEqual([entry['status'] for entry in entries], [200, 400, 200])
            for saved, (_, received) in zip(entries, requests):
                detail = exchange.detail('scope', 'chat', saved['id'])
                self.assertEqual(detail['request_body'].encode(), json.dumps(received, ensure_ascii=False).encode())
                self.assertNotIn('local-test-key', json.dumps(detail))
            self.assertEqual(exchange.list('other', 'chat'), [])
            self.assertEqual(len(exchange.export('scope', 'chat').splitlines()), 3)

    def test_restart_marks_unfinished_calls_and_hides_closed_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite'
            app = Workplace(path)
            exchange = app.llm_exchange
            body = b'{"model":"fixture","messages":[{"role":"assistant","reasoning_content":"sealed fixture"}]}'
            uncertain = exchange.begin('scope', 'chat', 'turn', 'http://local/tokenize', body)
            partial = exchange.begin('scope', 'chat', 'turn', 'http://local/v1/chat/completions', body)
            with app.db() as db:
                db.execute("UPDATE llm_exchange SET phase='receiving',status=200 WHERE id=?", (partial,))
            recovered = Workplace(path, recover=True).llm_exchange
            self.assertEqual([item['phase'] for item in recovered.list('scope', 'chat')], ['delivery_unknown', 'partial'])
            self.assertEqual(recovered.detail('scope', 'chat', uncertain)['phase'], 'delivery_unknown')
            exported = recovered.export('scope', 'chat').decode()
            self.assertNotIn('sealed fixture', exported)
            self.assertIn('Служебное поле скрыто', exported)
