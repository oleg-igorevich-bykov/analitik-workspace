from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest

from server.history_storage import HistoryFull
from server.workplace import Workplace


class StorageTests(unittest.TestCase):
    def test_expiry_removes_dependent_rows_at_exact_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            app.context, app.scope = {'repo': 'one/a', 'base': 'Test'}, 'owner'
            now = 1000
            app.storage.clock = lambda: now
            expired = app.journal.begin('owner', 'expired', 'Архив', {}, {}, {})
            app.journal.status(expired, 'paused')
            app.archive('expired', True)
            app.journal.begin('owner', 'active', 'Активный', {}, {}, {})
            now += 14 * 86400 - 1
            self.assertEqual(app.storage.clean(), 0)
            self.assertEqual(app.thread('expired')['title'], 'Архив')
            now += 1
            self.assertEqual(app.storage.clean(), 1)
            self.assertEqual(app.journal.turns('owner', 'expired'), [])
            self.assertEqual(app.journal.events(expired), [])
            self.assertEqual(app.thread('active')['title'], 'Активный')

    def test_user_limit_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite'
            app = Workplace(path)
            self.assertEqual(app.storage.stats()['limit_mib'], 512)
            app.storage.limit(80)
            self.assertEqual(Workplace(path).storage.stats()['limit_mib'], 80)

    def test_quota_serializes_growth_and_reserves_end_of_turn_space(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            app.scope = 'owner'
            turn = app.journal.begin('owner', 'active', 'Активный', {}, {}, {})
            with app.storage.raw() as db:
                db.execute("INSERT INTO chat_preferences(name,value) VALUES('history_limit_mib',1)")
                db.execute('CREATE TABLE fixture_payload (slot INTEGER PRIMARY KEY, data BLOB NOT NULL)')

            def append(slot):
                try:
                    with app.db() as db:
                        db.execute('INSERT INTO fixture_payload(slot,data) VALUES(?,randomblob(560000))', (slot,))
                except HistoryFull:
                    return False
                return True

            with ThreadPoolExecutor(2) as workers:
                self.assertEqual(sorted(workers.map(append, (1, 2))), [False, True])
            app.journal.status(turn, 'interrupted', 'Исчерпана квота')
            self.assertEqual(app.journal.active('owner', 'active')['reason'], 'Исчерпана квота')
            stats = app.storage.stats('owner')
            self.assertLessEqual(stats['physical_bytes'], 1024 * 1024)
            self.assertIn('vault', stats['breakdown'])

    def test_event_compression_preserves_order_and_full_values_after_vacuum(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            value = {'id': 'step', 'result': {'text': 'Ячейка ' * 1400}, 'error': False}
            turn = app.journal.begin('owner', 'one', 'Активный', {}, {}, {})
            app.journal.record(turn, 'result', value)
            with app.db() as db:
                self.assertEqual(db.execute("SELECT typeof(data) FROM events WHERE kind='result'").fetchone()[0], 'blob')
            before = app.journal.events(turn)
            app.storage.compact()
            self.assertEqual(app.journal.events(turn), before)
            self.assertEqual(app.journal.result('owner', 'one', 'step')['result'], value['result'])
