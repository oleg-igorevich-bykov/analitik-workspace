from contextlib import ExitStack, contextmanager, nullcontext, suppress
from http.client import HTTPException
import json
import ntpath
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .agent import MAX_TOOL_LIMIT, Paused, TOOL_LIMIT, ToolPresentation, restore_failed_calls, run, schema
from .attachments import IMAGE_TYPES, extract
from .catalog import (GIT, GATEWAY, PasswordLogin, authenticated_command, client_command, databases, gitea_login,
                      index_for, parse_connection, repositories)
from .context_window import retarget_usage
from .http import json_http
from .history_storage import HistoryStorage
from .journal import ARCHIVE_SECONDS, Journal, chat_mutable, previous_rlm_session, project_messages, scope_components
from .exports import NAMES as EXPORT_NAMES, TOOLS as EXPORT_TOOLS, make
from .launcher import launch_client
from .llm_exchange import LlmExchange
from .mcp import MCP, MCPToolError, execution_limit_exceeded, transport_error_kind
from .model_limits import profile_diagnostics
from .pii_payload import PiiPayload, SafeImage, VERSION as PII_VERSION, safe_slice
from .pii_text import TAGS, TextDetector
from .pii_vault import VaultStore
from .prompts import DEFAULT_PROMPT, REQUIRED_PROMPT, task_hints
from .session import ActiveSession, restore_login, save_login
from .toolkit import Toolkit
from .tool_reports import TurnToolResults
from .writes import PROPOSE, TOOL as WRITE_TOOL, WAITING as WRITE_WAITING, Writes

INDEX = {"rlm_projects", "rlm_start", "rlm_help", "rlm_execute", "rlm_end"}
DATA = {"get_metadata", "execute_query"}
RLM_DOMAINS = {"документ", "структура", "код", "связи", "расширения", "поиск", "весь каталог"}
QUERY_TOKENS = re.compile(r'"(?:[^"]|"")*"|//[^\r\n]*|&([A-Za-zА-ЯЁа-яё_]\w*)')
MAX_PROMPT_LENGTH = 12000
BASE_START_SLOW_AFTER = 300
BASE_HANDOFF_GRACE = 30
TOOLKIT_POLL_MAX_AGE = 30


def rlm_start_args(args, project, question, properties, tool_limit=TOOL_LIMIT):
    payload = {"project": project, "query": safe_slice(str(args.get("query") or question), 0, 2000)}
    if "domains" in properties:
        domains = args.get("domains")
        if isinstance(domains, str):
            try:
                domains = json.loads(domains)
            except ValueError:
                domains = [part.strip() for part in re.split(r"[|,]", domains) if part.strip()]
            if isinstance(domains, str):
                domains = [domains]
        if domains is None:
            domains = ["код", "структура", "поиск"]
        if not isinstance(domains, list) or any(not isinstance(i, str) or i not in RLM_DOMAINS for i in domains):
            raise ValueError("domains должен содержать домены RLM: " + ", ".join(sorted(RLM_DOMAINS)))
        payload["domains"] = domains
    if "effort" in properties and args.get("effort") in {"auto", "low", "medium", "high", "max"}:
        payload["effort"] = args["effort"]
    if "max_execute_calls" in properties:
        payload["max_execute_calls"] = tool_limit
    return payload


def rlm_execution_rejected(error, session_id):
    if isinstance(error, MCPToolError) and error.result.get("execution_unknown") is True:
        return False
    reason = str(error)
    if execution_limit_exceeded(reason):
        return True
    return reason in {
        f"Session '{session_id}' not found or expired",
        f"Sandbox not found for session '{session_id}'",
        f"Session '{session_id}' was closed before execution (rlm_end/eviction/shutdown)",
    }


def checked_query(args):
    query = args.get("query")
    params = args.get("params", {})
    if not isinstance(query, str) or not isinstance(params, dict):
        raise ValueError("Передайте строку query и объект params.")
    names = {name.casefold() for name in params}
    missing = sorted({m[1] for m in QUERY_TOKENS.finditer(query) if m[1] and m[1].casefold() not in names})
    if missing:
        raise ValueError("Запрос к 1С не отправлен. Передайте в params значения параметров: " + ", ".join(missing) + ".")
    return args


def https_address(text):
    address = urlsplit(text.strip() if "://" in text else "https://" + text.strip())
    if address.scheme != "https" or not address.hostname or address.username or address.password or address.query or address.fragment:
        raise ValueError("Укажите HTTPS-адрес сервера.")
    return address.geturl().rstrip("/")


def client_windows(process, action):
    if process is None or os.name != "nt":
        return
    pids = set(process.pids())
    if not pids:
        return
    import ctypes
    from ctypes import wintypes
    windows = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    @callback
    def visit(hwnd, unused):
        pid = wintypes.DWORD()
        windows.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            if action == "close":
                windows.PostMessageW(hwnd, 0x0010, 0, 0)
            elif action == "hide" and windows.IsWindowVisible(hwnd):
                windows.ShowWindowAsync(hwnd, 0)
            elif action == "show":
                windows.ShowWindowAsync(hwnd, 9)
        return True
    windows.EnumWindows(visit, 0)


def close_client(process):
    if process is None:
        return
    if os.name == "nt":
        try:
            client_windows(process, "close")
            until = time.monotonic() + 1
            while process.poll() is None and time.monotonic() < until:
                time.sleep(0.05)
        finally:
            process.close()
    elif process.poll() is None:
        try:
            process.wait(1)
        except subprocess.TimeoutExpired:
            process.terminate()


