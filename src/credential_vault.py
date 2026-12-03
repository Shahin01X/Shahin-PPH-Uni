"""Windows DPAPI-encrypted local credential vault for optional Moodle auto-relogin.

Uses Windows CryptProtectData / CryptUnprotectData (bound to the current Windows user
account, never stored in plaintext).
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import sys
from ctypes import wintypes
from pathlib import Path

logger = logging.getLogger("moodle_briefing.vault")


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plaintext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI ist nur unter Windows verfügbar.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    out_blob = _DATA_BLOB()

    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "MoodleDailyBriefing",
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise OSError("Windows CryptProtectData fehlgeschlagen.")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI ist nur unter Windows verfügbar.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), in_buf)
    out_blob = _DATA_BLOB()

    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise OSError("Windows CryptUnprotectData fehlgeschlagen.")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class CredentialVault:
    """Stores optional Moodle login credentials encrypted with Windows DPAPI."""

    def __init__(self, vault_path: Path) -> None:
        self.vault_path = vault_path

    def exists(self) -> bool:
        return self.vault_path.exists()

    def save(self, username: str, password: str) -> None:
        payload = json.dumps({"u": username, "p": password}, ensure_ascii=False).encode("utf-8")
        encrypted = _dpapi_protect(payload)
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        self.vault_path.write_text(
            base64.b64encode(encrypted).decode("ascii"),
            encoding="ascii",
        )
        logger.info("Moodle-Zugangsdaten Windows-verschlüsselt gespeichert (DPAPI).")

    def load(self) -> tuple[str, str] | None:
        if not self.vault_path.exists():
            return None
        try:
            raw = base64.b64decode(self.vault_path.read_text(encoding="ascii").strip())
            decrypted = _dpapi_unprotect(raw)
            data = json.loads(decrypted.decode("utf-8"))
            u = str(data.get("u", "")).strip()
            p = str(data.get("p", ""))
            return (u, p) if (u and p) else None
        except Exception as exc:
            logger.warning("Gespeicherte Zugangsdaten konnten nicht entschlüsselt werden: %s", exc)
            return None

    def clear(self) -> None:
        if self.vault_path.exists():
            self.vault_path.unlink()
            logger.info("Gespeicherte Moodle-Zugangsdaten gelöscht.")
