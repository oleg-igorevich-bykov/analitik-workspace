import argparse
import json
import mimetypes
import os
from pathlib import Path
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

from .agent import MAX_TOOL_LIMIT, PRESETS, verify_model
from .attachments import MAX_UPLOAD
from .catalog import GIT, GATEWAY, ROOT, databases
from .model_limits import window_mode
from .dialog_export import markdown, pdf, redact
from .exports import filename
from .profiles import Profiles
from .prompts import DEFAULT_PROMPT
from .workplace import MAX_PROMPT_LENGTH, Workplace


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, data, kind="application/json; charset=utf-8", name=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; frame-ancestors 'none'; base-uri 'none'")
        if name:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name, safe='')}")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        return self.headers.get("Host") == urlsplit(self.server.address).netloc

    def authorized(self):
        return self.local() and secrets.compare_digest(self.headers.get("X-Workspace", "").encode(),
                                                       self.server.secret.encode())

    def do_GET(self):
        if not self.local():
            self.send(403, {"error": "Недопустимый адрес окна."})
            return
        path = urlsplit(self.path).path
        asset = (ROOT / "static" / (path.lstrip("/") or "index.html")).resolve()
        if not asset.is_relative_to(ROOT / "static") or not asset.is_file():
            self.send(404, {"error": "Интерфейс не собран. Выполните npm run build в каталоге web."})
            return
        content = asset.read_bytes()
        if asset.name == "index.html":
            tag = f'<meta name="workspace" content="{self.server.secret}">'.encode()
            content = content.replace(b"</head>", tag + b"</head>")
        kind = mimetypes.guess_type(asset)[0] or "application/octet-stream"
        self.send(200, content, kind)

    def do_POST(self):
        if not self.authorized():
            self.send(403, {"error": "Недействительный сеанс окна."})
            return
        path = urlsplit(self.path).path
        app = self.server.app
        try:
            size = int(self.headers.get("Content-Length", "0"))
            maximum = 4 * (MAX_UPLOAD // 3) + 16_384 if path == "/api/attach" else 90_000
            if not 0 < size <= maximum:
                raise ValueError("Размер запроса превышает допустимый.")
            data = json.loads(self.rfile.read(size))
            if path == "/api/session":
                self.send(200, {**app.session_status(), "boot": self.server.boot})
                return
            if path == "/api/session/restore":
                app.begin_saved_sign_in()
                self.send(200, {"ok": True})
                return
            if path == "/api/base/show":
                app.show_base()
                self.send(200, {"ok": True})
                return
            if path == "/api/quit":
                self.send(200, {"ok": True})
                self.server.quit_requested.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if path == "/api/update/restart":
                if app.reserve_restart():
                    self.send(200, {"ok": True})
                else:
                    self.send(409, {"error": "Дождитесь завершения текущей операции и повторите перезапуск."})
                return
            if path == "/api/update/cancel":
                app.cancel_restart()
                self.send(200, {"ok": True})
                return
            if path == "/api/state":
                choices = [{"name": name, "connection": f'File="{db["target"]}";' if db["mode"] == "/F"
                            else f'Srvr="{db["target"].rsplit(chr(92), 1)[0]}";Ref="{db["target"].rsplit(chr(92), 1)[1]}";'}
                           for name, db in databases().items() if db["mode"] == "/F" or chr(92) in db["target"]]
                self.send(200, {"git": GIT, "gateway": GATEWAY, "presets": PRESETS,
                                "app_version": app.app_version,
                                "bases": choices, "profile": self.server.profiles.public(),
                                "model_profiles": self.server.profiles.public_profiles(),
                                "tool_limit": app.tool_limit, "max_tool_limit": MAX_TOOL_LIMIT,
                                "agent_prompt": app.agent_prompt, "max_prompt_length": MAX_PROMPT_LENGTH,
                                "default_agent_prompt": DEFAULT_PROMPT,
                                **app.session_status(), "boot": self.server.boot})
                return
            if path == "/api/stop":
                self.server.cancel.set()
                self.send(200, {"ok": True})
                return
            if path in {"/api/artifact", "/api/artifact/open"}:
                if path.endswith("/open"):
                    app.open_artifact(data["thread"], data["id"])
                    self.send(200, {"ok": True})
                else:
                    item = app.artifact(data["thread"], data["id"])
                    types = {"png": "image/png",
                             "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                             "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
                    self.send(200, item["data"], types[item["format"]], item["name"])
                return
            if path == "/api/attach":
                self.send(200, app.attach(data["thread"], data["name"], data["content"]))
                return
            if path == '/api/chat/supplement':
                target = data.get('turn')
                if not target:
                    raise ValueError('Не указан целевой ход дополнения.')
                self.send(200, app.supplement(data['thread'], data['id'], data['text'], target=target))
                return
            if path == '/api/history/storage':
                self.send(200, app.storage.stats(app.scope if app.context else None))
                return
            if path in {"/api/threads", "/api/thread", "/api/thread/export", "/api/thread/result", '/api/thread/supplements',
                        "/api/thread/exchange", "/api/thread/exchange/detail", "/api/thread/exchange/export",
                        "/api/thread/exchange/image"}:
                if not app.context:
                    raise ValueError("Выберите проект и базу.")
                if path == "/api/threads":
                    self.send(200, app.threads(grouped=bool(data.get('grouped'))))
                    return
                thread_id = data["thread"]
                if path == '/api/thread/supplements':
                    app.check_thread(thread_id, required=True)
                    self.send(200, app.journal.supplements(app.scope, thread_id))
                    return
                if path.startswith('/api/thread/exchange'):
                    app.check_thread(thread_id, required=True)
                    exchange = app.llm_exchange
                    if path.endswith('/detail'):
                        self.send(200, exchange.detail(app.scope, thread_id, data['id']))
                    elif path.endswith('/image'):
                        import base64
                        detail = exchange.detail(app.scope, thread_id, data['id'])
                        images = [part['image_url']['url'] for message in json.loads(detail['request_body']).get('messages', ())
                                  if isinstance(message.get('content'), list) for part in message['content']
                                  if part.get('type') == 'image_url']
                        index = int(data['index'])
                        if not 0 <= index < len(images):
                            raise ValueError('Изображение не найдено в этой попытке.')
                        prefix, _, image = images[index].partition(',')
                        self.send(200, base64.b64decode(image, validate=True), prefix.removeprefix('data:').partition(';')[0])
                    elif path.endswith('/export'):
                        self.send(200, exchange.export(app.scope, thread_id), 'application/x-ndjson; charset=utf-8', 'Обмен с LLM.jsonl')
                    else:
                        self.send(200, {'attempts': exchange.list(app.scope, thread_id, data.get('after', 0)),
                                        'turns': app.journal.summaries(app.scope, thread_id)})
                    return
                if path == "/api/thread/result":
                    app.check_thread(thread_id, required=True)
                    self.send(200, redact(app.journal.result(app.scope, thread_id, data["id"])))
                    return
                if path == "/api/thread":
                    self.send(200, app.thread(thread_id, self.server.profiles.current()))
                    return
                thread = app.thread(thread_id)
                if not thread["title"]:
                    raise ValueError("В этом диалоге пока нет сообщений.")
                turns = app.journal.turns(app.scope, thread_id)
                if data.get("format") == "md":
                    self.send(200, markdown(thread, app.context, turns), "text/markdown; charset=utf-8",
                              filename(thread["title"], "md"))
                elif data.get("format") == "pdf":
                    self.send(200, pdf(thread, app.context, turns, lambda item: app.artifact(thread_id, item)),
                              "application/pdf", filename(thread["title"], "pdf"))
                else:
                    raise ValueError("Укажите Markdown или PDF.")
                return
            if path in {"/api/model/test", "/api/model/apply"}:
                profile = {k: str(data.get(k, "")).strip() for k in ("preset", "url", "model", "key")}
                profile.update({k: data[k] for k in ("context_window", "response_reserve", "tokenizer") if k in data})
                profile["context_mode"] = window_mode(data)
                if profile["preset"] not in PRESETS:
                    raise ValueError("Выберите известный профиль модели.")
                saved = self.server.profiles.get(profile["preset"])
                if not profile["key"] and saved and profile["url"].rstrip("/") == saved["url"].rstrip("/"):
                    profile["key"] = saved.get("key", "")
                profile = self.server.profiles.resolve(profile, refresh=path.endswith("/test"))
                if path.endswith("/test") or profile != self.server.checked_profile:
                    verify_model(profile, threading.Event())
                    self.server.checked_profile = profile
                if path.endswith("/apply"):
                    self.server.profiles.apply(profile)
                self.send(200, {"ok": True, "profile": {k: v for k, v in profile.items() if k != "key"},
                                "model_profiles": self.server.profiles.public_profiles()})
                return
            if not app.run_lock.acquire(blocking=False):
                self.send(409, {"error": "Дождитесь завершения текущего запроса."})
                return
            try:
                if path == "/api/login":
                    result = app.sign_in(data)
                elif path == "/api/connect":
                    result = app.connect(data)
                elif path == "/api/disconnect":
                    app.release()
                    result = {"ok": True}
                elif path == "/api/logout":
                    app.logout()
                    result = {"ok": True}
                elif path == "/api/credentials/forget":
                    app.logout()
                    self.server.profiles.clear()
                    self.server.checked_profile = None
                    result = {"ok": True}
                elif path == "/api/chat/settings":
                    result = app.set_chat_settings(data.get("tool_limit"), data.get("agent_prompt"))
                elif path == '/api/history/limit':
                    app.storage.limit(data['limit_mib'])
                    result = app.storage.stats(app.scope if app.context else None)
                elif path == '/api/history/cleanup':
                    removed = 0
                    while count := app.storage.clean():
                        removed += count
                    result = {'removed': removed, 'storage': app.storage.stats(app.scope if app.context else None)}
                elif path == '/api/history/compact':
                    result = {**app.storage.compact(), 'storage': app.storage.stats(app.scope if app.context else None)}
                elif not app.context:
                    raise ValueError("Выберите проект и базу.")
                elif path == '/api/thread/archive':
                    if type(data.get('archived')) is not bool:
                        raise ValueError('Укажите состояние архива.')
                    result = app.archive(data['thread'], data['archived'])
                elif path == "/api/write/decision":
                    if self.headers.get("Origin") != self.server.address:
                        self.send(403, {"error": "Примите решение о записи в окне приложения."})
                        return
                    if not isinstance(data, dict) or set(data) != {"thread", "id", "decision"}:
                        raise ValueError("Передайте только диалог, предложение и решение.")
                    app.check_thread(data['thread'], mutable=True, required=True)
                    result = app.writes.decide(data["thread"], data["id"], data["decision"])
                elif path == "/api/chat":
                    self.chat(app, data)
                    return
                else:
                    self.send(404, {"error": "Маршрут отсутствует."})
                    return
                self.send(200, result)
            finally:
                app.run_lock.release()
        except HTTPError as error:
            reason = {401: "Проверьте учётные данные или ключ и попробуйте снова.",
                      403: "Сервер отклонил запрос доступа.",
                      404: "Проверьте адрес. Индекс main может быть ещё не опубликован."}
            self.send(400, {"error": f"HTTP {error.code}. {reason.get(error.code, error.reason)}"})
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.send(400, {"error": str(error)[:850]})

    def chat(self, app, data):
        if not isinstance(data.get("thread"), str) or (not data.get("resume") and
                (not isinstance(data.get("question"), str) or not data["question"].strip())):
            raise ValueError("Введите вопрос.")
        profile = self.server.profiles.current()
        if not profile:
            raise ValueError("Сначала настройте модель.")
        data["profile"] = profile
        cancel = self.server.cancel = threading.Event()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        connected = True
        def emit(kind, payload):
            nonlocal connected
            if connected:
                body = json.dumps({"kind": kind, **payload}, ensure_ascii=False)
                try:
                    self.wfile.write(f"data: {body}\n\n".encode())
                    self.wfile.flush()
                except OSError:
                    connected = False
        try:
            if app.answer(data, emit, cancel) == "done":
                emit("done", {})
        except InterruptedError:
            emit("stopped", {})
        except (BrokenPipeError, ConnectionResetError):
            cancel.set()
        except (OSError, ValueError, KeyError, TypeError) as error:
            emit("error", {"message": str(error)[:850]})


def worker(args):
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.address = f"http://127.0.0.1:{server.server_port}"
        session_file = args.run_dir / "session.dpapi" if args.run_dir else None
        credentials_file = args.data_dir / "credentials.dpapi" if os.name == "nt" else None
        server.app = Workplace(args.data_dir / "history.sqlite", recover=True, session_file=session_file,
                               credentials_file=credentials_file)
        server.profiles = Profiles(args.data_dir)
        server.checked_profile = None
        server.secret = os.environ.pop("ANALYTIK_WORKSPACE_SECRET", None) or secrets.token_urlsafe(32)
        server.boot = secrets.token_hex(12)
        server.cancel = threading.Event()
        server.quit_requested = threading.Event()
        try:
            server.app.restore_session()
        except (OSError, ValueError, KeyError):
            server.app.sessions.clear()
            server.app.begin_saved_sign_in()
        threading.Thread(target=server.app.watch_base, daemon=True).start()
        if args.run_dir:
            (args.run_dir / "ready").write_text(server.boot, encoding="ascii")
        if args.ready_file:
            args.ready_file.write_text(server.address, encoding="ascii")
        if sys.stdout:
            print(server.address, flush=True)
        if not args.no_browser:
            webbrowser.open(server.address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.quit_requested.set()
        finally:
            server.cancel.set()
            server.app.stopping.set()
            if server.quit_requested.is_set():
                if args.run_dir:
                    (args.run_dir / "quit").touch()
                with server.app.base_lock:
                    if credentials_file:
                        server.app.stop_base()
                        server.app.sessions.clear()
                    else:
                        server.app.logout()
            else:
                server.app.stop_base()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", default=0, type=int, help=argparse.SUPPRESS)
    parser.add_argument("--run-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ready-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AnalitikWorkspace")
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    if args.worker:
        worker(args)
    else:
        from .launcher import supervise
        supervise(args)


if __name__ == "__main__":
    main()
