"""Вход Gitea, удалённые проекты и реестр информационных баз Windows."""

import base64
import configparser
import hashlib
import json
import os
import re
import secrets
import struct
import threading
import time
import tempfile
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from .http import NoRedirect, json_http

ROOT = Path(__file__).resolve().parent.parent
GIT = "https://git.aiprj.ru"
GATEWAY = "https://mcp.aiprj.ru"


def api(url, token="", data=None, form=False, scheme="Bearer"):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = scheme + " " + token
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = (urlencode(data) if form else json.dumps(data)).encode()
    req = Request(url, headers=headers, data=data)
    with build_opener(NoRedirect()).open(req, timeout=18) as result:
        return json.load(result)


def gitea_login(gateway):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(52)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    received = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            q = parse_qs(parsed.query)
            if parsed.path != "/callback" or not secrets.compare_digest(q.get("state", [""])[0], state):
                self.send_error(400)
                return
            received.update(q)
            message = "Вход завершён. Вернитесь в окно аналитика." if "code" in q else "Вход отменён."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(message.encode())

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        app = api(gateway + "/register", data={"client_name": "Аналитик 1С", "redirect_uris": [redirect],
                  "token_endpoint_auth_method": "none"})
        fields = {"client_id": app["client_id"], "redirect_uri": redirect, "response_type": "code",
                  "scope": "openid profile groups read:user read:repository", "state": state,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        if not webbrowser.open(gateway + "/authorize?" + urlencode(fields)):
            raise ValueError("Не удалось открыть браузер для входа в Gitea.")
        server.timeout = 1
        until = time.monotonic() + 180
        while not received and time.monotonic() < until:
            server.handle_request()
        if "code" not in received:
            raise ValueError("Вход отменён или время ожидания истекло.")
    auth = api(gateway + "/token", data={"grant_type": "authorization_code", "client_id": app["client_id"],
               "redirect_uri": redirect, "code_verifier": verifier, "code": received["code"][0]}, form=True)
    return Login(app["client_id"], auth, gateway)


class Login:
    def __init__(self, client_id, auth, gateway):
        self.client_id = client_id
        self.gateway = gateway
        self.lock = threading.Lock()
        self.refresh_token = ""
        self.update(auth)

    def update(self, auth):
        self.access = auth["access_token"]
        self.expires_at = time.time() + int(auth.get("expires_in", 3600))
        self.refresh_token = auth.get("refresh_token") or self.refresh_token

    def token(self):
        with self.lock:
            if time.time() + 60 >= self.expires_at:
                if not self.refresh_token:
                    raise ValueError("Сеанс Gitea истёк. Войдите повторно.")
                self.update(api(self.gateway + "/token", data={"grant_type": "refresh_token", "client_id": self.client_id,
                                "refresh_token": self.refresh_token}, form=True))
            return self.access


def pages(git, path, token, scheme):
    page = 1
    while True:
        rows = api(git + "/api/v1/" + path + "?" + urlencode({"limit": 50, "page": page}), token, scheme=scheme)
        if not isinstance(rows, list):
            raise ValueError("Gitea вернула некорректный список.")
        if not rows:
            return
        yield from rows
        page += 1


def repositories(git, token, scheme):
    return sorted({r["full_name"] for r in pages(git, "user/repos", token, scheme)
                   if not r.get("empty") and r.get("permissions", {}).get("pull", True)}, key=str.casefold)


class PasswordLogin:
    def __init__(self, git, login, password, otp):
        self.git = git
        self.tokens_url = git + "/api/v1/users/" + quote(login, safe="") + "/tokens"
        basic = base64.b64encode(f"{login}:{password}".encode()).decode()
        headers = {"Authorization": "Basic " + basic}
        if otp:
            headers["X-Gitea-OTP"] = otp
        reply = json_http(self.tokens_url, headers=headers,
                          payload={"name": "analitik-workspace-" + uuid.uuid4().hex[:12],
                                   "scopes": ["read:user", "read:repository"]})
        self.access = reply["sha1"]
        self.token_id = reply["id"]

    def token(self):
        return self.access

    def close(self):
        # Some Gitea versions require password auth or a write scope for revocation.
        json_http(f"{self.tokens_url}/{self.token_id}", method="DELETE",
                  headers={"Authorization": "token " + self.access}, timeout=5)


def index_for(gateway, repo):
    slug = (repo.replace("/", "-") + "-main").lower().replace("_", "-")
    return gateway + "/mcp/" + quote(slug, safe="") + "-rlm"

def parse_connection(value):
    value = value.strip()
    if re.fullmatch(r"(?:[A-Za-z]:[\\/]|\\\\)[^\r\n\x00\"]+", value):
        target, mode = value, "/F"
    else:
        fields = re.findall(r'\s*(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|([^;]*))\s*(?:;|$)', value)
        conn = {key.lower(): (quoted or raw).replace('""', '"').strip() for key, quoted, raw in fields}
        if not fields or "".join(m.group() for m in re.finditer(
                r'\s*\w+\s*=\s*(?:"(?:[^"]|"")*"|[^;]*)\s*(?:;|$)', value)) != value:
            raise ValueError("Укажите путь к файловой базе или строку File= / Srvr= и Ref=.")
        if set(conn) == {"file"}:
            target, mode = conn["file"], "/F"
        elif set(conn) == {"srvr", "ref"} and conn["srvr"] and conn["ref"]:
            target, mode = conn["srvr"] + "\\" + conn["ref"], "/S"
        else:
            raise ValueError("В строке подключения допустимы File либо Srvr и Ref.")
    if not target or target.startswith("/") or any(ch in target for ch in ('"', "\x00", "\r", "\n")):
        raise ValueError("Некорректный адрес базы 1С.")
    if mode == "/F" and not Path(target).is_absolute():
        raise ValueError("Укажите абсолютный путь к файловой базе 1С.")
    return {"mode": mode, "target": target}


def databases():
    start = Path(os.environ["APPDATA"]) / "1C/1CEStart"
    def ini(path, sections=True):
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "utf-16", "cp1251"):
            try:
                text = raw.decode(enc)
                if "\0" not in text:
                    break
            except UnicodeError:
                pass
        else:
            raise ValueError("Не удалось прочитать список баз 1С.")
        if not sections:
            return text
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(text)
        return parser

    paths = [start / "ibases.v8i"]
    cfg = start / "1CEStart.cfg"
    if cfg.is_file():
        for line in ini(cfg, False).splitlines():
            key, _, val = line.partition("=")
            if key.strip().lower() == "commoninfobases":
                paths.append(start / os.path.expandvars(val.strip().strip('"')))
    found = {}
    for path in dict.fromkeys(paths):
        if not path.is_file():
            continue
        settings = ini(path)
        for name in settings.sections():
            row = settings[name]
            # Берём только поля, необходимые клиенту 1С. Пароли из реестра не импортируются.
            pairs = re.findall(r'(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|([^;]*))\s*(?:;|$)', row.get("connect", ""))
            conn = {k.lower(): (v or plain).replace('""', '"').strip() for k, v, plain in pairs}
            if conn.get("file"):
                mode, target = "/F", conn["file"]
            elif conn.get("srvr") and conn.get("ref"):
                mode, target = "/S", conn["srvr"] + "\\" + conn["ref"]
            else:
                continue
            if target.startswith("/") or '"' in target or "\x00" in target:
                continue
            label = name if name not in found or found[name]["target"] == target else f"{name} ({target})"
            found[label] = {"mode": mode, "target": target, "version": row.get("version", "8.3")}
    return found


