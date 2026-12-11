import json
from pathlib import Path
import tempfile
import unittest

from server.workplace import Workplace


class ArchiveTests(unittest.TestCase):
    def test_grouping_state_and_wrong_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite'
            app = Workplace(path)
            app.git, app.user = 'https://git.test', 'analyst'
            app.repos = ['one/a', 'one/b']
            app.context = {'repo': 'one/a', 'base': 'База тестирования'}
            own = json.dumps([app.git, app.user, 'one/a', '/F', 'c:\\test'])
            other_owner = json.dumps([app.git, 'another', 'one/a', '/F', 'c:\\test'])
            missing = json.dumps([app.git, app.user, 'one/c', '/F', 'c:\\test'])
            app.scope = own
            for scope, thread in ((own, 'own'), (other_owner, 'foreign'), (missing, 'missing')):
                turn = app.journal.begin(scope, thread, 'Одинаковый заголовок', {}, {}, {'base': 'База тестирования'})
                app.journal.status(turn, 'paused')
            self.assertEqual(app.threads(grouped=True)[0]['active'][0]['id'], 'own')
            marked = app.archive('own', True)
            self.assertGreater(marked['delete_at'], marked['archived_at'])
            self.assertEqual(app.archive('own', True), marked)
            self.assertEqual(app.thread('own')['archived_at'], marked['archived_at'])
            self.assertEqual(app.threads(grouped=True)[0]['archive'][0]['id'], 'own')
            with self.assertRaises(ValueError):
                app.archive('foreign', False)
            with self.assertRaises(ValueError):
                app.journal.begin(own, 'own', 'Новый ход', {}, {}, {})
            restored = app.archive('own', False)
            self.assertIsNone(restored['delete_at'])
            self.assertEqual(app.journal.active(own, 'own')['phase'], 'paused')
