from contextlib import closing, contextmanager, nullcontext
import json
import re
import sqlite3
from threading import RLock
import unicodedata

from .pii_text import FORMATS, TAGS, PiiPreparationError, digits
from .profiles import windows_secret


def identity(kind, original):
    value = unicodedata.normalize('NFKC', str(original))
    if kind in FORMATS:
        value = digits(value)
        if kind == 'PHONE' and len(value) == 11:
            value = '7' + value[1:]
    elif kind in {'ORG', 'PER'}:
        value = ' '.join(re.sub('[«»„“”"]', '', value.casefold()).split())
    return kind, value


class VaultStore:
    def __init__(self, db, secret=windows_secret):
        self.db = db
        self.secret = secret
        with self.connection() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS pii_vault ('
                               'scope TEXT NOT NULL, thread TEXT NOT NULL, payload BLOB NOT NULL, '
                               'PRIMARY KEY(scope,thread))')

    @contextmanager
    def connection(self):
        connection = self.db()
        if isinstance(connection, sqlite3.Connection):
            with closing(connection), connection:
                yield connection
        else:
            with connection as db:
                yield db

    def open(self, scope, thread):
        vault = Vault(self, (scope, thread))
        vault.entries()
        return vault


class Vault:
    def __init__(self, store=None, owner=None):
        self.store = store
        self.owner = owner
        self.temporary = {}
        self.lock = RLock()

    def _load(self, db):
        if db is None:
            return self.temporary
        row = db.execute('SELECT payload FROM pii_vault WHERE scope=? AND thread=?', self.owner).fetchone()
        if row is None:
            return {}
        try:
            owner, entries = json.loads(self.store.secret(row[0], False))
            if owner != list(self.owner) or not isinstance(entries, dict):
                raise ValueError('invalid owner or mapping')
            return entries
        except Exception as error:
            raise PiiPreparationError('Словарь тегов этого диалога повреждён или недоступен. Откройте диалог под прежней учётной записью Windows или начните новый.') from error

    def entries(self):
        with self.lock, (self.store.connection() if self.store else nullcontext()) as db:
            return self._load(db).copy()

    def assign(self, values):
        values = list(values)
        if not values:
            return []
        with self.lock, (self.store.connection() if self.store else nullcontext()) as db:
            if db is not None:
                db.execute('BEGIN IMMEDIATE')
            entries = self._load(db)
            index = {identity(tag[1:tag.rindex('_')], originals[0]): tag for tag, originals in entries.items()}
            assigned = []
            counters = {}
            for tag in entries:
                kind, _, number = tag[1:-1].rpartition('_')
                counters[kind] = max(counters.get(kind, 0), int(number))
            changed = False
            for kind, value in values:
                key = identity(kind, value)
                if key not in index:
                    counters[kind] = counters.get(kind, 0) + 1
                    tag = f'[{kind}_{counters[kind]}]'
                    entries[tag] = [value]
                    index[key] = tag
                    changed = True
                tag = index[key]
                if not any(type(value) is type(existing) and value == existing for existing in entries[tag]):
                    entries[tag].append(value)
                    changed = True
                assigned.append(tag)
            if changed and db is not None:
                try:
                    data = json.dumps([self.owner, entries], ensure_ascii=False).encode('utf-8')
                    protected = self.store.secret(data, True)
                except Exception as error:
                    raise PiiPreparationError('Не удалось защитить словарь тегов с помощью Windows DPAPI.') from error
                db.execute('INSERT INTO pii_vault(scope,thread,payload) VALUES(?,?,?) '
                           'ON CONFLICT(scope,thread) DO UPDATE SET payload=excluded.payload', (*self.owner, protected))
            return assigned

    def text(self, value, detector, key=None, tags=None):
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            return value
        source = str(value)
        matches = detector.find(source, key)
        if not matches:
            return value
        originals = [(m.kind, value if not isinstance(value, str) and m.start == 0 and m.end == len(source)
                      else source[m.start:m.end]) for m in matches]
        assigned = self.assign(originals)
        if tags is not None:
            tags.update(assigned)
        fragments = []
        cursor = 0
        for match, tag in zip(matches, assigned):
            fragments.extend((source[cursor:match.start], tag))
            cursor = match.end
        return ''.join((*fragments, source[cursor:]))

    def restore(self, text, allowed, *, typed=False, strict=False):
        if not isinstance(text, str) or '[' not in text:
            return text
        entries = self.entries()

        def get(tag, expected=None):
            if tag in allowed and tag in entries:
                values = entries[tag]
                if expected == 'integer':
                    matched = next((v for v in values if type(v) is int), None)
                    return matched if matched is not None else int(str(values[0]))
                if expected == 'number':
                    matched = next((v for v in values if type(v) in (int, float)), None)
                    return matched if matched is not None else float(str(values[0]))
                if expected == 'string':
                    return next((v for v in values if type(v) is str), str(values[0]))
                return values[0]
            if strict:
                raise ValueError('В аргументе неизвестный тег. Уточните значение в чате.')
            return tag

        if typed and TAGS.fullmatch(text):
            return get(text, typed)
        return TAGS.sub(lambda match: str(get(match[0])), text)
