from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from server.pii_text import TextDetector
from server.pii_vault import VaultStore, PiiPreparationError
from server.profiles import windows_secret


class VaultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'vault.sqlite'
        self.detector = TextDetector(lambda _: [])

    def db(self):
        return sqlite3.connect(self.path)

    def store(self, secret=lambda value, protect: bytes(byte ^ 0xAF for byte in value)):
        return VaultStore(self.db, secret)

    def test_tags_are_atomic_scoped_and_survive_reopen(self):
        store = self.store()
        value = 'ООО «Северный маяк»'
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: store.open('scope', 'chat').text(value, self.detector), range(12)))
        self.assertEqual(set(results), {'[ORG_1]'})
        vault = self.store().open('scope', 'chat')
        self.assertEqual(vault.restore('[ORG_1]', {'[ORG_1]'}), value)
        self.assertEqual(self.store().open('scope', 'other').restore('[ORG_1]', {'[ORG_1]'}), '[ORG_1]')
        self.assertNotIn(value.encode(), self.path.read_bytes())

    def test_literal_tag_is_restored_once_and_provenance_applies(self):
        vault = self.store().open('scope', 'chat')
        masked = vault.text('ООО «Северный маяк» [ORG_1]', self.detector)
        self.assertNotEqual(masked.split()[-1], '[ORG_1]')
        self.assertEqual(vault.restore(masked, set(masked.split())), 'ООО «Северный маяк» [ORG_1]')
        self.assertEqual(vault.restore('[ORG_1]', set()), '[ORG_1]')

    def test_damaged_vault_fails_closed(self):
        store = self.store()
        store.open('scope', 'chat').text('ООО «Северный маяк»', self.detector)
        with closing(self.db()) as db, db:
            db.execute("UPDATE pii_vault SET payload=x'FF'")
        with self.assertRaises(PiiPreparationError):
            store.open('scope', 'chat')

    def test_same_requisite_in_numeric_and_text_representation(self):
        vault = self.store().open('scope', 'chat')
        encoded = vault.text('ИНН 7707083893', self.detector).split()[-1]
        self.assertEqual(vault.text(7707083893, self.detector, 'ИНН'), encoded)
        self.assertEqual(vault.restore(encoded, {encoded}, typed='integer'), 7707083893)
        self.assertEqual(vault.restore(encoded, {encoded}, typed='string'), '7707083893')

    @unittest.skipUnless(os.name == 'nt', 'Проверка Windows DPAPI')
    def test_dpapi_roundtrip(self):
        store = self.store(windows_secret)
        masked = store.open('scope', 'chat').text('ООО «Северный маяк»', self.detector)
        self.assertEqual(store.open('scope', 'chat').restore(masked, {masked}), 'ООО «Северный маяк»')
