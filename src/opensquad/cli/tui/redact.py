"""Redact secrets from dict/list structures before display."""

from __future__ import annotations

import re
from typing import Any

_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "secret",
        "token",
        "password",
        "access_token",
        "refresh_token",
        "authorization",
        "auth_token",
    }
)


def mask_key(key: str) -> str:
    if not key or len(key) < 8:
        return "***"
    return key[:4] + "…" + key[-4:]


def redact_secrets(obj: Any) -> Any:
    """Deep-copy-ish redact of secret fields for JSON display."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in _SECRET_KEYS or lk.endswith("_api_key") or lk.endswith("_secret"):
                out[k] = mask_key(str(v or ""))
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, list):
        return [redact_secrets(x) for x in obj]
    return obj


# Remove terminal controls and common credentials from tool metadata/results.
# Apply before truncation so a secret cannot straddle the preview boundary.
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_CREDENTIAL = re.compile(
    r"""(?ix)(?<![\w-])((?:--)?(?:[\w-]*[_-])?(?:api[_-]?key|token|password|passwd|secret|"""
    r"""authorization|cookie|set-cookie|access[_-]?key|private[_-]?key)["']?(?:\s*[:=]\s*|\s+))"""
    r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|(?:bearer\s+|basic\s+)?[^\s,;&}\]]+)"""
)
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[a-z0-9+/_.=-]{6,}")
_URL_AUTH = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]*@")
_API_TOKEN = re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9_]{12,})")


def redact_tool_text(text: str) -> str:
    text = _CONTROL.sub("", text)
    text = _CREDENTIAL.sub(r"\1***", text)
    text = _BEARER.sub(r"\1 ***", text)
    text = _URL_AUTH.sub(r"\1***@", text)
    return _API_TOKEN.sub("***", text)