def client_command(db, url, channel):
    target = db["target"]
    if db["mode"] == "/F" and not (Path(target) / "1Cv8.1CD").is_file():
        raise ValueError("Файловая база недоступна по адресу из списка запуска 1С.")
    version = db["version"].strip() or "8.3"
    prefix = tuple(int(i) for i in version.split(".") if i.isdigit()) or (8, 3)
    matches = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(key)
        if not base:
            continue
        for exe in (Path(base) / "1cv8").glob("8.*/bin/1cv8.exe"):
            parts = exe.parents[1].name.split(".")
            if all(p.isdigit() for p in parts):
                number = tuple(map(int, parts))
                if number[:len(prefix)] == prefix:
                    matches.append((number, exe))
    if not matches:
        raise ValueError(f"Не найден установленный клиент 1С {version}.")
    exe = max(matches, key=lambda pair: pair[0])[1]
    with exe.open("rb") as f:
        f.seek(60)
        pe = struct.unpack("<I", f.read(4))[0]
        f.seek(pe)
        signature, machine = struct.unpack("<4sH", f.read(6))
    if signature != b"PE\0\0" or machine not in (0x8664, 0x14c):
        raise ValueError("Разрядность установленного клиента 1С не поддерживается.")
    epf = ROOT / "toolkit" / ("MCP_Toolkit.epf" if machine == 0x8664 else "MCP_Toolkit_x86.epf")
    if not epf.is_file():
        raise ValueError("Не найдена обработка " + epf.name)
    opts = f"startup;mode=proxy;url={url};channel={channel};analitik_write_v1=1;danger_auto_write=false;danger_auto_priv=false;danger_confirm=false"
    return [str(exe), "ENTERPRISE", db["mode"], target, "/Execute", str(epf), "/C", opts]


def authenticated_command(command, username, password, directory):
    """Select Windows authentication or supply 1C credentials through a response file."""
    if not username:
        if password:
            raise ValueError("Введите логин 1С для указанного пароля.")
        return [*command, "/WA+"], None
    def quoted(value):
        if any(ch in value for ch in "\x00\r\n"):
            raise ValueError("Недопустимый символ в параметрах запуска 1С.")
        return '"' + value.replace('"', '""') + '"'
    exe, mode, *args = command
    tokens = []
    for key, value in zip(args[::2], args[1::2]):
        tokens.extend([key, quoted(value)])
    line = " ".join([mode, *tokens, "/N", quoted(username), "/P", quoted(password)])
    try:
        encoded = line.encode("mbcs", errors="strict")
    except UnicodeError:
        raise ValueError("Кодировка Windows не поддерживает один из символов параметров 1С.") from None
    with tempfile.NamedTemporaryFile(prefix="1c-login-", suffix=".tmp", dir=directory, delete=False) as file:
        try:
            file.write(encoded)
        except OSError:
            file.close()
            Path(file.name).unlink(missing_ok=True)
            raise
    argument_file = Path(file.name)
    import subprocess
    return subprocess.list2cmdline([exe]) + f' /@"{argument_file}"', argument_file
