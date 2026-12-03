import ctypes
import json
import os
import tempfile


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
        self.profile = None
        if os.name == "nt" and self.path.is_file():
            try:
                self.profile = json.loads(windows_secret(self.path.read_bytes(), False))
            except (OSError, ValueError):
                pass

    def public(self):
        if self.profile:
            return {k: v for k, v in self.profile.items() if k != "key"}

    def apply(self, profile):
        if os.name == "nt":
            encrypted = windows_secret(json.dumps(profile, ensure_ascii=False).encode(), True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
                staging = file.name
                file.write(encrypted)
            try:
                os.replace(staging, self.path)
            finally:
                if os.path.exists(staging):
                    os.unlink(staging)
        self.profile = profile
