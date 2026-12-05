"""Локальный транспорт между одним сеансом штатной EPF и агентом."""

import hmac
import json
import queue
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def schema(kind, **kwargs):
    return dict(type=kind, **kwargs)


TOOL_FIELDS = {
    "get_metadata": {
        "filter": schema("string", description="Полное имя объекта Тип.Имя из поля ПолноеИмя для чтения его деталей."),
        "name_mask": schema("string", description="Поиск по фрагменту имени или синонима без учёта регистра."),
        "meta_type": schema("string", description=(
            "Корневой тип Toolkit в единственном числе, например Документ, РегистрСведений, "
            "ОбщийМодуль, ПодпискаНаСобытие, РегламентноеЗадание. "
            "Для поиска по всем типам опусти параметр или передай '*'. "
            "Имена категорий RLM и каталогов исходников относятся к другому пространству имён."
        )),
        "extension_name": schema("string"),
        "attribute_mask": schema("string", description="Фрагмент имени или синонима реквизита."),
        "sections": schema("array", items=schema("string")),
        **{k: schema("integer", minimum=0) for k in ("offset", "types_offset", "types_limit")},
        "limit": schema("integer", minimum=1, maximum=200),
    },
    "execute_query": {"query": schema("string"), "params": schema("object"),
                      "limit": schema("integer", minimum=1, maximum=200), "include_schema": schema("boolean")},
}
TOOLS = [{"name": name, "description": desc,
          "inputSchema": dict(type="object", properties=TOOL_FIELDS[name], additionalProperties=False,
                              required=["query"] if name == "execute_query" else [])}
         for name, desc in (("get_metadata", "Метаданные выбранной базы 1С. Поиск через name_mask, детали через filter."),
                            ("execute_query", "Чтение данных запросом 1С. Передавай значения условий в params."))]

CHANGE_COMMANDS = {"preview_change", "apply_change", "inspect_change"}


class Toolkit:
    def __init__(self):
        self.channel = secrets.token_hex(16)
        self.bearer = secrets.token_urlsafe(36)
        self.commands = queue.Queue(maxsize=16)
        self.pending = {}
        self.lock = threading.Lock()
        self.connected = threading.Event()
        self.last_poll = 0
        self.write_supported = False
        self.closed = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.workplace = self
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.closed.set()
        with self.lock:
            for entry in self.pending.values():
                if not entry["done"].is_set():
                    entry["reply"] = {"success": False, "error": "Подключение к базе закрыто."}
                    entry["done"].set()
        self.server.shutdown()
        self.server.server_close()

    def execute(self, tool, args, *, wait_for_reply=None):
        if tool not in TOOL_FIELDS or not isinstance(args, dict) or set(args) - TOOL_FIELDS[tool].keys():
            raise ValueError("Неизвестный инструмент или параметр.")
        args = dict(args)
        if tool == "execute_query" and not (isinstance(args.get("query"), str) and args["query"].strip()):
            raise ValueError("Пустой текст запроса.")
        args["limit"] = max(1, min(int(args.get("limit", 50)), 200))
        return self._request(tool, args, wait_for_reply)

    def execute_change(self, tool, params):
        if tool not in CHANGE_COMMANDS or not self.write_supported:
            raise ValueError("Подключённая обработка не поддерживает эту операцию записи.")
        return self._request(tool, params, None)

    def _request(self, tool, args, wait_for_reply):
        cid = str(uuid.uuid4())
        entry = {"command": {"id": cid, "tool": tool, "params": args},
                 "done": threading.Event(), "reply": None}
        with self.lock:
            if self.closed.is_set() or not self.connected.is_set():
                raise ValueError("Обработка Toolkit ещё не подключилась к выбранной базе.")
            self.pending[cid] = entry
        try:
            self.commands.put_nowait(cid)
            if wait_for_reply is not None:
                wait_for_reply(entry["done"])
            elif not entry["done"].wait(45):
                raise ValueError("База не ответила за 45 секунд. Проверьте открытый сеанс 1С.")
            return entry["reply"]
        except queue.Full:
            raise ValueError("Очередь запросов к базе заполнена.")
        finally:
            with self.lock:
                self.pending.pop(cid, None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def authorized_channel(self, query):
        actual = query.get("channel", [""])[0]
        return hmac.compare_digest(actual.encode(), self.server.workplace.channel.encode())

    def do_GET(self):
        app = self.server.workplace
        parts = urlsplit(self.path)
        q = parse_qs(parts.query)
        if parts.path != "/1c/poll" or not self.authorized_channel(q):
            self.reply(404)
            return
        app.last_poll = time.monotonic()
        write_capable = q.get("write_v1") == ["1"]
        app.write_supported = write_capable
        app.connected.set()
        try:
            wait = max(0, min(float(q.get("timeout", ["1"])[0]), 2))
        except ValueError:
            self.reply(400)
            return
        while not app.closed.is_set():
            try:
                cid = app.commands.get(timeout=wait)
            except queue.Empty:
                break
            with app.lock:
                entry = app.pending.get(cid)
                if entry and entry["command"]["tool"] in CHANGE_COMMANDS and not write_capable:
                    entry["reply"] = {"success": False, "error": "Обработка не поддерживает операции записи."}
                    entry["done"].set()
                    entry = None
                if entry:
                    entry["delivered"] = True
            if entry:
                self.reply(200, entry["command"])
                return
        self.reply(204)

    def do_POST(self):
        parts = urlsplit(self.path)
        app = self.server.workplace
        if parts.path == "/mcp":
            expected = "Bearer " + app.bearer
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode()):
                self.reply(401)
                return
        elif parts.path != "/1c/result" or not self.authorized_channel(parse_qs(parts.query)):
            self.reply(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16_000_000:
                self.reply(413)
                return
            data = json.loads(self.rfile.read(size).decode("utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            self.reply(400)
            return
        if parts.path == "/1c/result":
            if not isinstance(data.get("id"), str) or not isinstance(data.get("success"), bool):
                self.reply(400)
                return
            with app.lock:
                entry = app.pending.get(data.get("id"))
                if entry and entry.get("delivered") and not entry["done"].is_set():
                    entry["reply"] = data
                    entry["done"].set()
            self.reply(200 if entry else 409, {"success": bool(entry)})
            return
        method = data.get("method", "")
        if "id" not in data:
            self.reply(202)
            return
        packet = {"jsonrpc": "2.0", "id": data["id"]}
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "analyst-1c-toolkit", "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                params = data["params"]
                answer = app.execute(params["name"], params.get("arguments", {}))
            except (KeyError, ValueError, TypeError) as exc:
                answer = {"success": False, "error": str(exc)}
            result = {"isError": not answer.get("success", False),
                      "content": [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}]}
        elif method == "ping":
            result = {}
        else:
            self.reply(200, dict(packet, error={"code": -32601, "message": "Unknown method"}))
            return
        self.reply(200, dict(packet, result=result))
