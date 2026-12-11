"""Windows DPAPI using the current user's profile. No external dependencies."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import tempfile


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(data, protect):
    src = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.cast(src, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = Blob()
    dll = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = dll.CryptProtectData if protect else dll.CryptUnprotectData
    transform.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    transform.restype = wintypes.BOOL
    if not transform(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ctypes.WinError(ctypes.get_last_error())
    release = ctypes.WinDLL("kernel32").LocalFree
    release.argtypes, release.restype = [ctypes.c_void_p], ctypes.c_void_p
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.memset(outgoing.data, 0, outgoing.size)
        release(outgoing.data)


def location(service, account):
    key = hashlib.sha256((service + "\0" + account).encode()).hexdigest()
    return Path(os.environ["LOCALAPPDATA"]) / "ModernSecondBrain" / "secrets" / key


def put(service, account, secret):
    path = location(service, account)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = _crypt(secret.encode("utf-8"), True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(blob)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def get(service, account):
    try:
        return _crypt(location(service, account).read_bytes(), False).decode("utf-8")
    except OSError as exc:
        raise RuntimeError("Секрет недоступен в текущем профиле Windows.") from exc
