"""Helpers shared by the config flow and the STT clients."""

from __future__ import annotations

import re
from typing import Any

# Whisper has no "nb" code; it only accepts the macrolanguage code "no".
_LANGUAGE_OVERRIDES = {"nb": "no"}

# These OpenAI models take a "languages" list instead of "language".
_LANGUAGE_LIST_MODELS = ("gpt-transcribe", "gpt-live-transcribe")

_MAX_REASON_LENGTH = 500

# The second form matches an unescaped "/" in the password, but not "host:port/"
# or an IPv6 address. An "@" in the path must stay: the server name is before it.
_URL_CREDENTIALS = re.compile(r"(?<=://)(?:[^/]*|[^/:@\[]*:(?!\d+/)[^\s@]*)@")


def normalize_api_url(api_url: str) -> str:
    """Strip whitespace and trailing slashes so endpoint paths can be appended."""
    return api_url.strip().rstrip("/")


def redact_url(text: str) -> str:
    """Remove user names and passwords from URLs so the text can be logged."""
    return _URL_CREDENTIALS.sub("", text)


def redact_key(text: str, api_key: str) -> str:
    """Remove the API key, which some servers repeat in their messages."""
    if not api_key:
        return text
    # Whole words only, so a placeholder key like "x" does not garble the text
    return re.sub(rf"(?<!\w){re.escape(api_key)}(?!\w)", "***", text)


def error_reason(payload: Any, api_key: str) -> str:
    """Extract a loggable reason from a server's error response."""
    reason = payload
    if isinstance(payload, dict):
        # OpenAI uses "error" and FastAPI "detail"; "error" can also be just a flag
        error = payload.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error
        parts = (error, payload.get("detail"), payload.get("message"))
        reason = ": ".join(str(p) for p in parts if p and p is not True) or payload
    return redact_key(str(reason).strip(), api_key)[:_MAX_REASON_LENGTH]


def convert_language_code(language: str, model: str) -> str:
    """Convert a BCP 47 code (en-US) to the code the model expects (en)."""
    code = language.split("-")[0]
    # These models tell Traditional and Simplified Chinese apart; Whisper cannot
    if code == "zh" and uses_language_list(model):
        return language.lower()
    return _LANGUAGE_OVERRIDES.get(code, code)


def uses_language_list(model: str) -> bool:
    """Return whether the model takes "languages" instead of "language"."""
    return model.startswith(_LANGUAGE_LIST_MODELS)
