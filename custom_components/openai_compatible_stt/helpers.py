"""Helpers shared by the config flow and the STT clients."""

from __future__ import annotations

# Whisper has no "nb" code; it only accepts the macrolanguage code "no".
_LANGUAGE_OVERRIDES = {"nb": "no"}

# These OpenAI models reject "language" and take a "languages" list instead.
_LANGUAGE_LIST_MODELS = ("gpt-transcribe", "gpt-live-transcribe")


def normalize_api_url(api_url: str) -> str:
    """Strip whitespace and trailing slashes so endpoint paths can be appended."""
    return api_url.strip().rstrip("/")


def convert_language_code(language: str) -> str:
    """Convert a BCP 47 code (en-US) to the ISO 639-1 code OpenAI expects (en)."""
    code = language.split("-")[0]
    return _LANGUAGE_OVERRIDES.get(code, code)


def uses_language_list(model: str) -> bool:
    """Return whether the model takes "languages" instead of "language"."""
    return model.startswith(_LANGUAGE_LIST_MODELS)
