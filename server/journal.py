from datetime import datetime, timezone
import json
import time
import uuid


def dump(value):
    return json.dumps(value, ensure_ascii=False)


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
        self.db = workplace.db
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, scope TEXT NOT NULL, thread TEXT NOT NULL,"
                       "phase TEXT NOT NULL, reason TEXT, original TEXT NOT NULL, snapshot TEXT NOT NULL, meta TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS turns_by_thread ON turns(scope, thread)")
            db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, turn TEXT NOT NULL, stamp TEXT NOT NULL,"
                       "kind TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS events_by_turn ON events(turn, seq)")
            if recover:
                for (turn,) in db.execute("SELECT id FROM turns WHERE phase='running'").fetchall():
                    self._event(db, turn, "status", {"phase": "interrupted", "reason": "Сервер чата перезапустился."})
                db.execute("UPDATE turns SET phase='interrupted', reason=? WHERE phase='running'", ("Сервер чата перезапустился.",))

    def begin(self, scope, thread, title, original, snapshot, meta):
        turn = uuid.uuid4().hex
        with self.db() as db:
            owner = db.execute("SELECT scope FROM chats WHERE id=?", (thread,)).fetchone()
            if owner and owner[0] != scope:
                raise ValueError("Диалог недоступен в текущем контексте.")
            db.execute("INSERT OR IGNORE INTO chats VALUES (?, ?, ?, '[]', '[]', ?)",
                       (thread, scope, title, time.time_ns()))
            db.execute("INSERT INTO turns VALUES (?, ?, ?, 'running', NULL, ?, ?, ?)",
                       (turn, scope, thread, dump(original), dump(snapshot), dump(meta)))
            self._event(db, turn, "status", {"phase": "running"})
        return turn

    def active(self, scope, thread):
        with self.db() as db:
            row = db.execute("SELECT id,phase,reason,original,snapshot,meta FROM turns WHERE scope=? AND thread=? "
                             "AND phase!='done' ORDER BY rowid DESC LIMIT 1", (scope, thread)).fetchone()
        if row:
            return {**dict(zip(("id", "phase", "reason"), row)), **dict(zip(("original", "snapshot", "meta"), map(json.loads, row[3:])))}

    def turns(self, scope, thread):
        with self.db() as db:
            rows = db.execute("SELECT id,phase,reason,original,meta FROM turns WHERE scope=? AND thread=? ORDER BY rowid",
                              (scope, thread)).fetchall()
        return [{"id": row[0], "phase": row[1], "reason": row[2], "original": json.loads(row[3]),
                 "meta": json.loads(row[4]), "events": self.events(row[0])} for row in rows]

    def events(self, turn):
        with self.db() as db:
            rows = db.execute("SELECT stamp,kind,data FROM events WHERE turn=? ORDER BY seq", (turn,)).fetchall()
        return [{"time": when, "kind": kind, "data": json.loads(data)} for when, kind, data in rows]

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
                "AND e.kind='result' AND json_extract(e.data, '$.id')=? ORDER BY e.seq DESC LIMIT 1",
                (scope, thread, step),
            ).fetchone()
        if row:
            data = json.loads(row[0])
            return {"result": data.get("full_result", data["result"])}
        raise ValueError("Результат инструмента не найден в этом диалоге.")

    def _event(self, db, turn, kind, data):
        db.execute("INSERT INTO events(turn,stamp,kind,data) VALUES (?, ?, ?, ?)", (turn, stamp(), kind, dump(data)))

    def record(self, turn, kind, data, snapshot=None):
        with self.db() as db:
            self._event(db, turn, kind, data)
            if snapshot is not None:
                db.execute("UPDATE turns SET snapshot=? WHERE id=?", (dump(snapshot), turn))

    def status(self, turn, phase, reason=None, *, execution=None):
        with self.db() as db:
            db.execute("UPDATE turns SET phase=?, reason=? WHERE id=?", (phase, reason, turn))
            data = {"phase": phase, "reason": reason}
            if execution is not None:
                data["execution"] = execution
            self._event(db, turn, "status", data)

    def finish(self, scope, thread, turn, display, transcript):
        with self.db() as db:
            db.execute("UPDATE chats SET display=?, transcript=?, updated=? WHERE id=? AND scope=?",
                       (dump(display), dump(transcript), time.time_ns(), thread, scope))
            db.execute("UPDATE turns SET phase='done', reason=NULL, snapshot='{}' WHERE id=?", (turn,))
            self._event(db, turn, "status", {"phase": "done"})
