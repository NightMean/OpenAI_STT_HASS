"""Config flow for OpenAI STT integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import selector
import aiohttp

from .const import (
    CONF_API_URL,
    CONF_MODEL,
    CONF_PROMPT,
    CONF_TEMPERATURE,
    CONF_REALTIME,
    CONF_NOISE_REDUCTION,
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    DEFAULT_PROMPT,
    DEFAULT_TEMPERATURE,
    DEFAULT_REALTIME,
    DEFAULT_NOISE_REDUCTION,
    DOMAIN,
)
from .helpers import normalize_api_url, redact_url

_LOGGER = logging.getLogger(__name__)

# Preselected in this order when the server offers them. OpenAI shuts down
# whisper-1 on 2027-02-26, but self-hosted servers keep using that name.
PREFERRED_MODELS = ("gpt-transcribe", DEFAULT_MODEL)


def _default_model(models: list[str]) -> str:
    """Return the model to preselect; the list can include chat and voice models."""
    for name in PREFERRED_MODELS:
        if name in models:
            return name
    return next(
        (m for m in models if "whisper" in m.lower() or "transcri" in m.lower()),
        models[0],
    )


def _breaks_transcription(response: aiohttp.ClientResponse, api_key: str) -> bool:
    """Return whether a redirect would make every transcription request fail."""
    other_server = any(
        item.url.origin() != response.url.origin() for item in response.history
    )
    if other_server and api_key:
        # aiohttp removes the API key when a redirect leads to another server
        return True
    if (
        response.history
        and not other_server
        and response.history[0].url.path.rstrip("/") == response.url.path.rstrip("/")
    ):
        # Only a "/" was added to /models, which does not affect transcription
        return False
    # These turn the POST into a GET without audio
    return any(item.status in (301, 302, 303) for item in response.history)


async def validate_connection(hass: HomeAssistant, api_key: str, api_url: str) -> dict[str, str]:
    """Validate the connection by making a test request."""
    session = async_get_clientsession(hass)

    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with session.get(
            f"{normalize_api_url(api_url)}/models",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if _breaks_transcription(response, api_key):
                return {"error": "redirected"}
            if response.status == 401:
                return {"error": "invalid_auth"}
            if response.status >= 500:
                return {"error": "cannot_connect"}

            return {"title": "OpenAI STT"}
    except (aiohttp.ClientError, TimeoutError):
        return {"error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Unexpected exception: %s", err)
        return {"error": "unknown"}


def _parse_models(data: Any) -> list[str]:
    """Return the unique, valid model ids from a /models response."""
    # OpenAI format: {"data": [{"id": "model-name", ...}, ...]}
    if isinstance(data, dict):
        data = data.get("data")
    # Some servers return a flat list: ["model-1", "model-2"]
    if not isinstance(data, list):
        return []
    ids = (item.get("id") if isinstance(item, dict) else item for item in data)
    # The dropdown only accepts strings
    return sorted({model for model in ids if isinstance(model, str) and model})


async def fetch_models(hass: HomeAssistant, api_key: str, api_url: str) -> list[str]:
    """Fetch available models from the server's /models endpoint."""
    session = async_get_clientsession(hass)

    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with session.get(
            f"{normalize_api_url(api_url)}/models",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                return []

            return _parse_models(await response.json())
    except Exception:
        _LOGGER.debug("Failed to fetch models from %s/models", redact_url(api_url))
        return []


class OpenAISTTConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OpenAI STT."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._api_key: str = ""
        self._api_url: str = DEFAULT_API_URL
        self._name: str = "OpenAI STT"
        self._available_models: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step — connection details."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._api_key = user_input.get(CONF_API_KEY, "").strip()
            self._api_url = normalize_api_url(
                user_input.get(CONF_API_URL, DEFAULT_API_URL)
            )
            self._name = user_input.get("name", "OpenAI STT")

            result = await validate_connection(self.hass, self._api_key, self._api_url)

            if "error" in result:
                errors["base"] = result["error"]
            else:
                self._available_models = await fetch_models(
                    self.hass, self._api_key, self._api_url
                )
                return await self.async_step_model()

        data_schema = vol.Schema(
            {
                vol.Optional(CONF_API_KEY, default=""): str,
                vol.Optional(CONF_API_URL, default=DEFAULT_API_URL): str,
                vol.Optional("name", default="OpenAI STT"): str,
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(data_schema, user_input),
            errors=errors,
        )

    async def async_step_model(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the model selection step."""
        if user_input is not None:
            model = user_input.get(CONF_MODEL, DEFAULT_MODEL).strip()

            return self.async_create_entry(
                title=self._name,
                data={
                    CONF_API_KEY: self._api_key,
                    CONF_API_URL: self._api_url,
                },
                options={
                    CONF_MODEL: model,
                    CONF_PROMPT: DEFAULT_PROMPT,
                    CONF_TEMPERATURE: DEFAULT_TEMPERATURE,
                    CONF_REALTIME: DEFAULT_REALTIME,
                    CONF_NOISE_REDUCTION: DEFAULT_NOISE_REDUCTION,
                },
            )

        errors: dict[str, str] = {}
        if self._available_models:
            default_model = _default_model(self._available_models)
            data_schema = vol.Schema(
                {
                    vol.Required(CONF_MODEL, default=default_model): selector({
                        "select": {
                            "options": [
                                {"label": m, "value": m}
                                for m in self._available_models
                            ],
                            "mode": "dropdown",
                            "custom_value": True,
                        }
                    }),
                }
            )
        else:
            # Only a warning: some servers do not have a /models endpoint
            errors["base"] = "no_models"
            data_schema = vol.Schema(
                {
                    vol.Required(CONF_MODEL, default=DEFAULT_MODEL): str,
                }
            )

        return self.async_show_form(
            step_id="model",
            data_schema=data_schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OpenAISTTOptionsFlow:
        """Get the options flow for this handler."""
        return OpenAISTTOptionsFlow()


class OpenAISTTOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for OpenAI STT."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        # OptionsFlow.config_entry does not exist before Home Assistant 2024.11
        entry = self.hass.config_entries.async_get_entry(self.handler)

        if user_input is not None:
            title = user_input.pop("friendly_name", entry.title)
            if CONF_MODEL in user_input:
                user_input[CONF_MODEL] = user_input[CONF_MODEL].strip()
            # Update both at once so the entry reloads only once
            self.hass.config_entries.async_update_entry(
                entry, title=title, options=user_input
            )
            return self.async_create_entry(title="", data=user_input)

        options = entry.options
        config_data = entry.data

        # Try to fetch models for the dropdown
        available_models = await fetch_models(
            self.hass,
            config_data.get(CONF_API_KEY, ""),
            config_data.get(CONF_API_URL, DEFAULT_API_URL),
        )

        current_model = options.get(CONF_MODEL, DEFAULT_MODEL)

        if available_models:
            # Ensure current model is in the list even if server no longer reports it
            if current_model and current_model not in available_models:
                available_models = [current_model] + available_models

            model_selector = selector({
                "select": {
                    "options": [
                        {"label": m, "value": m}
                        for m in available_models
                    ],
                    "mode": "dropdown",
                    "custom_value": True,
                }
            })
        else:
            model_selector = selector({
                "text": {
                    "type": "text",
                }
            })

        data_schema = vol.Schema(
            {
                vol.Optional(
                    "friendly_name",
                    default=entry.title,
                ): selector({
                    "text": {
                        "type": "text",
                    }
                }),
                vol.Optional(
                    CONF_MODEL,
                    default=current_model,
                ): model_selector,
                vol.Optional(
                    CONF_PROMPT,
                    # A default would restore the old prompt when the user clears it
                    description={
                        "suggested_value": options.get(CONF_PROMPT, DEFAULT_PROMPT)
                    },
                ): selector({
                    "text": {
                        "multiline": True,
                        "type": "text",
                    }
                }),
                vol.Optional(
                    CONF_TEMPERATURE,
                    default=options.get(CONF_TEMPERATURE, DEFAULT_TEMPERATURE),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1.0)),
                vol.Optional(
                    CONF_REALTIME,
                    default=options.get(CONF_REALTIME, DEFAULT_REALTIME),
                ): bool,
                vol.Optional(
                    CONF_NOISE_REDUCTION,
                    default=options.get(CONF_NOISE_REDUCTION, DEFAULT_NOISE_REDUCTION),
                ): selector({
                    "select": {
                        "options": [
                            {"label": "None", "value": "none"},
                            {"label": "Near Field", "value": "near_field"},
                            {"label": "Far Field", "value": "far_field"},
                        ],
                        "mode": "dropdown",
                    }
                }),
            }
        )

        return self.async_show_form(step_id="init", data_schema=data_schema)
