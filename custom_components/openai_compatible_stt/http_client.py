"""HTTP client for OpenAI STT."""

from __future__ import annotations

from collections.abc import AsyncIterable
import io
import json
import logging
import time
from typing import Final
import wave

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientResponseError,
    ClientTimeout,
    FormData,
)

from homeassistant.components.stt import (
    AudioFormats,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
)

from .helpers import (
    convert_language_code,
    error_reason,
    normalize_api_url,
    redact_url,
    uses_language_list,
)

_LOGGER = logging.getLogger(__name__)

# Covers on-device servers that load the model on the first request (in seconds)
HTTP_TIMEOUT: Final = 60


class OpenAIHTTPClient:
    """HTTP client for OpenAI STT API."""

    def __init__(
        self,
        client,
        api_key: str,
        api_url: str,
        model: str,
        prompt: str,
        temperature: float,
    ) -> None:
        """Initialize the HTTP client."""
        self.client = client
        self.api_key = api_key
        self.api_url = normalize_api_url(api_url)
        self.model = model
        self.prompt = prompt
        self.temperature = temperature

    async def _collect_audio_data(self, stream: AsyncIterable[bytes]) -> bytes:
        """Collect all audio data from the stream."""
        audio_data = b"".join([chunk async for chunk in stream])
        _LOGGER.debug("Audio data size: %d bytes", len(audio_data))
        return audio_data

    def _convert_to_wav(self, metadata: SpeechMetadata, audio_data: bytes) -> bytes:
        """Convert raw audio data to WAV format."""
        wav_stream = io.BytesIO()
        with wave.open(wav_stream, "wb") as wf:
            wf.setnchannels(metadata.channel)
            wf.setsampwidth(metadata.bit_rate // 8)
            wf.setframerate(metadata.sample_rate)
            wf.writeframes(audio_data)
        return wav_stream.getvalue()

    def _prepare_request_data(
        self, metadata: SpeechMetadata, audio_data: bytes
    ) -> tuple[dict, FormData]:
        """Prepare headers and form data for the API request."""
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        openai_language = convert_language_code(metadata.language, self.model)

        form = FormData()
        if metadata.format == AudioFormats.OGG:
            # Already a complete container, unlike the raw PCM sent as "wav"
            form.add_field(
                "file",
                audio_data,
                filename="whisper_audio.ogg",
                content_type="audio/ogg",
            )
        else:
            form.add_field(
                "file",
                self._convert_to_wav(metadata, audio_data),
                filename="whisper_audio.wav",
                content_type="audio/wav",
            )
        form.add_field("model", self.model)
        if uses_language_list(self.model):
            form.add_field("languages[]", openai_language)
        else:
            form.add_field("language", openai_language)
        # Some models reject the prompt field, so only send it when it is set
        if self.prompt:
            form.add_field("prompt", self.prompt)
        # OpenAI does not document temperature for the "languages" models, so do not
        # send them the default
        if self.temperature or not uses_language_list(self.model):
            form.add_field("temperature", str(self.temperature))
        form.add_field("response_format", "json")

        _LOGGER.debug(
            "Preparing request to API with parameters: model=%s, language=%s (converted to %s), prompt=%s, temperature=%s",
            self.model,
            metadata.language,
            openai_language,
            self.prompt,
            self.temperature,
        )

        return headers, form

    async def _read_reason(self, response: ClientResponse) -> str:
        """Return the reason from an error body, which is not always JSON."""
        try:
            body = await response.text(errors="replace")
        except (ClientError, TimeoutError):
            body = ""
        try:
            reason = error_reason(json.loads(body), self.api_key)
        except json.JSONDecodeError:
            reason = error_reason(body, self.api_key)
        return reason or response.reason or "no details"

    async def _send_request(
        self,
        url: str,
        headers: dict,
        form: FormData,
    ) -> SpeechResult:
        """Send HTTP request to the API and process the response."""
        try:
            start_time = time.perf_counter()

            async with self.client.post(
                url,
                headers=headers,
                # aiohttp before 3.12 cannot send a FormData again after a redirect
                data=form(),
                timeout=ClientTimeout(total=HTTP_TIMEOUT),
            ) as response:
                # A 301 or 302 redirect turns the POST into a GET without the audio
                failed = response.method != "POST" or response.status >= 400
                # A redirect to another server also drops the API key
                if failed and response.history:
                    _LOGGER.error(
                        "%s redirects to %s. Set the API URL to the final address",
                        redact_url(url),
                        redact_url(str(response.url.with_query(None))),
                    )
                if response.status >= 400:
                    _LOGGER.error(
                        "HTTP %d from %s: %s",
                        response.status,
                        redact_url(url),
                        await self._read_reason(response),
                    )
                if failed:
                    return SpeechResult("", SpeechResultState.ERROR)
                result = await response.json()
            _LOGGER.debug("API response: %s", result)

            duration = time.perf_counter() - start_time
            _LOGGER.debug("Transcription duration: %.2f seconds", duration)

            if not isinstance(result, dict) or "text" not in result:
                _LOGGER.error(
                    "Response from %s has no transcript: %s",
                    redact_url(url),
                    error_reason(result, self.api_key),
                )
                return SpeechResult("", SpeechResultState.ERROR)

            final_text = (result["text"] or "").strip()

            _LOGGER.debug("Transcription result: %s", final_text)

            if not final_text:
                _LOGGER.warning("HTTP transcription resulted in empty text")
                return SpeechResult("", SpeechResultState.SUCCESS)

            return SpeechResult(final_text, SpeechResultState.SUCCESS)

        except ClientError as err:
            if isinstance(err, ClientResponseError):
                error_msg = f"HTTP {err.status}"
                if err.message:
                    error_msg += f": {err.message}"
                _LOGGER.error("%s - %s", error_msg, redact_url(url))
            else:
                _LOGGER.error("HTTP error: %s", redact_url(str(err)))
            return SpeechResult("", SpeechResultState.ERROR)
        except TimeoutError:
            _LOGGER.error(
                "No response from %s within %d seconds", redact_url(url), HTTP_TIMEOUT
            )
            return SpeechResult("", SpeechResultState.ERROR)
        except json.JSONDecodeError as err:
            _LOGGER.error("Invalid JSON from %s: %s", redact_url(url), err)
            return SpeechResult("", SpeechResultState.ERROR)
        except Exception:
            _LOGGER.exception("Error sending audio")
            return SpeechResult("", SpeechResultState.ERROR)

    async def async_process_audio_stream(
        self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> SpeechResult:
        """Process audio stream via HTTP POST to OpenAI Transcription API."""

        audio_data = await self._collect_audio_data(stream)
        if not audio_data:
            _LOGGER.debug("No audio received, skipping the request")
            return SpeechResult("", SpeechResultState.SUCCESS)

        headers, form = self._prepare_request_data(metadata, audio_data)

        # Send request and get response
        url = f"{self.api_url}/audio/transcriptions"
        _LOGGER.debug("Sending request to API: %s", redact_url(url))

        return await self._send_request(url, headers, form)