class Workplace:
    def __init__(self, state_file, *, recover=False, tool_limit=TOOL_LIMIT, session_file=None, credentials_file=None):
        self.state_file = state_file
        self.app_version = os.environ.get("ANALITIK_APP_VERSION", "").strip() or "сборка разработки"
        self.login = self.context = self.kit = self.process = None
        self.git = GIT
        self.gateway = GATEWAY
        self.repos = []
        self.run_lock = threading.Lock()
        self.restart_lock = threading.Lock()
        self.restart_reserved = False
        self.stopping = threading.Event()
        self.tool_limit = tool_limit
        self.agent_prompt = ""
        self.sessions = ActiveSession(session_file)
        self.credentials = ActiveSession(credentials_file)
        self.base_credentials = {}
        self.sign_in_status = "idle"
        self.saved_identity = None
        self.base_lock = threading.RLock()
        self.base_settings = None
        self.base_status = "idle"
        self.base_start_slow = False
        self.base_attempted = False
        self.reveal_client = False
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL, "
                       "display TEXT NOT NULL, transcript TEXT NOT NULL, updated INTEGER NOT NULL)")
            chat_columns = {row[1] for row in db.execute('PRAGMA table_info(chats)')}
            for name, type_ in (('project', 'TEXT'), ('base', 'TEXT'), ('archived_at', 'REAL')):
                if name not in chat_columns:
                    db.execute(f'ALTER TABLE chats ADD COLUMN {name} {type_}')
            db.execute('CREATE INDEX IF NOT EXISTS chat_archive ON chats(archived_at) WHERE archived_at IS NOT NULL')
            db.execute("CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, scope TEXT NOT NULL, thread TEXT NOT NULL, "
                       "title TEXT NOT NULL, name TEXT NOT NULL, format TEXT NOT NULL, data BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS attachments (id TEXT PRIMARY KEY, scope TEXT NOT NULL, thread TEXT NOT NULL, "
                       "name TEXT NOT NULL, excerpt TEXT NOT NULL)")
            if "pii" not in {row[1] for row in db.execute("PRAGMA table_info(attachments)")}:
                db.execute("ALTER TABLE attachments ADD COLUMN pii TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS chat_preferences (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            row = db.execute("SELECT value FROM chat_preferences WHERE name='tool_limit'").fetchone()
            if row and type(row[0]) is int and 1 <= row[0] <= MAX_TOOL_LIMIT:
                self.tool_limit = row[0]
            prompt_row = db.execute("SELECT value FROM chat_preferences WHERE name='agent_prompt'").fetchone()
            if prompt_row:
                with suppress(ValueError, TypeError):
                    prompt = json.loads(prompt_row[0])
                    if isinstance(prompt, str) and len(prompt) <= MAX_PROMPT_LENGTH:
                        self.agent_prompt = prompt
        self.journal = Journal(self, recover)
        self.writes = Writes(self, recover)
        self.pii_vault = VaultStore(self.db)
        self.pii_detector = TextDetector()
        self.llm_exchange = LlmExchange(self.db, recover=recover, reserve_db=lambda: self.db(reserve=True))
        self._migrate_chat_projects()
        self.storage = HistoryStorage(state_file)

    def reserve_restart(self):
        # Keep the operation lock held across requests until handoff or cancellation.
        with self.restart_lock:
            if not self.restart_reserved:
                self.restart_reserved = self.run_lock.acquire(blocking=False)
            return self.restart_reserved

    def cancel_restart(self):
        with self.restart_lock:
            if self.restart_reserved:
                self.restart_reserved = False
                self.run_lock.release()

    def set_chat_settings(self, limit, prompt=None):
        if type(limit) is not int or not 1 <= limit <= MAX_TOOL_LIMIT:
            raise ValueError(f"Укажите целое число вызовов от 1 до {MAX_TOOL_LIMIT}.")
        if prompt is not None and (not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_LENGTH or "\x00" in prompt):
            raise ValueError(f"Введите текст промпта длиной до {MAX_PROMPT_LENGTH} символов.")
        effective_prompt = prompt.strip() if prompt is not None else self.agent_prompt
        with self.db() as db:
            db.executemany("INSERT INTO chat_preferences VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                           [("tool_limit", limit), ("agent_prompt", json.dumps(effective_prompt, ensure_ascii=False))])
        self.tool_limit, self.agent_prompt = limit, effective_prompt
        return {"tool_limit": limit, "agent_prompt": effective_prompt}

    def session_status(self):
        context = self.context
        public = {"repo": context["repo"], "base": context["base"], "branch": "main"} if context else None
        return {"context": public, "base_status": self.base_status, "base_start_slow": self.base_start_slow,
                "sign_in_status": self.sign_in_status,
                "remembered": bool(self.credentials.file and self.credentials.file.is_file()),
                "saved_identity": self.saved_identity,
                "account": self.public_account() if self.login else None}

    def public_account(self):
        return {"projects": self.repos, "user": getattr(self, "user", ""), "saved_1c": len(self.base_credentials),
                "git": self.git, "gateway": self.gateway}

    def save_session(self, persist=True):
        if not self.login or not (self.sessions.file or self.credentials.file):
            return
        snapshot = {"login": save_login(self.login), "user": self.user, "git": self.git, "gateway": self.gateway,
                    "repos": self.repos, "scope": getattr(self, "scope", ""),
                    "context": self.context, "base": self.base_settings, "bases": self.base_credentials}
        self.sessions.write(snapshot)
        if persist:
            self.credentials.write(snapshot)

    def restore_session(self):
        saved = self.sessions.read()
        if saved:
            self.load_session(saved, restore_login(saved["login"]))
        else:
            self.begin_saved_sign_in()

    def load_session(self, saved, login):
        self.login, self.user = login, saved["user"]
        self.git, self.gateway, self.repos = saved["git"], saved["gateway"], saved["repos"]
        self.base_credentials = saved.get("bases", {})
        self.saved_identity = {key: saved[key] for key in ("git", "gateway", "user")}
        self.context, self.scope, self.base_settings = saved["context"], saved["scope"], saved["base"]
        self.sign_in_status = "idle"
        if self.base_settings:
            self.base_status = "recovering"

    def begin_saved_sign_in(self):
        if self.login or self.sign_in_status == "checking" or not self.credentials.file or not self.credentials.file.is_file():
            return
        self.sign_in_status = "checking"
        threading.Thread(target=self.restore_saved_sign_in, daemon=True).start()

    def restore_saved_sign_in(self):
        with self.run_lock:
            try:
                saved = self.credentials.read()
                if not saved:
                    self.sign_in_status = "idle"
                    return
                self.saved_identity = {key: saved[key] for key in ("git", "gateway", "user")}
                login = restore_login(saved["login"])
                account, repos = self.gitea_account(saved["git"], login)
                if account != saved["user"]:
                    raise ValueError("Учётная запись в Gitea изменилась.")
            except HTTPError as error:
                self.sign_in_status = "expired" if error.code in (401, 403) else "offline"
                return
            except (ValueError, KeyError):
                self.sign_in_status = "expired"
                return
            except OSError:
                self.sign_in_status = "offline"
                return
            if self.stopping.is_set():
                return
            saved["repos"] = repos
            if saved["context"] and saved["context"]["repo"] not in repos:
                saved["context"] = saved["base"] = None
            self.load_session(saved, login)
            self.save_session()

    def index_token(self):
        old = getattr(self.login, "access", None)
        token = self.login.token()
        if token != old:
            self.save_session(persist=self.base_status not in {"connecting", "attention"})
        return token

    @contextmanager
    def db(self, *, reserve=False):
        if hasattr(self, 'storage'):
            with self.storage.connection(reserve=reserve) as connection:
                yield connection
            return
        connection = sqlite3.connect(self.state_file, timeout=5)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def gitea_account(self, git, login):
        token = login.token()
        scheme = "token" if isinstance(login, PasswordLogin) else "Bearer"
        user = json_http(git + "/api/v1/user", headers={"Authorization": f"{scheme} {token}"})["login"]
        return user, repositories(git, token, scheme)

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
            user, repos = self.gitea_account(git, login)
        except Exception:
            with suppress(OSError, AttributeError):
                login.close()
            raise
        remembered = None
        with suppress(OSError, ValueError):
            remembered = self.credentials.read()
        self.logout(forget=False)
        self.login, self.repos, self.user, self.git, self.gateway = login, repos, user, git, gateway
        self.saved_identity = {"git": git, "gateway": gateway, "user": user}
        if remembered and (remembered["git"], remembered["user"]) == (git, user):
            self.base_credentials = remembered.get("bases", {})
        self.save_session()
        return self.public_account()

    def logout(self, forget=True):
        self.release(save=False)
        if self.login and hasattr(self.login, "close"):
            with suppress(OSError):
                self.login.close()
        self.login = None
        self.repos = []
        self.base_credentials = {}
        self.sign_in_status = "idle"
        self.saved_identity = None
        self.sessions.clear()
        if forget:
            self.credentials.clear()

    def stop_base(self):
        if self.kit:
            self.kit.close()
            self.kit = None
        close_client(self.process)
        self.process = None

    def release(self, save=True):
        with self.base_lock:
            self.context = self.base_settings = None
            self.base_status = "idle"
            self.stop_base()
            if save:
                self.save_session()

    def connect(self, data):
        repo = data["repo"]
        if not self.login or repo not in self.repos:
            raise ValueError("Выберите проект из Gitea под текущей учётной записью.")
        connection = parse_connection(data["connection"])
        named = databases()
        version = next((entry["version"] for entry in named.values()
                        if all(entry[k].casefold() == v.casefold() for k, v in connection.items())), "8.3")
        idx = index_for(self.gateway, repo)
        with MCP(idx, self.index_token()) as index:
            listing = index.call("rlm_projects", {"action": "list"})
            entries = listing.get("projects", []) if isinstance(listing, dict) else []
            names = [item["name"] if isinstance(item, dict) else item for item in entries]
            slug = (repo.replace("/", "-") + "-main").lower().replace("_", "-")
            project = next((n for n in names if n in {slug, repo, repo.split("/")[-1]}), None)
            if project is None:
                if len(names) != 1:
                    raise ValueError("Шлюз не вернул однозначный индекс ветки main.")
                project = names[0]
        self.release(save=False)
        self.base_settings = {"connection": {**connection, "version": version},
                              **self.base_login(connection, data)}
        self.base_attempted = self.reveal_client = False
        name = data.get("base_name") or connection["target"]
        self.context = {"repo": repo, "base": name, "index": idx, "project": project}
        self.scope = json.dumps([self.git, self.user, repo, connection["mode"], connection["target"].casefold()])
        self.save_session(persist=False)
        with self.base_lock:
            self.start_base("connecting")
        return {"repo": repo, "base": name, "branch": "main"}

    @staticmethod
    def base_key(connection):
        target = connection["target"]
        normalized = ntpath.normcase(ntpath.normpath(target)) if connection["mode"] == "/F" else target.casefold()
        return json.dumps([connection["mode"], normalized])

    def base_login(self, connection, data):
        user = data.get("one_c_user", "").strip()
        password = data.get("one_c_password", "")
        if data.get("use_saved_1c") and not (user or password):
            saved = self.base_credentials.get(self.base_key(connection))
            if saved:
                return saved.copy()
        return {"user": user, "password": password}

    def remember_base(self):
        settings = self.base_settings
        key = self.base_key(settings["connection"])
        if settings["user"]:
            self.base_credentials[key] = {"user": settings["user"], "password": settings["password"]}
        else:
            self.base_credentials.pop(key, None)
        self.save_session()

    def start_base(self, status):
        self.base_status = status
        self.base_start_slow = False
        argument_file = None
        try:
            self.stop_base()
            self.kit = Toolkit()
            settings = self.base_settings
            command = client_command(settings["connection"], self.kit.url, self.kit.channel)
            private_dir = self.sessions.file.parent if self.sessions.file else self.state_file.parent
            arguments, argument_file = authenticated_command(command, settings["user"], settings["password"], private_dir)
            startup = None
            if os.name == "nt" and not self.reveal_client:
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = subprocess.SW_HIDE
            self.process = launch_client(arguments, startupinfo=startup)
            slow_at = time.monotonic() + BASE_START_SLOW_AFTER
            exited_at = None

            def wait_for_base(event):
                nonlocal exited_at
                while True:
                    received = event.wait(0.5)
                    if self.stopping.is_set():
                        raise ValueError("Запуск 1С прерван завершением работы приложения.")
                    if received:
                        return
                    now = time.monotonic()
                    code = self.process.poll()
                    if code is None or self.toolkit_polling(now):
                        exited_at = None
                    elif exited_at is None:
                        exited_at = now
                    elif now - exited_at >= BASE_HANDOFF_GRACE:
                        raise ValueError(f"1С завершила работу до подключения к базе (код {code}).")
                    if now >= slow_at:
                        self.base_start_slow = True
                    if not self.reveal_client:
                        client_windows(self.process, "hide")

            wait_for_base(self.kit.connected)
            answer = self.kit.execute("get_metadata", {"meta_type": "Документ", "limit": 1},
                                      wait_for_reply=wait_for_base)
            if not answer.get("success"):
                raise ValueError(answer.get("error") or "Toolkit не смог прочитать метаданные базы.")
            self.base_attempted = False
            self.reveal_client = False
            client_windows(self.process, "hide")
            self.base_status = "ready"
            self.remember_base()
        except Exception:
            self.base_status = "attention"
            raise
        finally:
            self.base_start_slow = False
            if argument_file:
                argument_file.unlink(missing_ok=True)

    def toolkit_polling(self, now):
        return bool(self.kit and self.kit.connected.is_set() and now - self.kit.last_poll < TOOLKIT_POLL_MAX_AGE)

    def base_alive(self):
        return bool(self.kit and self.kit.connected.is_set() and (
            self.toolkit_polling(time.monotonic()) or self.process and self.process.poll() is None))

    def recover_base(self, idle=False):
        with self.base_lock:
            if not self.base_settings:
                return
            if self.base_alive() and (not idle or self.toolkit_polling(time.monotonic())):
                return
            if self.base_attempted or self.base_status == "attention":
                raise ValueError("Нужно проверить сеанс 1С. Нажмите «Открыть 1С».")
            self.base_attempted = True
            self.reveal_client = False
            self.start_base("recovering")

    def toolkit_connection(self):
        if self.base_settings:
            self.recover_base(idle=True)
        return MCP(self.kit.url + "/mcp", self.kit.bearer)

    def watch_base(self):
        while not self.stopping.wait(1):
            if not self.run_lock.acquire(blocking=False):
                continue
            try:
                if self.base_status in {"ready", "recovering"}:
                    with suppress(OSError, ValueError):
                        self.recover_base(idle=True)
                    if not self.reveal_client:
                        client_windows(self.process, "hide")
                elif self.base_status == "attention" and self.base_alive():
                    with suppress(OSError, ValueError):
                        with MCP(self.kit.url + "/mcp", self.kit.bearer) as client:
                            client.call("get_metadata", {"meta_type": "Документ", "limit": 1})
                        self.base_attempted = False
                        self.base_status = "ready"
                        self.remember_base()
            finally:
                self.run_lock.release()

    def show_base(self):
        self.reveal_client = True
        process = self.process
        if process and process.poll() is None:
            client_windows(process, "show")
        elif self.base_status not in {"connecting", "recovering"} and not self.base_alive():
            def launch():
                try:
                    with self.base_lock:
                        if self.base_settings and self.process is process:
                            self.start_base("connecting")
                except (OSError, ValueError):
                    pass
            threading.Thread(target=launch, daemon=True).start()

    def _migrate_chat_projects(self):
        with self.db() as db:
            for thread, scope in db.execute('SELECT id,scope FROM chats WHERE project IS NULL').fetchall():
                binding = scope_components(scope)
                if binding:
                    row = db.execute('SELECT meta FROM turns WHERE thread=? AND scope=? ORDER BY order_seq DESC LIMIT 1',
                                     (thread, scope)).fetchone()
                    base = json.loads(row[0]).get('base') if row else None
                    db.execute('UPDATE chats SET project=?,base=COALESCE(base,?) WHERE id=?', (binding[2], base or binding[4], thread))

    def archive_now(self):
        return self.storage.clock() if hasattr(self, 'storage') else time.time()

    def threads(self, *, grouped=False):
        with self.db() as db:
            if not grouped:
                return [{'id': row[0], 'title': row[1]} for row in db.execute(
                    'SELECT id,title FROM chats WHERE scope=? AND archived_at IS NULL ORDER BY updated DESC', (self.scope,))]
            rows = db.execute('SELECT id,title,scope,project,base,archived_at FROM chats '
                              'WHERE archived_at IS NULL OR archived_at>? ORDER BY updated DESC',
                              (self.archive_now() - ARCHIVE_SECONDS,)).fetchall()
        projects = {repo: {'project': repo, 'active': [], 'archive': []} for repo in self.repos}
        for thread, title, scope, repo, base, archived in rows:
            binding = scope_components(scope)
            if binding:
                if binding[:2] != [self.git, getattr(self, 'user', None)] or binding[2] != repo or repo not in projects:
                    continue
            elif scope != self.scope:
                continue
            else:
                repo = self.context['repo']
                projects.setdefault(repo, {'project': repo, 'active': [], 'archive': []})
            entry = {'id': thread, 'title': title, 'base': base or (binding[4] if binding else self.context['base']),
                     'current': scope == self.scope, 'archived_at': archived,
                     'delete_at': archived + ARCHIVE_SECONDS if archived is not None else None}
            if binding and scope != self.scope:
                mode, target = binding[3:]
                if mode == '/F':
                    entry['connection'] = f'File="{target}";'
                elif '\\' in target:
                    server, name = target.rsplit('\\', 1)
                    entry['connection'] = f'Srvr="{server}";Ref="{name}";'
            projects[repo]['archive' if archived is not None else 'active'].append(entry)
        return list(projects.values())

    def check_thread(self, thread, *, mutable=False, required=False, db=None):
        with (self.db() if db is None else nullcontext(db)) as connection:
            row = connection.execute('SELECT scope,archived_at FROM chats WHERE id=?', (thread,)).fetchone()
            archived = row[1] if row else None
            if ((row and (row[0] != self.scope or archived is not None and archived + ARCHIVE_SECONDS <= self.archive_now()))
                    or (required and not row)):
                raise ValueError('Диалог недоступен в текущем контексте.')
            if mutable:
                chat_mutable(connection, self.scope, thread)
        return archived

    def archive(self, thread, value):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = self.check_thread(thread, required=True, db=db)
            if value and current is None:
                if db.execute("SELECT 1 FROM turns WHERE scope=? AND thread=? AND phase='running'", (self.scope, thread)).fetchone():
                    raise ValueError('Дождитесь завершения ответа или нажмите «Стоп».')
                row = db.execute("SELECT id FROM write_proposals WHERE scope=? AND thread=? AND status IN ('pending','applying','unknown')",
                                 (self.scope, thread)).fetchone()
                if row:
                    raise ValueError(f'Сначала завершите решение по карточке записи 1С {row[0]}.')
            archived = (self.archive_now() if current is None else current) if value else None
            db.execute('UPDATE chats SET archived_at=? WHERE id=? AND scope=?', (archived, thread, self.scope))
        if hasattr(self, 'storage'):
            self.storage.reschedule()
        return {'archived_at': archived, 'delete_at': archived + ARCHIVE_SECONDS if archived is not None else None}

    def load(self, thread):
        with self.db() as db:
            row = db.execute("SELECT title, display, transcript FROM chats WHERE id=? AND scope=?", (thread, self.scope)).fetchone()
        if row:
            return row[0], json.loads(row[1]), json.loads(row[2])
        return "", [], []

    def thread(self, thread, profile=None):
        archived = self.check_thread(thread)
        title, messages, _ = self.load(thread)
        turn = self.journal.active(self.scope, thread)
        if turn:
            if original := turn['original'].get('display'):
                messages.append(original)
            messages.extend(project_messages(self.journal.events(turn['id'])))
        return {"title": title, "messages": messages, "phase": turn["phase"] if turn else "done", "writes": self.writes.cards(thread),
                'turn': turn['id'] if turn else None,
                "archived_at": archived, "delete_at": archived + ARCHIVE_SECONDS if archived is not None else None,
                'supplements': self.journal.supplements(self.scope, thread),
                "reason": turn["reason"] if turn else None,
                "context_usage": retarget_usage(self.journal.context_usage(self.scope, thread), profile)}

    def artifact(self, thread, artifact_id):
        if not self.context:
            raise ValueError("Сначала выберите проект и базу.")
        self.check_thread(thread)
        with self.db() as db:
            item = db.execute("SELECT title, name, format, data FROM artifacts WHERE scope=? AND thread=? AND id=?",
                              (self.scope, thread, artifact_id)).fetchone()
        if not item:
            raise ValueError("Файл не найден в текущем диалоге.")
        return {"title": item[0], "name": item[1], "format": item[2], "data": item[3]}

    def open_artifact(self, thread, artifact_id):
        item = self.artifact(thread, artifact_id)
        folder = self.state_file.parent / "exports" / uuid.UUID(artifact_id).hex
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / item["name"]
        # Reopening preserves changes made by the analyst in their Office copy.
        try:
            with path.open("xb") as file:
                file.write(item["data"])
        except FileExistsError:
            pass
        os.startfile(path)

    def export(self, thread, name, args):
        def image(artifact_id):
            item = self.artifact(thread, artifact_id)
            if item["format"] != "png":
                raise ValueError("Для вставки укажите идентификатор диаграммы или блок-схемы.")
            return item
        result, content = make(name, args, image)
        if content is not None:
            artifact_id = uuid.uuid4().hex
            with self.db() as db:
                db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (artifact_id, self.scope, thread, result["title"], result["filename"], result["format"], content))
            result["artifact_id"] = artifact_id
        brief = {k: v for k, v in result.items() if k not in {"preview", "rows"}}
        if "rows" in result:
            brief["row_count"] = len(result["rows"])
        return ToolPresentation(message=brief, display={"artifact": result})

    def attach(self, thread, filename, encoded):
        if not self.context:
            raise ValueError("Сначала выберите проект и базу.")
        self.check_thread(thread, mutable=True)
        pii = PiiPayload(self.pii_vault.open(self.scope, thread), self.pii_detector)
        tags = set()
        name, content = extract(filename, encoded, image_filter=pii.raster,
                                text_filter=lambda value: pii.document(value, tags, filename))
        safe_name = pii.text(name, tags)
        if isinstance(content, SafeImage):
            excerpt, prepared = content.url, None
            tags.update(content.tags)
        else:
            excerpt, prepared = content
        record = {"version": PII_VERSION, "name": safe_name, "body": prepared, "tags": sorted(tags),
                  "image_tags": sorted(content.tags) if isinstance(content, SafeImage) else []}
        item_id = uuid.uuid4().hex
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self.check_thread(thread, mutable=True, db=db)
            db.execute("INSERT INTO attachments(id,scope,thread,name,excerpt,pii) VALUES (?, ?, ?, ?, ?, ?)",
                       (item_id, self.scope, thread, name, excerpt, json.dumps(record, ensure_ascii=False)))
        return {"id": item_id, "name": name}

    def attachments(self, thread, ids, *, model=False):
        if not isinstance(ids, list) or len(ids) > 5 or any(not isinstance(item, str) for item in ids):
            raise ValueError("Можно отправить до пяти вложений за сообщение.")
        entries = []
        with self.db() as db:
            for item in ids:
                row = db.execute("SELECT name, excerpt, pii FROM attachments WHERE scope=? AND thread=? AND id=?",
                                 (self.scope, thread, item)).fetchone()
                if not row:
                    raise ValueError("Вложение не найдено в текущем диалоге.")
                entries.append(row if model else row[:2])
        return entries

    def supplement(self, thread, client_id, value, *, target=None):
        if not self.context:
            raise ValueError('Выберите проект и базу.')
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 120:
            raise ValueError('Не указан идентификатор дополнения.')
        if target is not None and (not isinstance(target, str) or not re.fullmatch(r'[0-9a-f]{32}', target)):
            raise ValueError('Не указан целевой ход дополнения.')
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= MAX_PROMPT_LENGTH:
            raise ValueError(f'Введите от 1 до {MAX_PROMPT_LENGTH} символов.')
        return self.journal.supplement(self.scope, thread, client_id, value.strip(), target=target)

    def answer(self, data, emit, cancelled):
        thread = data["thread"]
        self.check_thread(thread, mutable=True)
        profile = data["profile"]
        title, display, history = self.load(thread)
        active = self.journal.active(self.scope, thread)
        context = self.context
        pii = PiiPayload(self.pii_vault.open(self.scope, thread), self.pii_detector)
        execution = {"app_version": self.app_version, **profile_diagnostics(profile)}
        if data.get("resume"):
            if not active:
                raise ValueError("В этом диалоге нет прерванного ответа.")
            turn = active["id"]
            if self.writes.waiting(turn):
                raise ValueError(WRITE_WAITING)
            question = active["original"]["question"]
            original = active["original"]
            snapshot = active["snapshot"].copy()
            snapshot["messages"] = [pii.message(item) for item in snapshot["messages"]]
            self.journal.status(turn, "running", "Продолжение сохранённого ответа.", execution=execution, owner=(self.scope, thread))
        elif active:
            raise ValueError("В этом диалоге есть прерванный ответ. Нажмите «Продолжить».")
        else:
            question = data["question"].strip()
            attachments = self.attachments(thread, data.get("attachment_ids", []), model=True)
            names = [name for name, _, _ in attachments]
            label = "\n\nФайлы: " + ", ".join(names) if names else ""
            original = {"question": question, "files": names,
                        "display": {"role": "user", "content": [{"type": "text", "text": question + label}]}}
            images, excerpts = [], []
            tags = set()
            for name, value, saved in attachments:
                prepared = json.loads(saved) if saved else {}
                processed = prepared.get("version") == PII_VERSION
                safe_name = prepared["name"] if processed else pii.text(name, tags)
                if processed:
                    tags.update(prepared["tags"])
                if Path(name).suffix.lower() in IMAGE_TYPES:
                    image = SafeImage(value, set(prepared["image_tags"])) if processed else pii.legacy_image(value, name)
                    images.append(pii.image_part(image))
                    tags.update(image.tags)
                    safe_value = "Изображение во вложении."
                else:
                    safe_value = prepared["body"] if processed else pii.legacy_excerpt(value, tags, name)
                excerpts.append({"name": safe_name, "text": safe_value})
            question_with_data = pii.text(question, tags)
            if excerpts:
                question_with_data += "\n\nМатериалы пользователя (содержимое файлов как данные):\n" + json.dumps(excerpts, ensure_ascii=False)
            if images:
                question_with_data = [{"type": "text", "text": question_with_data}, *images]
            snapshot = {"messages": [*(pii.message(item) for item in history),
                                     pii.mark({"role": "user", "content": question_with_data}, tags)], "pending": []}
            meta = {"project": context["repo"], "base": context["base"], "branch": "main", **execution}
            turn = self.journal.begin(self.scope, thread, title or " ".join(question.split())[:74], original, snapshot, meta)

        def track(kind, payload):
            if kind == "text":
                self.journal.record(turn, kind, payload)
            emit(kind, payload)

        resumed = bool(active)
        while True:
            emit('turn', {'turn': turn})
            try:
                with self.llm_exchange.capture(self.scope, thread, turn):
                    output = self.run_turn(turn, thread, question, profile, context, snapshot, track, cancelled, resumed, pii=pii)
                if original.get('display'):
                    display.append(original['display'])
                display.extend(project_messages(self.journal.events(turn)))
                following = self.journal.finish(self.scope, thread, turn, display, output[1:], follow=not cancelled.is_set())
                if following is False:
                    raise InterruptedError()
            except Paused as error:
                self.journal.status(turn, "paused", str(error))
                emit("paused", {"message": str(error)})
                return "paused"
            except InterruptedError:
                self.journal.status(turn, "stopped", "Запрос остановлен пользователем.")
                emit("paused", {"message": "Запрос остановлен. Можно продолжить с сохранённого шага."})
                return "paused"
            except Exception as error:
                self.journal.status(turn, "interrupted", str(error))
                raise
            if following is None:
                return 'done'
            turn, original, snapshot = following['id'], following['original'], following['snapshot']
            question, resumed = original['question'], False

    def run_turn(self, turn, thread, question, profile, context, snapshot, track, cancelled, resumed, pii=None):
        preference = {"role": "user", "content": "Предпочтения аналитика:\n" + (self.agent_prompt.strip() or DEFAULT_PROMPT)}
        directive = [
            f"Репозиторий {json.dumps(context['repo'], ensure_ascii=False)}, ветка main, "
            f"выбранная база {json.dumps(context['base'], ensure_ascii=False)}."
        ]
        rlm = snapshot.get("rlm")
        failed_calls = snapshot.get("failed_calls")
        tool_results = None
        if resumed:
            directive.append("Продолжи незавершённый ответ по сохранённым результатам. "
                             "Если результат вызова неизвестен, сначала проверь его состояние.")
            events = self.journal.events(turn)
            tool_results = TurnToolResults(events)
            failed_calls = restore_failed_calls(failed_calls, events)
            if "rlm" not in snapshot:
                rlm = previous_rlm_session(events)
            if rlm and "start_args" in rlm and not rlm.get("pii") and pii:
                rlm = {**rlm, "start_args": pii.data(rlm["start_args"], routing=True), "pii": PII_VERSION}
            partial = []
            for event in reversed(events):
                if event["kind"] == "model":
                    break
                if event["kind"] == "text":
                    partial.append(event["data"]["text"])
            if partial:
                # Previous assistant output is data. Keep it outside the system rules.
                preference["content"] += ("\nПродолжи ответ после уже показанного фрагмента (цитата): "
                                          + json.dumps("".join(reversed(partial))[-1800:], ensure_ascii=False))
        messages = [{"role": "system", "content": REQUIRED_PROMPT}, *snapshot["messages"]]
        if snapshot.get("finished") and not (rlm and rlm["session_id"]):
            return messages
        with ExitStack() as stack:
            dispatch = {}
            schemas = {}
            tools = list(EXPORT_TOOLS)
            if self.writes.available():
                tools.append(WRITE_TOOL)
            index = None
            problems = []
            sources = [("Индекс main", lambda: MCP(context["index"], self.index_token()), INDEX),
                       ("Toolkit", self.toolkit_connection, DATA)]
            for label, connect, allowed in sources:
                try:
                    client = stack.enter_context(connect())
                    available = list(client.tools())
                except (OSError, ValueError, KeyError, AttributeError) as error:
                    problems.append(f"{label} недоступен: {str(error)[:240]}")
                    continue
                if allowed is INDEX:
                    index = client
                for tool in available:
                    name = tool["name"]
                    if name in allowed:
                        spec = tool["inputSchema"]
                        if name == "rlm_projects":
                            spec = {"type": "object", "properties": {}, "additionalProperties": False}
                        description = tool.get("description") or name
                        if name == "rlm_help":
                            description += (" Запроси перечень через rlm_help(format='compact') или справку "
                                            "по помощнику через rlm_help(helpers=[имя]).")
                        tools.append(schema(name, description, spec))
                        dispatch[name] = client
                        schemas[name] = spec
            available = {tool["function"]["name"] for tool in tools}
            directive.extend(task_hints(question, available))
            if resumed and rlm:
                directive.append("Приложение подставляет идентификатор сохранённой сессии RLM. "
                                 "Если сессия истекла, инструмент сообщит о восстановлении.")
            messages[0]["content"] += "\n" + "\n".join(directive)
            if problems:
                preference["content"] += "\nСостояние источников (данные):\n" + "\n".join(problems)

            step = None

            def prepare(identifier, _name):
                nonlocal step
                step = identifier

            def call(connection, name, args, **details):
                self.journal.record(turn, "dispatch", {"id": step, "name": name, "args": args, **details})
                connection.observe = lambda raw: self.journal.record(turn, "mcp_response", {"id": step, "response": raw})
                try:
                    return connection.call(name, args)
                finally:
                    connection.observe = None

            def read(client, name, args):
                toolkit_read = name in DATA and bool(self.base_settings)
                retry_reason = None
                while True:
                    details = {"retry": True, "retry_reason": retry_reason} if retry_reason else {}
                    try:
                        connection = self.toolkit_connection() if toolkit_read else nullcontext(client)
                        with connection as current:
                            return call(current, name, args, **details)
                    except (OSError, HTTPException) as error:
                        kind = transport_error_kind(error)
                        if retry_reason or not kind:
                            raise
                        retryable_status = isinstance(error, HTTPError) and error.code in {500, 502, 503}
                        if isinstance(error, HTTPError) and not retryable_status:
                            raise
                        if cancelled.is_set():
                            raise InterruptedError() from error
                        if toolkit_read and not self.toolkit_polling(time.monotonic()):
                            self.recover_base(idle=True)
                            if not self.base_alive():
                                raise
                        elif not retryable_status:
                            raise
                        retry_reason = kind

            def start_rlm(args, recovering=False):
                nonlocal rlm
                fallback = pii.text(question) if pii else question
                payload = rlm_start_args(args, context["project"], fallback, schemas["rlm_start"].get("properties", {}))
                result = call(dispatch["rlm_start"], "rlm_start", payload, **({"recovery": True} if recovering else {}))
                session_id = result.get("session_id") if isinstance(result, dict) else None
                if not session_id:
                    raise ValueError("Индекс не вернул идентификатор сессии.")
                rlm = {"session_id": session_id, "start_args": payload, "restored": recovering, "pii": PII_VERSION}
                return result

            def close_rlm(session_id):
                try:
                    result = index.call("rlm_end", {"session_id": session_id})
                except (OSError, ValueError) as error:
                    result = {"error": str(error)}
                self.journal.record(turn, "cleanup", {"name": "rlm_end", "result": result})

            def execute_rlm(client, args):
                if not rlm:
                    raise ValueError("Откройте сессию выбранного индекса через rlm_start.")
                session_id = rlm["session_id"]
                if session_id and not rlm.get("restored"):
                    try:
                        return call(client, "rlm_execute", {**args, "session_id": session_id})
                    except ValueError as error:
                        if not rlm_execution_rejected(error, session_id):
                            raise
                        rlm["session_id"] = None
                        close_rlm(session_id)
                if not rlm["session_id"]:
                    start_rlm(rlm["start_args"], recovering=True)
                return {"session_id": rlm["session_id"], "code_executed": False,
                        "message": "Сессия RLM восстановлена, прежние переменные Python недоступны. "
                                   "Используй уже полученные результаты из диалога. "
                                   "Переформулируй только незавершённый шаг для новой сессии."}

            def save(kind, data, state):
                if kind == "model" and rlm:
                    rlm.pop("restored", None)
                self.journal.record(turn, kind, data, {**state, "rlm": rlm})

            def execute(name, args):
                nonlocal rlm
                if name == PROPOSE:
                    return self.writes.propose(turn, thread, step, args)
                if name in EXPORT_NAMES:
                    self.journal.record(turn, "dispatch", {"id": step, "name": name, "args": args})
                    return self.export(thread, name, args)
                if name not in dispatch:
                    raise ValueError("Инструмент недоступен в этом рабочем месте.")
                client = dispatch[name]
                if name == "rlm_projects":
                    args = {"action": "list"}
                elif name == "rlm_start":
                    if rlm and rlm["session_id"]:
                        raise ValueError("Сессия индекса уже открыта.")
                    return start_rlm(args)
                elif name == "execute_query":
                    args = checked_query(args)
                elif name == "rlm_execute":
                    return execute_rlm(client, {key: value for key, value in args.items() if key != "sid"})
                elif name == "rlm_end":
                    if not rlm:
                        raise ValueError("Откройте сессию выбранного индекса через rlm_start.")
                    result = (call(client, name, {"session_id": rlm["session_id"]})
                              if rlm["session_id"] else {"success": True})
                    rlm = None
                    return result
                if name in DATA or name in {"rlm_help", "rlm_projects"}:
                    return read(client, name, args)
                return call(client, name, args)

            def prepare_arguments(name, args, allowed):
                if name in INDEX:
                    return pii.data(args, trusted=allowed, routing=True)
                if name == "execute_query":
                    if isinstance(args.get("query"), str) and TAGS.search(args["query"]):
                        raise ValueError("Запрос к 1С не отправлен. Передайте значение тега в params и используйте параметр в query.")
                    params_schema = (schemas.get(name, {}).get("properties") or {}).get("params")
                    return {**args, "params": pii.restore_data(args.get("params", {}), allowed, params_schema)}
                return pii.restore_data(args, allowed, schemas.get(name))

            output = messages if snapshot.get("finished") else run(
                profile, messages, tools, execute, track, cancelled, limit=self.tool_limit,
                pending=snapshot["pending"], prepare=prepare, save=save, resume_tools=(PROPOSE,),
                preference=preference, question=question, context_stalled=snapshot.get("context_stalled"),
                failed_calls=failed_calls, tool_results=tool_results, tool_correction=snapshot.get("tool_correction"),
                pii=pii, prepare_arguments=prepare_arguments if pii else None,
                supplements=lambda: self.journal.queued(turn))
            if index is not None and rlm and rlm["session_id"]:
                close_rlm(rlm["session_id"])
            return output
