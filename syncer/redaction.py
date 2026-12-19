"""Redaction helpers to keep credentials, tokens, and cookies out of logs and DB excerpts."""
from __future__ import annotations

import re

_SENSITIVE_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9\-._~+/=]+"),
    re.compile(r"(?i)((?:cookie|set-cookie)\s*[:=]\s*)[^\r\n]+"),
    re.compile(r"(?i)(csrfmiddlewaretoken['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9\-_]+"),
    re.compile(r"(?i)(password['\"]?\s*[:=]\s*['\"]?)[^&'\"\s,}]+"),
    re.compile(r"(?i)(accessToken['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9\-._~+/=]+"),
    re.compile(r"(?i)(refreshToken['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9\-._~+/=]+"),
    re.compile(r"\beyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b"),
]


def redact_text(text: str, *, extra_secrets: tuple[str, ...] = (), max_len: int = 800) -> str:
    """Redact tokens, cookies, CSRF values, and passwords from a text excerpt."""
    if not text:
        return ""
    cleaned = text
    for secret in extra_secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for idx, pattern in enumerate(_SENSITIVE_PATTERNS):
        if idx == len(_SENSITIVE_PATTERNS) - 1:
            cleaned = pattern.sub("[REDACTED_JWT]", cleaned)
        else:
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "...[truncated]"
    return cleaned
