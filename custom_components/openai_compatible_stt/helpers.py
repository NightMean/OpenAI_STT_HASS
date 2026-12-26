"""Helpers shared by the config flow and the STT clients."""

from __future__ import annotations

import re
from typing import Any

# Whisper has no "nb" code; it only accepts the macrolanguage code "no".
_LANGUAGE_OVERRIDES = {"nb": "no"}

# These OpenAI models reject "language" and take a "languages" list instead.
_LANGUAGE_LIST_MODELS = ("gpt-transcribe", "gpt-live-transcribe")

_MAX_REASON_LENGTH = 500


def normalize_api_url(api_url: str) -> str:
    """Strip whitespace and trailing slashes so endpoint paths can be appended."""
    return api_url.strip().rstrip("/")


def redact_url(url: str) -> str:
    """Remove a user name and password from a URL so it can be logged."""
    return re.sub(r"(?<=://)[^/]*@", "", url)


def error_reason(payload: Any, api_key: str) -> str:
    """Extract a loggable reason from a server's error response."""
    reason = payload
    if isinstance(payload, dict):
        # OpenAI uses "error"; FastAPI servers use "detail"
        reason = (
            payload.get("error") or payload.get("detail") or payload.get("message")
        ) or payload
        if isinstance(reason, dict):
            reason = reason.get("message") or reason
    text = str(reason).strip()
    # Some servers repeat the rejected key in the message
    if api_key:
        text = text.replace(api_key, "***")
    return text[:_MAX_REASON_LENGTH]


def convert_language_code(language: str) -> str:
    """Convert a BCP 47 code (en-US) to the ISO 639-1 code OpenAI expects (en)."""
    code = language.split("-")[0]
    return _LANGUAGE_OVERRIDES.get(code, code)


def uses_language_list(model: str) -> bool:
    """Return whether the model takes "languages" instead of "language"."""
    return model.startswith(_LANGUAGE_LIST_MODELS)
