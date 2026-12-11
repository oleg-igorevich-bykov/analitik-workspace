"""Persist and resolve proposals for a single change in the selected 1C base."""

from hashlib import sha256
import json
import math
import re
import uuid

from .agent import Paused, schema
from .journal import dump


PROPOSE = "propose_1c_change"
WAITING = "Проверьте предложение записи в 1С и выберите «Подтвердить запись» или «Отмена»."
UNKNOWN = "Связь с 1С прервалась до подтверждения результата. Проверьте текущее состояние объекта."
TOOL = schema(PROPOSE, "Подготовить к подтверждению одну правку, создание или проведение объекта в выбранной базе 1С. "
              "Для update и post укажи UUID существующей записи, для create опусти ref. "
              "Передай задаваемые реквизиты в values. Дату передавай в ISO 8601, ссылку с одним допустимым типом — как UUID. "
              "Для проведения оставь values пустым.", {
                  "type": "object", "additionalProperties": False, "required": ["operation", "object"],
                  "properties": {
                      "operation": {"type": "string", "enum": ["update", "create", "post"]},
                      "object": {"type": "string", "description": "Catalogs.Имя или Documents.Имя"},
                      "ref": {"type": "string"},
                      "values": {"type": "object", "additionalProperties": {"type": ["string", "boolean", "integer", "number", "null"]}},
                  },
              })


def arguments(raw):
    operation = raw.get("operation")
    name = raw.get("object")
    if (operation not in ("update", "create", "post") or not isinstance(name, str)
            or not re.fullmatch(r"(?:Catalogs|Documents)\.[^\W\d]\w{0,127}", name)
            or set(raw) - {"operation", "object", "ref", "values"}):
        raise ValueError("Укажите операцию update, create или post и полное имя объекта Catalogs.Имя или Documents.Имя.")
    values = raw.get("values", {})
    if (not isinstance(values, dict) or len(values) > 50
            or any(not key.isidentifier() or len(key) > 128 for key in values)
            or len({key.casefold() for key in values}) != len(values)
            or any(type(value) not in (str, int, float, bool, type(None))
                   or (type(value) is str and (len(value) > 8000 or "\x00" in value))
                   or (type(value) is int and abs(value) > 2**53 - 1)
                   or (type(value) is float and not math.isfinite(value)) for value in values.values())):
        raise ValueError("Передайте до 50 реквизитов с простыми значениями JSON.")
    if operation == "post" and (values or not name.startswith("Documents.")):
        raise ValueError("Для проведения укажите документ и оставьте values пустым.")
    if operation != "post" and not values:
        raise ValueError("Укажите хотя бы один реквизит со значением.")
    result = {"operation": operation, "object": name, "values": values}
    if operation == "create":
        if "ref" in raw:
            raise ValueError("При создании UUID назначает приложение.")
    else:
        try:
            ref = uuid.UUID(raw.get("ref", ""))
            if not ref.int:
                raise ValueError()
        except (TypeError, AttributeError, ValueError):
            raise ValueError("Укажите UUID существующей записи в поле ref.") from None
        result["ref"] = str(ref)
    return result


