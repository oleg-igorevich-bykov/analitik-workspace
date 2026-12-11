from datetime import datetime, timezone
import json
import time
import uuid
import zlib


ARCHIVE_SECONDS = 14 * 24 * 60 * 60


def scope_components(scope):
    try:
        components = json.loads(scope)
        if isinstance(components, list) and len(components) == 5 and all(isinstance(part, str) for part in components):
            return components
    except (TypeError, ValueError):
        pass
    return None


def chat_mutable(db, scope, thread):
    owner = db.execute('SELECT scope,archived_at FROM chats WHERE id=?', (thread,)).fetchone()
    if owner and owner[0] != scope:
        raise ValueError('Диалог недоступен в текущем контексте.')
    if owner and owner[1] is not None:
        raise ValueError('Восстановите диалог из архива, чтобы продолжить работу.')


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def load_event(value):
    return json.loads(zlib.decompress(value) if isinstance(value, bytes) else value)


def stamp():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def project(events):
    parts = []
    indexed = {}
    resumed = False
    for event in events:
        kind, data = event["kind"], event["data"]
        if kind == "text":
            if parts and parts[-1]["type"] == "text":
                parts[-1]["text"] += ("\n\n" if resumed else "") + data["text"]
            else:
                parts.append({"type": "text", "text": data["text"]})
            resumed = False
        elif kind == "tool":
            part = {"type": "tool-call", "toolCallId": data["id"], "toolName": data["name"],
                    "args": data["args"], "argsText": dump(data["args"])}
            parts.append(part)
            indexed[data["id"]] = part
            resumed = False
        elif kind == "result" and data["id"] in indexed:
            indexed[data["id"]].update(result=data["result"], isError=data["error"])
        elif kind == "status" and data["phase"] == "running" and parts:
            resumed = True
    return {"role": "assistant", "content": parts}


def project_messages(events):
    result, parts = [], []
    for event in events:
        if event['kind'] != 'supplement':
            parts.append(event)
            continue
        if assistant := project(parts)['content']:
            result.append({'role': 'assistant', 'content': assistant})
        parts = []
        for item in event['data']['items']:
            result.append({'role': 'user', 'content': [{'type': 'text', 'text': item['text']}]})
    assistant = project(parts)
    if assistant['content'] or not result:
        result.append(assistant)
    return result


def previous_rlm_session(events):
    """Rebuild a session reference for turns saved before RLM had its own checkpoint."""
    starts = {}
    ends = set()
    session = None
    for event in events:
        kind, data = event["kind"], event["data"]
        if kind == "dispatch" and data["name"] == "rlm_start":
            starts[data["id"]] = data["args"]
        elif kind == "dispatch" and data["name"] == "rlm_end":
            ends.add(data["id"])
        elif kind == "result" and not data["error"]:
            result = data.get("full_result", data["result"])
            if data["id"] in starts and isinstance(result, dict) and result.get("session_id"):
                session = {"session_id": result["session_id"], "start_args": starts[data["id"]]}
            elif data["id"] in ends:
                session = None
        elif kind == "cleanup" and data["name"] == "rlm_end" and session:
            session = {**session, "session_id": None}
    return session


