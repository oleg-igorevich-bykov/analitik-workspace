from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
from threading import Lock, Timer
import time

from .journal import ARCHIVE_SECONDS
from .pii_text import PiiPreparationError


MIB = 1024 * 1024
DEFAULT_MIB = 512
MINIMUM_MIB = 64


class HistoryFull(PiiPreparationError):
    def __init__(self):
        super().__init__('Недостаточно места в базе диалогов. Увеличьте лимит базы или дождитесь очистки просроченного архива.')


def stable_order(db, table):
    if 'order_seq' not in {row[1] for row in db.execute(f'PRAGMA table_info({table})')}:
        db.execute(f'ALTER TABLE {table} ADD COLUMN order_seq INTEGER')
        db.execute(f'UPDATE {table} SET order_seq=rowid')
    db.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS {table}_stable_order ON {table}(order_seq)')
    db.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_assign_order AFTER INSERT ON {table} WHEN new.order_seq IS NULL '
               f'BEGIN UPDATE {table} SET order_seq=(SELECT COALESCE(max(order_seq),0)+1 FROM {table}) WHERE id=new.id; END')


def _pragma(db, name):
    return db.execute(f'PRAGMA {name}').fetchone()[0]


class HistoryStorage:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.timer = None
        self.timer_lock = Lock()
        with self.raw() as db:
            db.execute('CREATE TABLE IF NOT EXISTS write_retention (id TEXT PRIMARY KEY, scope TEXT NOT NULL, '
                       'binding TEXT NOT NULL, object TEXT NOT NULL, ref TEXT NOT NULL, signature TEXT NOT NULL)')
            self.upper = _pragma(db, 'max_page_count=4294967294') * _pragma(db, 'page_size') // MIB
        while self.clean(reschedule=False):
            pass
        self.reschedule()

    @contextmanager
    def raw(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    @staticmethod
    def configured(db):
        row = db.execute("SELECT value FROM chat_preferences WHERE name='history_limit_mib'").fetchone()
        return int(row[0]) if row else DEFAULT_MIB

    def limit(self, mib):
        if type(mib) is not int or not MINIMUM_MIB <= mib <= self.upper:
            raise ValueError(f'Допустимый максимум базы — от {MINIMUM_MIB} до {self.upper} МиБ.')
        with self.raw() as db:
            db.execute("INSERT INTO chat_preferences(name,value) VALUES('history_limit_mib',?) "
                       'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (mib,))
        return self.stats()

    @contextmanager
    def connection(self, *, reserve=False):
        try:
            with self.raw() as db:
                page_size = _pragma(db, 'page_size')
                current_pages = _pragma(db, 'page_count')
                free_pages = _pragma(db, 'freelist_count')
                configured = self.configured(db) * MIB // page_size
                ceiling = configured if reserve else configured - configured // 16
                enforced = _pragma(db, f'max_page_count={max(current_pages, ceiling)}')
                if enforced < min(current_pages, ceiling):
                    raise HistoryFull()
                yield db
                if db.in_transaction:
                    pages = _pragma(db, 'page_count')
                    used = pages - _pragma(db, 'freelist_count')
                    target = max(ceiling, current_pages - free_pages)
                    if pages > max(current_pages, ceiling) or used > target:
                        raise HistoryFull()
        except (sqlite3.OperationalError, HistoryFull) as error:
            if isinstance(error, sqlite3.OperationalError) and getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_FULL:
                raise
            self.clean()
            raise HistoryFull() from error

    def require_space(self, amount):
        with self.raw() as db:
            page_size = _pragma(db, 'page_size')
            stored = (_pragma(db, 'page_count') - _pragma(db, 'freelist_count')) * page_size
            ceiling = self.configured(db) * MIB * 15 // 16
        if ceiling - stored < amount:
            self.clean()
            with self.raw() as db:
                free = (_pragma(db, 'page_count') - _pragma(db, 'freelist_count')) * page_size
                if ceiling - free < amount:
                    raise HistoryFull()

    def stats(self, scope=None):
        with self.raw() as db:
            size, total, free = [_pragma(db, name) for name in ('page_size', 'page_count', 'freelist_count')]
            limit = self.configured(db)
            result = {'limit_mib': limit, 'max_mib': self.upper, 'physical_bytes': self.path.stat().st_size,
                      'page_size': size, 'used_pages': total - free, 'free_pages': free,
                      'temporary_bytes': sum(item.stat().st_size for suffix in ('-wal', '-shm', '-journal')
                                             if (item := self.path.with_name(self.path.name + suffix)).is_file()),
                      'warning': (total - free) * size >= limit * MIB * 25 // 32,
                      'over_target': total * size > limit * MIB}
            if scope is not None:
                measures = {
                    'chats': ('chats', 'length(CAST(display AS BLOB))+length(CAST(transcript AS BLOB))'),
                    'exchange': ('llm_exchange', 'length(request)+COALESCE((SELECT sum(length(data)) FROM llm_exchange_response WHERE attempt=llm_exchange.id),0)'),
                    'exchange_images': ('llm_exchange_parts', 'length(data)'),
                    'events': ('events JOIN turns ON events.turn=turns.id', 'length(CAST(events.data AS BLOB))'),
                    'attachments': ('attachments', 'length(CAST(excerpt AS BLOB))+COALESCE(length(CAST(pii AS BLOB)),0)'),
                    'artifacts': ('artifacts', 'length(data)'),
                    'vault': ('pii_vault', 'length(payload)'),
                }
                result['breakdown'] = {name: db.execute(f'SELECT COALESCE(sum({expression}),0) FROM {table} WHERE scope=?',
                                                        (scope,)).fetchone()[0] for name, (table, expression) in measures.items()}
                result['breakdown_method'] = 'value_estimate'
                if not any(db.execute(f'SELECT 1 FROM {table} WHERE scope<>? LIMIT 1', (scope,)).fetchone()
                           for table, _ in measures.values()):
                    try:
                        allocated = dict(db.execute('SELECT name,sum(pgsize) FROM dbstat GROUP BY name'))
                    except sqlite3.OperationalError:
                        pass
                    else:
                        for name, tables in {'chats': ('chats', 'turns'), 'exchange': ('llm_exchange', 'llm_exchange_response'),
                                             'exchange_images': ('llm_exchange_parts',), 'events': ('events',),
                                             'attachments': ('attachments',), 'artifacts': ('artifacts',),
                                             'vault': ('pii_vault',)}.items():
                            result['breakdown'][name] = sum(allocated.get(table, 0) for table in tables)
                        result['breakdown_method'] = 'dbstat'
        return result

    def reschedule(self):
        with self.timer_lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            with self.raw() as db:
                nearest, = db.execute('SELECT min(archived_at) FROM chats WHERE archived_at IS NOT NULL').fetchone()
            if nearest is not None:
                self.timer = Timer(max(0.1, nearest + ARCHIVE_SECONDS - self.clock()), self.clean)
                self.timer.daemon = True
                self.timer.start()

    def clean(self, *, reschedule=True):
        with self.raw() as db:
            db.execute('BEGIN IMMEDIATE')
            candidates = db.execute('SELECT id,scope FROM chats WHERE archived_at IS NOT NULL AND archived_at<=? '
                                    'ORDER BY archived_at LIMIT 20', (self.clock() - ARCHIVE_SECONDS,)).fetchall()
            for thread, scope in candidates:
                args = (scope, thread)
                self._retain_write_guards(db, *args)
                db.execute('DELETE FROM events WHERE turn IN (SELECT id FROM turns WHERE scope=? AND thread=?)', args)
                db.execute('DELETE FROM llm_exchange_response WHERE attempt IN (SELECT id FROM llm_exchange WHERE scope=? AND thread=?)', args)
                for table in ('chat_supplements', 'write_proposals', 'attachments', 'artifacts', 'pii_vault',
                              'llm_exchange_parts', 'llm_exchange', 'turns'):
                    db.execute(f'DELETE FROM {table} WHERE scope=? AND thread=?', args)
                db.execute('DELETE FROM chats WHERE scope=? AND id=?', args)
        if reschedule:
            self.reschedule()
        return len(candidates)

    @staticmethod
    def _retain_write_guards(db, scope, thread):
        from .writes import Writes

        rows = db.execute("SELECT id,binding,data FROM write_proposals WHERE scope=? AND thread=? AND status='reviewed' "
                          "AND json_extract(data,'$.replacement_id') IS NULL", (scope, thread)).fetchall()
        for key, binding, raw in rows:
            data = json.loads(raw)
            request = data['request']
            if request['operation'] == 'create' and Writes._unchanged(data):
                signature = sha256(Writes._create_values(request).encode()).hexdigest()
                db.execute('INSERT OR IGNORE INTO write_retention(id,scope,binding,object,ref,signature) VALUES(?,?,?,?,?,?)',
                           (key, scope, binding, request['object'].casefold(), request['ref'], signature))

    def compact(self):
        before = self.path.stat().st_size
        if shutil.disk_usage(self.path.parent).free < 2 * before:
            raise ValueError('Для уменьшения базы недостаточно свободного места на диске.')
        with self.raw() as db:
            db.execute('VACUUM')
            if _pragma(db, 'quick_check') != 'ok':
                raise ValueError('SQLite сообщила об ошибке проверки целостности.')
        return {'before': before, 'after': self.path.stat().st_size}
