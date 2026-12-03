from contextlib import ExitStack, contextmanager, suppress
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlsplit

from .agent import run, schema
from .catalog import (GIT, GATEWAY, ROOT, PasswordLogin, client_command, databases, gitea_login,
                      index_for, parse_connection, repositories)
from .http import json_http
from .mcp import MCP
from .toolkit import Toolkit

INDEX = {"rlm_projects", "rlm_start", "rlm_help", "rlm_execute", "rlm_end"}
DATA = {"get_metadata", "execute_query"}


def https_address(text):
    address = urlsplit(text.strip() if "://" in text else "https://" + text.strip())
    if address.scheme != "https" or not address.hostname or address.username or address.password or address.query or address.fragment:
        raise ValueError("Укажите HTTPS-адрес сервера.")
    return address.geturl().rstrip("/")


def close_client(process):
    if process is None or process.poll() is not None:
        return
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    windows = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    @callback
    def visit(hwnd, unused):
        pid = wintypes.DWORD()
        windows.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == process.pid and windows.IsWindowVisible(hwnd):
            windows.PostMessageW(hwnd, 0x0010, 0, 0)
        return True
    windows.EnumWindows(visit, 0)


class Workplace:
    def __init__(self, state_file):
        self.state_file = state_file
        self.login = self.context = self.kit = self.process = None
        self.git = GIT
        self.gateway = GATEWAY
        self.repos = []
        self.run_lock = threading.Lock()
        self.stopping = threading.Event()
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL, "
                       "display TEXT NOT NULL, transcript TEXT NOT NULL, updated INTEGER NOT NULL)")

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.state_file, timeout=5)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def sign_in(self, data):
        git = https_address(data.get("git", GIT))
        gateway = https_address(data.get("gateway") or GATEWAY) if data.get("gateway") or git == GIT else None
        if not gateway:
            raise ValueError("Для этого сервера Gitea укажите адрес его MCP-шлюза.")
        if data.get("method") == "oauth":
            login = gitea_login(gateway)
        else:
            username, password = data.get("username", "").strip(), data.get("password", "")
            if not username or not password:
                raise ValueError("Введите логин и пароль Gitea.")
            login = PasswordLogin(git, username, password, data.get("otp", "").strip())
        try:
            token = login.token()
            scheme = "token" if isinstance(login, PasswordLogin) else "Bearer"
            user = json_http(git + "/api/v1/user", headers={"Authorization": f"{scheme} {token}"})["login"]
            repos = repositories(git, token, scheme)
        except Exception:
            with suppress(OSError, AttributeError):
                login.close()
            raise
        self.logout()
        self.login, self.repos, self.user, self.git, self.gateway = login, repos, user, git, gateway
        return {"user": user, "projects": repos}

    def logout(self):
        self.release()
        if self.login and hasattr(self.login, "close"):
            with suppress(OSError):
                self.login.close()
        self.login = None
        self.repos = []

    def release(self):
        self.context = None
        if self.kit:
            self.kit.close()
            self.kit = None
        close_client(self.process)
        self.process = None

    def connect(self, data):
        repo = data["repo"]
        if not self.login or repo not in self.repos:
            raise ValueError("Выберите проект из Gitea под текущей учётной записью.")
        connection = parse_connection(data["connection"])
        named = databases()
        version = next((entry["version"] for entry in named.values()
                        if all(entry[k].casefold() == v.casefold() for k, v in connection.items())), "8.3")
        idx = index_for(self.gateway, repo)
        with MCP(idx, self.login.token()) as index:
            listing = index.call("rlm_projects", {"action": "list"})
            entries = listing.get("projects", []) if isinstance(listing, dict) else []
            names = [item["name"] if isinstance(item, dict) else item for item in entries]
            slug = (repo.replace("/", "-") + "-main").lower().replace("_", "-")
            project = next((n for n in names if n in {slug, repo, repo.split("/")[-1]}), None)
            if project is None:
                if len(names) != 1:
                    raise ValueError("Шлюз не вернул однозначный индекс ветки main.")
                project = names[0]
        self.release()
        self.kit = Toolkit()
        try:
            self.process = subprocess.Popen(client_command({**connection, "version": version}, self.kit.url, self.kit.channel))
            until = time.monotonic() + 125
            while not self.kit.connected.wait(0.5):
                if self.stopping.is_set() or self.process.poll() is not None or time.monotonic() > until:
                    raise ValueError("Toolkit не подключился. Проверьте вход в 1С и открытие внешней обработки.")
            with MCP(self.kit.url + "/mcp", self.kit.bearer) as toolkit:
                toolkit.call("get_metadata", {"meta_type": "Документ", "limit": 1})
        except Exception:
            self.release()
            raise
        name = data.get("base_name") or connection["target"]
        self.context = {"repo": repo, "base": name, "index": idx, "project": project}
        self.scope = json.dumps([self.git, self.user, repo, connection["mode"], connection["target"].casefold()])
        return {"repo": repo, "base": name, "branch": "main"}

    def threads(self):
        with self.db() as db:
            return [{"id": row[0], "title": row[1]} for row in db.execute(
                "SELECT id, title FROM chats WHERE scope=? ORDER BY updated DESC", (self.scope,))]

    def load(self, thread):
        with self.db() as db:
            row = db.execute("SELECT title, display, transcript FROM chats WHERE id=? AND scope=?", (thread, self.scope)).fetchone()
        if row:
            return row[0], json.loads(row[1]), json.loads(row[2])
        return "", [], []

    def answer(self, data, emit, cancelled):
        thread = data["thread"]
        question = data["question"].strip()
        profile = data["profile"]
        title, display, history = self.load(thread)
        display.append({"role": "user", "content": [{"type": "text", "text": question}]})
        visible = []
        def track(kind, payload):
            if kind == "text":
                if visible and visible[-1]["type"] == "text":
                    visible[-1]["text"] += payload["text"]
                else:
                    visible.append({"type": "text", "text": payload["text"]})
            if kind == "tool":
                visible.append({"type": "tool-call", "toolCallId": payload["id"], "toolName": payload["name"],
                                "args": payload["args"], "argsText": json.dumps(payload["args"], ensure_ascii=False)})
            if kind == "result":
                for part in reversed(visible):
                    if part.get("toolCallId") == payload["id"]:
                        part.update(result=payload["result"], isError=payload["error"])
                        break
            emit(kind, payload)
        rules = (ROOT / "server" / "research.md").read_text(encoding="utf-8")
        context = self.context
        directive = f"Репозиторий {context['repo']}, ветка main, выбранная база {context['base']}."
        messages = [{"role": "system", "content": rules + "\n" + directive},
                    *history, {"role": "user", "content": question}]
        with ExitStack() as stack:
            index = stack.enter_context(MCP(context["index"], self.login.token()))
            toolkit = stack.enter_context(MCP(self.kit.url + "/mcp", self.kit.bearer))
            dispatch = {}
            tools = []
            for client, allowed in ((index, INDEX), (toolkit, DATA)):
                for tool in client.tools():
                    name = tool["name"]
                    if name in allowed:
                        spec = tool["inputSchema"]
                        if name == "rlm_projects":
                            spec = {"type": "object", "properties": {}, "additionalProperties": False}
                        tools.append(schema(name, tool.get("description") or name, spec))
                        dispatch[name] = client

            session_id = None
            def execute(name, args):
                nonlocal session_id
                if name not in dispatch:
                    raise ValueError("Инструмент недоступен в этом рабочем месте.")
                client = dispatch[name]
                if name == "rlm_projects":
                    args = {"action": "list"}
                elif name == "rlm_start":
                    if session_id:
                        raise ValueError("Сессия индекса уже открыта.")
                    args = {"project": context["project"], "query": str(args.get("query") or question)[:2000]}
                elif name in {"rlm_execute", "rlm_end"}:
                    if not session_id:
                        raise ValueError("Откройте сессию выбранного индекса через rlm_start.")
                    args.pop("sid", None)
                    args["session_id"] = session_id
                result = client.call(name, args)
                if name == "rlm_start":
                    session_id = result.get("session_id") if isinstance(result, dict) else None
                    if not session_id:
                        raise ValueError("Индекс не вернул идентификатор сессии.")
                elif name == "rlm_end":
                    session_id = None
                return result
            try:
                output = run(profile, messages, tools, execute, track, cancelled)
            finally:
                if session_id:
                    with suppress(OSError, ValueError):
                        index.call("rlm_end", {"session_id": session_id})
        display.append({"role": "assistant", "content": visible})
        with self.db() as db:
            db.execute("INSERT INTO chats VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                       "display=excluded.display, transcript=excluded.transcript, updated=excluded.updated WHERE scope=excluded.scope",
                       (thread, self.scope, title or " ".join(question.split())[:74], json.dumps(display, ensure_ascii=False),
                        json.dumps(output[1:], ensure_ascii=False), time.time_ns()))
