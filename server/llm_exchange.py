from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
import re
import sqlite3
import time
from urllib.parse import urlsplit
import zlib

from .journal import stamp


CAPTURE = ContextVar('llm_exchange_capture', default=None)
ATTEMPT = ContextVar('llm_exchange_attempt', default=None)
SUPPLEMENTS = ContextVar('llm_exchange_supplements', default=())
IMAGE = re.compile(rb'data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+')
PART = re.compile(rb'\x00([0-9a-f]{64})\x00')
PRIVATE = {'reasoning', 'reasoning_content', 'reasoning_details', 'thought', 'thought_signature', 'thinking', 'extra_content'}
SECRET = {'authorization', 'proxy-authorization', 'api_key', 'access_token', 'cookie', 'set-cookie'}


def public(value, authorization):
    if isinstance(value, dict):
        return {key: ('[Служебное поле скрыто]' if key.casefold() in PRIVATE | SECRET else public(item, authorization))
                for key, item in value.items()}
    if isinstance(value, list):
        return [public(item, authorization) for item in value]
    if isinstance(value, str) and authorization:
        return value.replace(authorization, '[Ключ скрыт]')
    return value


@contextmanager
def observing():
    """Enable observation only around a model API call, not a source call."""
    capture = CAPTURE.get()
    attempt = Request(capture) if capture else None
    token = ATTEMPT.set(attempt)
    try:
        yield attempt
    except BaseException:
        if attempt:
            attempt.finish(False)
        raise
    else:
        if attempt:
            attempt.finish(True)
    finally:
        ATTEMPT.reset(token)


@contextmanager
def linked_supplements(ids):
    token = SUPPLEMENTS.set(ids)
    try:
        yield
    finally:
        SUPPLEMENTS.reset(token)


class LlmExchange:
    def __init__(self, db, *, recover=False, reserve_db=None):
        self.db = db
        self.reserve_db = reserve_db or db
        with self.db() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS llm_exchange (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                               'scope TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL, route TEXT NOT NULL, '
                               'model TEXT, stamp TEXT NOT NULL, phase TEXT NOT NULL, status INTEGER, request BLOB NOT NULL)')
            connection.execute('CREATE INDEX IF NOT EXISTS llm_exchange_chat ON llm_exchange(scope,thread,id)')
            connection.execute('CREATE TABLE IF NOT EXISTS llm_exchange_parts (scope TEXT NOT NULL, thread TEXT NOT NULL, '
                               'digest TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY (scope,thread,digest))')
            connection.execute('CREATE TABLE IF NOT EXISTS llm_exchange_response (attempt INTEGER NOT NULL, '
                               'seq INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(attempt,seq))')
            if recover:
                connection.execute("UPDATE llm_exchange SET phase=CASE phase WHEN 'sending' THEN 'delivery_unknown' ELSE 'partial' END "
                                   "WHERE phase IN ('sending','receiving')")

    @contextmanager
    def capture(self, scope, thread, turn):
        token = CAPTURE.set((self, scope, thread, turn))
        try:
            yield
        finally:
            CAPTURE.reset(token)

    def begin(self, scope, thread, turn, url, body, authorization=''):
        decoded = json.loads(body)
        visible = public(decoded, authorization)
        if visible != decoded:
            body = json.dumps(visible, ensure_ascii=False).encode('utf-8')
        with self.db() as db:
            def store(match):
                chunk = match[0]
                key = sha256(chunk).hexdigest()
                if not db.execute('SELECT 1 FROM llm_exchange_parts WHERE scope=? AND thread=? AND digest=?',
                                  (scope, thread, key)).fetchone():
                    db.execute('INSERT INTO llm_exchange_parts(scope,thread,digest,data) VALUES(?,?,?,?)',
                               (scope, thread, key, zlib.compress(chunk)))
                return b'\0' + key.encode() + b'\0'

            request = zlib.compress(IMAGE.sub(store, body))
            model = visible.get('model')
            return db.execute('INSERT INTO llm_exchange(scope,thread,turn,route,model,stamp,phase,request) '
                              'VALUES(?,?,?,?,?,?,?,?)', (scope, thread, turn, urlsplit(url).path, model,
                                                         stamp(), 'sending', request)).lastrowid

    @staticmethod
    def record(row):
        return dict(zip(('id', 'turn', 'route', 'model', 'time', 'phase', 'status', 'attempt'), row))

    def list(self, scope, thread, after=0, limit=40):
        with self.db() as db:
            rows = db.execute('SELECT a.id,a.turn,a.route,a.model,a.stamp,a.phase,a.status, '
                              '(SELECT count(*) FROM llm_exchange AS b WHERE b.scope=a.scope AND b.thread=a.thread '
                              'AND b.turn=a.turn AND b.id<=a.id) FROM llm_exchange AS a '
                              'WHERE a.scope=? AND a.thread=? AND a.id>? ORDER BY a.id LIMIT ?',
                              (scope, thread, max(0, int(after)), max(1, min(int(limit), 100)))).fetchall()
        return [self.record(row) for row in rows]

    def detail(self, scope, thread, attempt):
        with self.db() as db:
            row = db.execute('SELECT a.id,a.turn,a.route,a.model,a.stamp,a.phase,a.status, '
                             '(SELECT count(*) FROM llm_exchange AS b WHERE b.scope=a.scope AND b.thread=a.thread '
                             'AND b.turn=a.turn AND b.id<=a.id),a.request FROM llm_exchange AS a '
                             'WHERE a.scope=? AND a.thread=? AND a.id=?', (scope, thread, attempt)).fetchone()
            if not row:
                raise ValueError('Попытка обмена не найдена в этом диалоге.')

            def load(match):
                data = db.execute('SELECT data FROM llm_exchange_parts WHERE scope=? AND thread=? AND digest=?',
                                  (scope, thread, match[1].decode())).fetchone()
                return zlib.decompress(data[0])

            request = PART.sub(load, zlib.decompress(row[-1])).decode('utf-8')
            unpacked = json.loads(request)
            visible = public(unpacked, '')
            if unpacked != visible:
                request = json.dumps(visible, ensure_ascii=False)
            response = []
            for (data,) in db.execute('SELECT data FROM llm_exchange_response WHERE attempt=? ORDER BY seq', (attempt,)):
                response.extend(json.loads(zlib.decompress(data)))
        return {**self.record(row[:-1]), 'request_body': request, 'response': response}

    def export(self, scope, thread):
        lines = []
        after = 0
        while page := self.list(scope, thread, after):
            for item in page:
                lines.append(json.dumps(self.detail(scope, thread, item['id']), ensure_ascii=False))
            after = page[-1]['id']
        return ('\n'.join(lines) + ('\n' if lines else '')).encode('utf-8')