class Writes:
    def __init__(self, app, recover=False):
        from .history_storage import stable_order

        self.app = app
        self.db = app.db
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS write_proposals (id TEXT PRIMARY KEY, scope TEXT NOT NULL, "
                       "thread TEXT NOT NULL, turn TEXT NOT NULL, step TEXT NOT NULL, binding TEXT NOT NULL, "
                       "status TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS writes_by_thread ON write_proposals(scope, thread, turn, step)")
            stable_order(db, 'write_proposals')
            if recover:
                for record in self._list(db, "status='applying'"):
                    self._result(db, record, "unknown", UNKNOWN)

    def _list(self, db, where, params=()):
        rows = db.execute("SELECT id, scope, turn, step, binding, status, data FROM write_proposals WHERE " + where
                          + " ORDER BY order_seq", params)
        return [{**json.loads(data), "id": key, "scope": scope, "turn": turn, "step": step,
                 "binding": binding, "status": status} for key, scope, turn, step, binding, status, data in rows]

    def _binding(self):
        if not (self.app.login and self.app.context and self.app.base_settings):
            raise ValueError("Войдите и выберите базу 1С.")
        settings = self.app.base_settings
        return dump([self.app.base_key(settings["connection"]), settings["user"]])

    @staticmethod
    def _card(record):
        request = record["request"]
        inspection = record.get("inspection")
        return {"id": record["id"], "base": record["base"], "target": record["target"], "user": record["user"],
                "operation": request["operation"], "object": request["object"], "ref": request["ref"], "count": 1,
                "before": record["before"], "after": record["after"], "status": record["status"],
                **({'message': UNKNOWN} if record['status'] == 'unknown' and 'message' not in record else {}),
                **{key: record[key] for key in ("message", "label", "replacement_id") if key in record},
                **({"inspection": {"exists": inspection["exists"], "current": inspection["current"]},
                    "retry_available": record["status"] == "unknown" and Writes._unchanged(record)} if inspection else {})}

    @staticmethod
    def _unchanged(record):
        inspection = record.get("inspection")
        if not inspection:
            return False
        if record["request"]["operation"] == "create":
            return not inspection["exists"]
        return inspection["exists"] and inspection["version"] == record["version"]

    def cards(self, thread):
        with self.db() as db:
            records = self._list(db, "scope=? AND thread=?", (self.app.scope, thread))
        binding = self._binding() if self.app.login and self.app.base_settings else None
        return [{**self._card(record), **({"cancel_only": True} if record["status"] == "pending"
                                         and record["binding"] != binding else {})} for record in records]

    def waiting(self, turn):
        with self.db() as db:
            return db.execute("SELECT 1 FROM write_proposals WHERE turn=? AND status='pending'", (turn,)).fetchone() is not None

    def available(self):
        return bool(self.app.login and self.app.base_settings and getattr(self.app.kit, "write_supported", False))

    def _command(self, command, params):
        if not self.available():
            raise ValueError("Подключите поставляемую обработку Toolkit с поддержкой записи в выбранной базе 1С.")
        reply = self.app.kit.execute_change(command, params)
        if not isinstance(reply, dict):
            raise ValueError("1С не вернула результат операции.")
        if reply.get("success") is not True:
            raise ValueError(str(reply.get("error") or "1С отклонила запрос.")[:800])
        result = reply.get("data")
        if not isinstance(result, dict):
            raise ValueError("1С вернула неизвестный результат операции.")
        return result

    def _preview(self, scope, thread, turn, step, binding, request, *, replaces=None, replaces_id=None):
        self.app.storage.require_space(65_536)
        preview = self._command("preview_change", request)
        if (not isinstance(preview.get("version"), str) or not preview["version"]
                or not isinstance(preview.get("user"), str)
                or any(not isinstance(preview.get(key), dict) for key in ("before", "after"))):
            raise ValueError("1С не вернула полные данные для предварительного просмотра.")
        info = {"base": self.app.context["base"], "target": self.app.base_settings["connection"]["target"],
                "request": request, **{key: preview[key] for key in ("version", "user", "before", "after")}}
        if isinstance(preview.get("label"), str) and preview["label"]:
            info["label"] = preview["label"]
        if replaces_id or replaces and not replaces.get('retained'):
            info["replaces_id"] = replaces["id"] if replaces else replaces_id
        card = self._card({**info, "id": uuid.uuid4().hex, "status": "pending"})
        with self.db() as db:
            db.execute("INSERT INTO write_proposals(id,scope,thread,turn,step,binding,status,data) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                       (card["id"], scope, thread, turn, step, binding, dump(info)))
            self.app.journal._event(db, turn, "write_proposal", card)
            if replaces and replaces.get('retained'):
                db.execute('DELETE FROM write_retention WHERE id=?', (replaces['id'],))
            elif replaces:
                details = {"replacement_id": card["id"]}
                status = replaces["status"]
                if status == "unknown":
                    status = "superseded"
                    details["message"] = "После проверки создано новое предложение с тем же UUID."
                self._set(db, replaces, status, **details)
                self.app.journal._event(db, replaces["turn"], "write_proposal_replaced", {"id": replaces["id"], **details})

    def propose(self, turn, thread, step, raw):
        with self.app.base_lock:
            return self._propose(turn, thread, step, raw)

    def _propose(self, turn, thread, step, raw):
        request = arguments(raw)
        binding = self._binding()
        scope = self.app.scope
        with self.db() as db:
            records = self._list(db, "scope=? AND thread=? AND turn=? AND step=?", (scope, thread, turn, step))
            if not records:
                ref, replaces = self._reference(db, binding, request)
        if records:
            record = records[-1]
            stored = record["request"]
            if "ref" not in request:
                request["ref"] = stored["ref"]
            allowed_binding = (binding == record["binding"] or (record["status"] == "cancelled"
                               and json.loads(binding)[0] == json.loads(record["binding"])[0]))
            if not allowed_binding or json.dumps(request, sort_keys=True) != json.dumps(stored, sort_keys=True):
                raise ValueError("База, учётная запись 1С или параметры сохранённого предложения изменились.")
            if record["status"] != "pending":
                return self._card(record)
        else:
            request["ref"] = ref or str(uuid.uuid4())
            self._preview(scope, thread, turn, step, binding, request, replaces=replaces)
        raise Paused(WAITING)

    @staticmethod
    def _create_values(request):
        return json.dumps({key.casefold(): int(value) if type(value) is float and value.is_integer() else value
                           for key, value in request["values"].items()}, sort_keys=True)

    def _reference(self, db, binding, request, *, current=None):
        base = json.loads(binding)[0]
        ref = request.get("ref")
        replaces = None
        candidates = self._list(db, "status IN ('applying', 'unknown') "
                                "OR (status='pending' AND json_extract(data, '$.replaces_id') IS NOT NULL) "
                                "OR (status='reviewed' AND json_extract(data, '$.replacement_id') IS NULL)")
        for item in candidates:
            prior = item["request"]
            if item["id"] == current or base != json.loads(item["binding"])[0] or request["object"].casefold() != prior["object"].casefold():
                continue
            same_create = (request["operation"] == prior["operation"] == "create"
                           and self._create_values(request) == self._create_values(prior))
            if ref != prior["ref"] and not same_create:
                continue
            if item["status"] == "pending":
                raise ValueError("Дождитесь решения по замещающему предложению для этого объекта.")
            authorized = item["scope"] == self.app.scope and item["binding"] == binding
            if item["status"] == "reviewed" and not (same_create and authorized and self._unchanged(item)):
                continue
            if not self._unchanged(item):
                raise ValueError("У этого объекта осталась запись с неизвестным исходом. Проверьте её карточку.")
            if ref and ref != prior["ref"]:
                raise ValueError("Отмените это предложение и запросите новое, чтобы сохранить UUID первой операции.")
            if same_create:
                if not authorized:
                    raise ValueError("Завершите проверку исходной записи под учётной записью, начавшей операцию.")
                replaces = item
            ref = prior["ref"]
        if request['operation'] == 'create':
            signature = sha256(self._create_values(request).encode()).hexdigest()
            retained = db.execute('SELECT id,scope,binding,ref FROM write_retention WHERE object=? AND signature=?',
                                  (request['object'].casefold(), signature)).fetchall()
            for key, scope, original_binding, original_ref in retained:
                if json.loads(original_binding)[0] != base:
                    continue
                if original_binding != binding or scope != self.app.scope:
                    raise ValueError('Завершите проверку исходной записи под учётной записью, начавшей операцию.')
                if ref and ref != original_ref:
                    raise ValueError('Сохраните UUID первой операции при повторном предложении.')
                ref, replaces = original_ref, {'id': key, 'retained': True}
        return ref, replaces

    def _set(self, db, record, status, **details):
        info = {key: value for key, value in record.items() if key not in {"id", "scope", "turn", "step", "binding", "status"}}
        info.update(details)
        db.execute("UPDATE write_proposals SET status=?, data=? WHERE id=?", (status, dump(info), record["id"]))
        return self._card({**record, **details, "status": status})

    def _result(self, db, record, status, message):
        card = self._set(db, record, status, message=message)
        self.app.journal._event(db, record["turn"], "write_result", {"id": card["id"], "status": status, "message": message})
        return card

    def decide(self, thread, proposal, decision):
        if decision not in ("confirm", "cancel", "inspect", "close_inspection") or not isinstance(thread, str) or not isinstance(proposal, str):
            raise ValueError("Укажите диалог, предложение и решение.")
        with self.app.base_lock:
            return self._decide(thread, proposal, decision, self._binding())

    def _decide(self, thread, proposal, decision, binding):
        scope = self.app.scope
        if decision in {'confirm', 'inspect'}:
            self.app.storage.require_space(65_536)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self.app.check_thread(thread, mutable=True, db=db)
            records = self._list(db, "scope=? AND thread=? AND id=?", (scope, thread, proposal))
            records = [record for record in records if record["binding"] == binding or (decision == "cancel"
                       and json.loads(record["binding"])[0] == json.loads(binding)[0])]
            if not records:
                raise ValueError("Предложение недоступно в текущем диалоге, базе или учётной записи 1С.")
            record, = records
            payload = {**record["request"], "user": record["user"], "version": record["version"]}
            if decision == "close_inspection":
                if record["status"] == "reviewed":
                    return self._card(record)
                if record["status"] != "unknown" or "inspection" not in record:
                    raise ValueError("Сначала проверьте текущее состояние объекта в 1С, чтобы завершить проверку.")
                self.app.journal._event(db, record["turn"], "write_inspection_closed", {"id": proposal, "status": "reviewed"})
                return self._set(db, record, "reviewed", message="Аналитик завершил проверку. 1С не подтвердила исход записи.")
            if decision != "inspect":
                if record["status"] != "pending":
                    if record["binding"] == binding or record["status"] == "cancelled":
                        return self._card(record)
                    raise ValueError("Войдите в 1С под учётной записью исходного предложения.")
                if decision == "confirm":
                    if not self.available():
                        raise ValueError("Дождитесь подключения совместимой обработки Toolkit к выбранной базе 1С.")
                    self._reference(db, binding, record["request"], current=proposal)
                self.app.journal._event(db, record["turn"], "write_decision", {"id": proposal, "decision": decision})
                if decision == "cancel":
                    return self._result(db, record, "cancelled", "Запись отменена аналитиком.")
                self._set(db, record, "applying")

        if decision == "inspect":
            if record["status"] != "unknown":
                raise ValueError("Проверка доступна для операции с неизвестным результатом.")
            inspection = self._command("inspect_change", payload)
            if (type(inspection.get("exists")) is not bool or not isinstance(inspection.get("current"), dict)
                    or not isinstance(inspection.get("version"), str)):
                raise ValueError("1С не вернула состояние объекта.")
            with self.app.db(reserve=True) as db:
                self.app.journal._event(db, record["turn"], "write_inspection", {"id": proposal, **inspection})
                return self._set(db, record, "unknown", inspection=inspection)

        try:
            answer = self._command("apply_change", {**payload, "expected_before": record["before"],
                                                     "expected_after": record["after"]})
            status = answer.get("status")
            messages = {"applied": "1С подтвердила запись.", "stale": "Данные в 1С изменились после предпросмотра.",
                        "rejected": "1С отклонила запись."}
            if status not in messages:
                raise ValueError("1С вернула неизвестное состояние операции.")
            message = str(answer.get("message") or messages[status])[:800]
        except (OSError, TypeError, ValueError):
            status, message = "unknown", UNKNOWN
        try:
            with self.app.db(reserve=True) as db:
                card = self._result(db, record, status, message)
        except ValueError as error:
            from .history_storage import HistoryFull

            if not isinstance(error, HistoryFull):
                raise
            try:
                with self.app.db(reserve=True) as db:
                    db.execute("UPDATE write_proposals SET status='unknown' WHERE id=? AND status='applying'", (proposal,))
            except HistoryFull:
                pass
            return self._card({**record, 'status': 'unknown', 'message': UNKNOWN})
        if status == "stale":
            try:
                self._preview(scope, thread, record["turn"], record["step"], binding, record["request"],
                              replaces_id=record.get("replaces_id"))
            except (OSError, TypeError, ValueError) as error:
                with self.db() as db:
                    self.app.journal._event(db, record["turn"], "write_preview_error", {"id": proposal, "message": str(error)})
                    card = self._set(db, record, status, message=message + " " + str(error)[:800])
        return card
