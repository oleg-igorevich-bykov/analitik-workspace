import json
import os
from pathlib import Path
import tempfile
import time

from .catalog import Login, PasswordLogin
from .profiles import windows_secret


class ActiveSession:
    """A Windows user-scoped encrypted session or saved account."""
    def __init__(self, file):
        self.file = Path(file) if file else None

    def read(self):
        if not self.file or not self.file.is_file():
            return None
        return json.loads(windows_secret(self.file.read_bytes(), False))

    def write(self, value):
        if not self.file:
            return
        data = windows_secret(json.dumps(value, ensure_ascii=False).encode(), True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.file.parent, prefix=self.file.stem + "-", delete=False) as staging:
                tmp = Path(staging.name)
                staging.write(data)
            os.replace(tmp, self.file)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def clear(self):
        if self.file:
            self.file.unlink(missing_ok=True)


def save_login(login):
    if isinstance(login, PasswordLogin):
        return {"method": "password", "access": login.access, "tokens_url": login.tokens_url, "token_id": login.token_id}
    return {"method": "oauth", "access": login.access, "client_id": login.client_id, "gateway": login.gateway,
            "expires_at": login.expires_at, "refresh_token": login.refresh_token}


def restore_login(details):
    if details["method"] == "password":
        login = PasswordLogin.__new__(PasswordLogin)
        for key in ("access", "tokens_url", "token_id"):
            setattr(login, key, details[key])
        return login
    login = Login(details["client_id"], {"access_token": details["access"], "refresh_token": details["refresh_token"]},
                  details["gateway"])
    if "expires_at" in details:
        login.expires_at = details["expires_at"]
    else:
        login.expires_at = time.time() + max(0, details["until"] - time.monotonic())
    return login