class Request:
    def __init__(self, capture):
        self.exchange, self.scope, self.thread, self.turn = capture
        self.id = self.status = None
        self.parts = []
        self.pending_bytes = self.seq = 0
        self.last_sync = time.monotonic()
        self.authorization = ''

    def start(self, url, headers, body):
        self.authorization = headers.get('Authorization', '').removeprefix('Bearer ')
        try:
            self.id = self.exchange.begin(self.scope, self.thread, self.turn, url, body, self.authorization)
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_FULL:
                raise
            from .pii_text import PiiPreparationError
            raise PiiPreparationError('Недостаточно места для записи запроса в журнал обмена. Увеличьте лимит базы.') from error

    def received(self, status):
        self.status = status
        self._update('receiving')
        if self.id is not None and 200 <= status < 300 and SUPPLEMENTS.get():
            with self.exchange.db() as db:
                db.executemany("UPDATE chat_supplements SET state='sent',attempt=? WHERE scope=? AND thread=? AND client_id=? AND state='included'",
                               [(self.id, self.scope, self.thread, item) for item in SUPPLEMENTS.get()])

    def packet(self, data, kind='json'):
        if self.id is None:
            return
        if data == '[DONE]':
            value = data
        else:
            try:
                value = public(json.loads(data), self.authorization)
            except (ValueError, UnicodeError):
                value = {'notice': 'Провайдер вернул ответ без публичной структуры JSON.'}
        self.parts.append({'kind': kind, 'time': stamp(), 'data': value})
        self.pending_bytes += len(data)
        if self.pending_bytes >= 65_536 or len(self.parts) >= 30 or time.monotonic() - self.last_sync >= 0.45:
            self.flush()

    def flush(self):
        if not self.parts:
            return
        chunk = zlib.compress(json.dumps(self.parts, ensure_ascii=False).encode('utf-8'))
        with self.exchange.db() as db:
            db.execute('INSERT INTO llm_exchange_response(attempt,seq,data) VALUES(?,?,?)', (self.id, self.seq, chunk))
        self.seq += 1
        self.parts.clear()
        self.pending_bytes = 0
        self.last_sync = time.monotonic()

    def _update(self, phase):
        if self.id is not None:
            with self.exchange.reserve_db() as db:
                db.execute('UPDATE llm_exchange SET phase=?,status=? WHERE id=?', (phase, self.status, self.id))

    def finish(self, complete):
        if self.id is None:
            return
        try:
            self.flush()
        except (sqlite3.OperationalError, ValueError) as error:
            from .history_storage import HistoryFull
            if not isinstance(error, HistoryFull) and getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_FULL:
                raise
            self._update('partial')
            from .pii_text import PiiPreparationError
            raise PiiPreparationError('Свободное место в базе закончилось. В журнале осталась доступная часть ответа.') from error
        if self.status is None:
            phase = 'delivery_unknown'
        elif self.status >= 400:
            phase = 'http_error'
        else:
            phase = 'complete' if complete else 'partial'
        self._update(phase)
