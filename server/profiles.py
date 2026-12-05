import ctypes
import json
import os
import tempfile

from .context_window import context_profile
from .model_limits import ModelWindows, window_mode


def windows_secret(value, protect):
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]
    data = ctypes.create_string_buffer(value)
    incoming = Blob(len(value), ctypes.cast(data, ctypes.c_void_p))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    command = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if not command(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        release = ctypes.WinDLL("kernel32").LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(result.data)


class Profiles:
    def __init__(self, directory):
        self.path = directory / "model.dpapi"
        self.active = None
        self.values = {}
        self.windows = ModelWindows()
        if os.name == "nt" and self.path.is_file():
            try:
                saved = json.loads(windows_secret(self.path.read_bytes(), False))
                if "profiles" in saved:
                    self.active, self.values = saved["active"], saved["profiles"]
                else:
                    self.active = saved.get("preset", "custom")
                    self.values = {self.active: {**saved, "preset": self.active}}
            except (OSError, ValueError, KeyError, TypeError):
                pass

    @property
    def profile(self):
        return self.values.get(self.active)

    def get(self, preset):
        return self.values.get(preset)

    def resolve(self, profile, refresh=False):
        return self.windows.resolve(profile, refresh)

    def current(self):
        profile = self.profile
        return self.resolve(profile) if profile else None

    def public(self):
        profile = self.current()
        if profile:
            return {k: v for k, v in profile.items() if k != "key"}

    def public_profiles(self):
        return {preset: {**{k: v for k, v in profile.items() if k != "key"},
                         **context_profile(profile), "context_mode": window_mode(profile), "has_key": bool(profile.get("key"))}
                for preset, profile in self.values.items()}

    def clear(self):
        self.path.unlink(missing_ok=True)
        self.active = None
        self.values.clear()
        self.windows = ModelWindows()

    def apply(self, profile):
        preset = profile.get("preset", "custom")
        context_profile(profile)
        updated = {**self.values, preset: {**profile, "preset": preset}}
        if os.name == "nt":
            encrypted = windows_secret(json.dumps({"active": preset, "profiles": updated}, ensure_ascii=False).encode(), True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
                staging = file.name
                file.write(encrypted)
            try:
                os.replace(staging, self.path)
            finally:
                if os.path.exists(staging):
                    os.unlink(staging)
        self.active, self.values = preset, updated
