# Chess Assistant Pro - crypto_store.py
"""Transparent Windows DPAPI at-rest secret encryption with graceful plaintext fallback."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import os
import sys
from typing import Any, Iterable

_DPAPI_PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


if sys.platform == "win32":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]


    def _dpapi_protect_bytes(raw: bytes) -> bytes:
        in_buf = ctypes.create_string_buffer(raw)
        blob_in = _DATA_BLOB(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "ChessAssistantPro",
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise ctypes.WinError()
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)


    def _dpapi_unprotect_bytes(enc: bytes) -> bytes:
        in_buf = ctypes.create_string_buffer(enc)
        blob_in = _DATA_BLOB(len(enc), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise ctypes.WinError()
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)
else:
    def _dpapi_protect_bytes(raw: bytes) -> bytes:
        return raw

    def _dpapi_unprotect_bytes(enc: bytes) -> bytes:
        return enc


def is_protected(value: str) -> bool:
    return isinstance(value, str) and value.startswith(_DPAPI_PREFIX)


def protect_secret(value: str) -> str:
    """Protect a non-empty secret with Windows DPAPI (idempotent)."""
    if value is None:
        return ""
    s = str(value)
    if not s or s.startswith(_DPAPI_PREFIX):
        return s
    if os.environ.get("CHESS_DISABLE_DPAPI") == "1" or sys.platform != "win32":
        return s
    try:
        cipher = _dpapi_protect_bytes(s.encode("utf-8"))
        return _DPAPI_PREFIX + base64.b64encode(cipher).decode("ascii")
    except Exception:
        return s


def unprotect_secret(value: str) -> str:
    """Decrypt a DPAPI-protected secret, or return plaintext values untouched."""
    if value is None:
        return ""
    s = str(value)
    if not s.startswith(_DPAPI_PREFIX):
        return s
    if sys.platform != "win32":
        return ""
    try:
        b64 = s[len(_DPAPI_PREFIX):]
        raw = _dpapi_unprotect_bytes(base64.b64decode(b64.encode("ascii")))
        return raw.decode("utf-8")
    except Exception:
        return ""


def protect_fields(record: dict[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    """Return a copy of `record` with specified non-empty string keys DPAPI-protected."""
    out = dict(record)
    for k in keys:
        if k in out and isinstance(out[k], str) and out[k]:
            out[k] = protect_secret(out[k])
    return out


def unprotect_fields(record: dict[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    """Return a copy of `record` with specified DPAPI-protected keys decrypted."""
    out = dict(record)
    for k in keys:
        if k in out and isinstance(out[k], str) and out[k].startswith(_DPAPI_PREFIX):
            out[k] = unprotect_secret(out[k])
    return out
