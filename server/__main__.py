import argparse
import json
import mimetypes
import os
from pathlib import Path
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

from .agent import PRESETS, verify_model
from .attachments import MAX_UPLOAD
from .catalog import GIT, GATEWAY, ROOT, databases
from .profiles import Profiles
from .workplace import Workplace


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
            if path == "/api/state":
                choices = [{"name": name, "connection": f'File="{db["target"]}";' if db["mode"] == "/F"
                            else f'Srvr="{db["target"].rsplit(chr(92), 1)[0]}";Ref="{db["target"].rsplit(chr(92), 1)[1]}";'}
                           for name, db in databases().items() if db["mode"] == "/F" or chr(92) in db["target"]]
                self.send(200, {"git": GIT, "gateway": GATEWAY, "presets": PRESETS,
                                "bases": choices, "profile": self.server.profiles.public()})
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
            if path in {"/api/model/test", "/api/model/apply"}:
                profile = {k: str(data.get(k, "")).strip() for k in ("preset", "url", "model", "key")}
                if not profile["key"] and self.server.profiles.profile:
                    saved = self.server.profiles.profile
                    if all(profile[k] == saved[k] for k in ("preset", "url", "model")):
                        profile["key"] = saved["key"]
                if path.endswith("/test") or profile != self.server.checked_profile:
                    verify_model(profile, threading.Event())
                    self.server.checked_profile = profile
                if path.endswith("/apply"):
                    self.server.profiles.apply(profile)
                self.send(200, {"ok": True})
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
                elif not app.context:
                    raise ValueError("Выберите проект и базу.")
                elif path == "/api/threads":
                    result = app.threads()
                elif path == "/api/thread":
                    result = app.load(data["thread"])[1]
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
        if not isinstance(data.get("thread"), str) or not isinstance(data.get("question"), str) or not data["question"].strip():
            raise ValueError("Введите вопрос.")
        if not self.server.profiles.profile:
            raise ValueError("Сначала настройте модель.")
        data["profile"] = self.server.profiles.profile
        cancel = self.server.cancel = threading.Event()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        def emit(kind, payload):
            body = json.dumps({"kind": kind, **payload}, ensure_ascii=False)
            self.wfile.write(f"data: {body}\n\n".encode())
            self.wfile.flush()
        try:
            app.answer(data, emit, cancel)
            emit("done", {})
        except InterruptedError:
            emit("stopped", {})
        except (BrokenPipeError, ConnectionResetError):
            cancel.set()
        except (OSError, ValueError, KeyError, TypeError) as error:
            emit("error", {"message": str(error)[:850]})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AnalitikWorkspace")
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.address = f"http://127.0.0.1:{server.server_port}"
        server.app = Workplace(args.data_dir / "history.sqlite")
        server.profiles = Profiles(args.data_dir)
        server.checked_profile = None
        server.secret = secrets.token_urlsafe(32)
        server.cancel = threading.Event()
        print(server.address, flush=True)
        if not args.no_browser:
            webbrowser.open(server.address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.cancel.set()
            server.app.stopping.set()
            server.app.logout()


if __name__ == "__main__":
    main()