class Journal:
    def __init__(self, workplace, recover=False):
        from .history_storage import stable_order

        self.db = workplace.db
        self.reserve_db = lambda: workplace.db(reserve=True)
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, scope TEXT NOT NULL, thread TEXT NOT NULL,"
                       "phase TEXT NOT NULL, reason TEXT, original TEXT NOT NULL, snapshot TEXT NOT NULL, meta TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS turns_by_thread ON turns(scope, thread)")
            stable_order(db, 'turns')
            db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, turn TEXT NOT NULL, stamp TEXT NOT NULL,"
                       "kind TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS events_by_turn ON events(turn, seq)")
            if 'step' not in {row[1] for row in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN step TEXT')
                db.execute("UPDATE events SET step=json_extract(data,'$.id') WHERE kind='result' AND typeof(data)='text'")
            db.execute('CREATE TABLE IF NOT EXISTS chat_supplements (seq INTEGER PRIMARY KEY AUTOINCREMENT, '
                       'scope TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL, client_id TEXT NOT NULL, '
                       'stamp TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL, attempt INTEGER, target TEXT, UNIQUE(scope,thread,client_id))')
            if 'target' not in {row[1] for row in db.execute('PRAGMA table_info(chat_supplements)')}:
                db.execute('ALTER TABLE chat_supplements ADD COLUMN target TEXT')
                db.execute('UPDATE chat_supplements SET target=turn')
            db.execute('CREATE INDEX IF NOT EXISTS chat_supplements_turn ON chat_supplements(turn,state,seq)')
            if recover:
                for (turn,) in db.execute("SELECT id FROM turns WHERE phase='running'").fetchall():
                    self._event(db, turn, "status", {"phase": "interrupted", "reason": "Сервер чата перезапустился."})
                db.execute("UPDATE turns SET phase='interrupted', reason=? WHERE phase='running'", ("Сервер чата перезапустился.",))

    def begin(self, scope, thread, title, original, snapshot, meta):
        turn = uuid.uuid4().hex
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            chat_mutable(db, scope, thread)
            binding = scope_components(scope)
            db.execute("INSERT OR IGNORE INTO chats(id,scope,title,display,transcript,updated,project,base) "
                       "VALUES (?, ?, ?, '[]', '[]', ?, ?, ?)",
                       (thread, scope, title, time.time_ns(), binding[2] if binding else None, meta.get('base')))
            db.execute("INSERT INTO turns(id,scope,thread,phase,reason,original,snapshot,meta) VALUES (?, ?, ?, 'running', NULL, ?, ?, ?)",
                       (turn, scope, thread, dump(original), dump(snapshot), dump(meta)))
            self._event(db, turn, "status", {"phase": "running"})
        return turn

    def active(self, scope, thread):
        with self.db() as db:
            row = db.execute("SELECT id,phase,reason,original,snapshot,meta FROM turns WHERE scope=? AND thread=? "
                             "AND phase!='done' ORDER BY order_seq DESC LIMIT 1", (scope, thread)).fetchone()
        if row:
            return {**dict(zip(("id", "phase", "reason"), row)), **dict(zip(("original", "snapshot", "meta"), map(json.loads, row[3:])))}

    def turns(self, scope, thread):
        with self.db() as db:
            rows = db.execute("SELECT id,phase,reason,original,meta FROM turns WHERE scope=? AND thread=? ORDER BY order_seq",
                              (scope, thread)).fetchall()
        return [{"id": row[0], "phase": row[1], "reason": row[2], "original": json.loads(row[3]),
                 "meta": json.loads(row[4]), "events": self.events(row[0])} for row in rows]

    def summaries(self, scope, thread):
        with self.db() as db:
            return [{'id': turn, 'phase': phase} for turn, phase in db.execute(
                'SELECT id,phase FROM turns WHERE scope=? AND thread=? ORDER BY order_seq', (scope, thread))]

    def events(self, turn):
        with self.db() as db:
            rows = db.execute("SELECT stamp,kind,data FROM events WHERE turn=? ORDER BY seq", (turn,)).fetchall()
        return [{"time": when, "kind": kind, "data": load_event(data)} for when, kind, data in rows]

    def context_usage(self, scope, thread):
        with self.db() as db:
            rows = db.execute(
                "SELECT e.data FROM events e JOIN turns t ON e.turn=t.id "
                "WHERE t.scope=? AND t.thread=? AND e.kind='context' ORDER BY e.seq DESC",
                (scope, thread),
            )
            row = rows.fetchone()
            if not row:
                return None
            latest = json.loads(row[0])
            for value, in rows if not latest.get("compression") else ():
                earlier = json.loads(value)
                if earlier["profile"] == latest["profile"] and earlier.get("compression"):
                    latest["compression"] = earlier["compression"]
                    break
        return latest

    def result(self, scope, thread, step):
        with self.db() as db:
            row = db.execute(
                "SELECT e.data FROM events e JOIN turns t ON e.turn=t.id WHERE t.scope=? AND t.thread=? "
                "AND e.kind='result' AND e.step=? ORDER BY e.seq DESC LIMIT 1",
                (scope, thread, step),
            ).fetchone()
        if row:
            data = load_event(row[0])
            return {"result": data.get("full_result", data["result"])}
        raise ValueError("Результат инструмента не найден в этом диалоге.")

    def _event(self, db, turn, kind, data):
        value = dump(data)
        if kind in {'mcp_response', 'result'}:
            encoded = value.encode('utf-8')
            if len(encoded) >= 4096:
                compressed = zlib.compress(encoded)
                if len(compressed) * 5 <= len(encoded) * 4:
                    value = compressed
        db.execute("INSERT INTO events(turn,stamp,kind,data,step) VALUES (?, ?, ?, ?, ?)",
                   (turn, stamp(), kind, value, data.get('id') if kind == 'result' else None))

    def record(self, turn, kind, data, snapshot=None):
        with (self.reserve_db() if kind == 'model_request' else self.db()) as db:
            if kind == 'supplement':
                db.executemany("UPDATE chat_supplements SET state='included' WHERE turn=? AND client_id=? AND state='queued'",
                               [(turn, item['id']) for item in data['items']])
            self._event(db, turn, kind, data)
            if snapshot is not None:
                db.execute("UPDATE turns SET snapshot=? WHERE id=?", (dump(snapshot), turn))

    def status(self, turn, phase, reason=None, *, execution=None, owner=None):
        with (self.db() if phase == 'running' else self.reserve_db()) as db:
            if owner:
                db.execute('BEGIN IMMEDIATE')
                chat_mutable(db, *owner)
            db.execute("UPDATE turns SET phase=?, reason=? WHERE id=?", (phase, reason, turn))
            data = {"phase": phase, "reason": reason}
            if execution is not None:
                data["execution"] = execution
            self._event(db, turn, "status", data)

    def supplement(self, scope, thread, client_id, text, *, target=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            chat_mutable(db, scope, thread)
            existing = db.execute('SELECT turn,stamp,state,attempt,target,text FROM chat_supplements WHERE scope=? AND thread=? AND client_id=?',
                                  (scope, thread, client_id)).fetchone()
            if existing:
                if existing[5] != text or target is not None and existing[4] != target:
                    raise ValueError('Этот идентификатор уже использован для другого дополнения.')
                return self.receipt(client_id, existing[:4])
            active = db.execute("SELECT id FROM turns WHERE scope=? AND thread=? AND phase!='done' ORDER BY order_seq DESC LIMIT 1",
                                (scope, thread)).fetchone()
            if not active:
                raise ValueError('Ход завершён. Отправьте текст новым сообщением.')
            if target is not None and active[0] != target:
                raise ValueError('Ход изменился. Дополнение осталось в черновике.')
            accepted = stamp()
            db.execute("INSERT INTO chat_supplements(scope,thread,turn,client_id,stamp,text,state,target) VALUES(?,?,?,?,?,?,'queued',?)",
                       (scope, thread, active[0], client_id, accepted, text, active[0]))
            return self.receipt(client_id, (active[0], accepted, 'queued', None))

    @staticmethod
    def receipt(client_id, row):
        return {'id': client_id, 'turn': row[0], 'time': row[1], 'state': row[2], 'attempt': row[3]}

    def supplements(self, scope, thread):
        with self.db() as db:
            rows = db.execute('SELECT s.client_id,s.turn,s.stamp,s.state,s.attempt,s.text,t.phase,t.reason '
                              'FROM chat_supplements AS s LEFT JOIN turns AS t ON s.turn=t.id '
                              'WHERE s.scope=? AND s.thread=? ORDER BY s.seq DESC LIMIT 50', (scope, thread)).fetchall()
        return [{**self.receipt(row[0], row[1:5]), 'text': row[5],
                 **({'error': row[7]} if row[3] != 'sent' and row[6] == 'interrupted' else {})} for row in reversed(rows)]

    def queued(self, turn):
        with self.db() as db:
            return [{'id': client_id, 'text': text} for client_id, text in db.execute(
                "SELECT client_id,text FROM chat_supplements WHERE turn=? AND state='queued' ORDER BY seq", (turn,))]

    def finish(self, scope, thread, turn, display, transcript, *, follow=True):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            queued = db.execute("SELECT text FROM chat_supplements WHERE turn=? AND state='queued' ORDER BY seq LIMIT 1",
                                (turn,)).fetchone()
            if queued and not follow:
                return False
            db.execute("UPDATE chats SET display=?, transcript=?, updated=? WHERE id=? AND scope=?",
                       (dump(display), dump(transcript), time.time_ns(), thread, scope))
            db.execute("UPDATE turns SET phase='done', reason=NULL, snapshot='{}' WHERE id=?", (turn,))
            self._event(db, turn, "status", {"phase": "done"})
            if queued:
                following = uuid.uuid4().hex
                original = {'question': queued[0], 'files': [], 'display': None}
                snapshot = {'messages': transcript, 'pending': []}
                db.execute('INSERT INTO turns(id,scope,thread,phase,reason,original,snapshot,meta) '
                           "SELECT ?,scope,thread,'running',NULL,?,?,meta FROM turns WHERE id=?",
                           (following, dump(original), dump(snapshot), turn))
                db.execute("UPDATE chat_supplements SET turn=? WHERE turn=? AND state='queued'", (following, turn))
                self._event(db, following, 'status', {'phase': 'running'})
                return {'id': following, 'original': original, 'snapshot': snapshot}
