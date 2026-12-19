"""Fernet encryption helpers for TargetSession.encrypted_auth_state."""
from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


class CryptoConfigError(RuntimeError):
    """Raised when COOKIE_ENCRYPTION_KEY is missing or invalid."""


def _get_fernet() -> Fernet:
    key = (getattr(settings, "COOKIE_ENCRYPTION_KEY", "") or "").strip()
    if not key or key == "CHANGE_ME":
        raise CryptoConfigError(
            "COOKIE_ENCRYPTION_KEY must be set to a valid Fernet key "
            '(generate with: python -c "from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())").'
        )
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise CryptoConfigError(f"Invalid COOKIE_ENCRYPTION_KEY: {exc}") from exc


def encrypt_auth_state(data: dict[str, Any]) -> bytes:
    """Serialize and encrypt a JSON-compatible auth state dictionary."""
    payload = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _get_fernet().encrypt(payload)


def decrypt_auth_state(blob: bytes | memoryview) -> dict[str, Any]:
    """Decrypt and deserialize an encrypted auth state blob."""
    if not blob:
        return {}
    raw = bytes(blob)
    try:
        plaintext = _get_fernet().decrypt(raw)
    except InvalidToken as exc:
        raise CryptoConfigError(
            "Could not decrypt stored target session (COOKIE_ENCRYPTION_KEY mismatch or corrupted data)."
        ) from exc
    return json.loads(plaintext.decode("utf-8"))
