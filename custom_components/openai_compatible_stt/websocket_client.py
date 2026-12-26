"""WebSocket client for OpenAI STT."""

from __future__ import annotations

import asyncio
import audioop
import base64
from collections.abc import AsyncIterable
import logging
from typing import Final

from aiohttp import ClientError, ClientWebSocketResponse, WSMsgType

from homeassistant.components.stt import SpeechMetadata, SpeechResult, SpeechResultState

from .helpers import (
    convert_language_code,
    error_reason,
    normalize_api_url,
    redact_key,
    redact_url,
    uses_language_list,
)

_LOGGER = logging.getLogger(__name__)

# Maximum time to open the connection (in seconds)
CONNECT_TIMEOUT: Final = 30

# Maximum time to wait for the transcript once all audio is sent (in seconds)
WEBSOCKET_TIMEOUT: Final = 30

# The Realtime API only accepts 24 kHz PCM, while Home Assistant records at 16 kHz
REALTIME_SAMPLE_RATE: Final = 24000
SAMPLE_WIDTH: Final = 2

_TRANSCRIPTION_EVENT: Final = "conversation.item.input_audio_transcription"


class TranscriptionError(Exception):
    """The server did not return a transcript."""


def _convert_noise_reduction(noise_reduction: str | None) -> dict[str, str] | None:
    """Convert noise reduction value from config to API format.

    Config uses "none" string, but API expects null or an object with a valid type.
    """
    if noise_reduction in (None, "none"):
        return None
    return {"type": noise_reduction}


class OpenAIWebSocketClient:
    """WebSocket client for OpenAI STT API."""

    def __init__(
        self,
        client,
        api_key: str,
        api_url: str,
        model: str,
        prompt: str,
        noise_reduction: str | None,
    ) -> None:
        """Initialize the WebSocket client."""
        self.client = client
        self.api_key = api_key
        self.api_url = normalize_api_url(api_url)
        self.model = model
        self.prompt = prompt
        self.noise_reduction = noise_reduction

    async def _send_audio_stream(
        self,
        ws: ClientWebSocketResponse,
        metadata: SpeechMetadata,
        stream: AsyncIterable[bytes],
    ) -> bool:
        """Resample audio chunks, send them to the server and commit the buffer.

        Return whether there was any audio; the server rejects an empty buffer.
        """
        frame_size = SAMPLE_WIDTH * metadata.channel
        pending = b""
        state = None
        has_audio = False

        async for chunk in stream:
            if not chunk:
                break
            # Chunks can end in the middle of a sample, so carry the rest over
            pending += chunk
            usable = len(pending) - len(pending) % frame_size
            if not usable:
                continue
            audio, state = audioop.ratecv(
                pending[:usable],
                SAMPLE_WIDTH,
                metadata.channel,
                metadata.sample_rate,
                REALTIME_SAMPLE_RATE,
                state,
            )
            pending = pending[usable:]
            has_audio = True
            await ws.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(audio).decode("ascii"),
                }
            )

        if not has_audio:
            _LOGGER.debug("No audio received, skipping the commit")
            return False

        _LOGGER.debug("Audio sent, committing buffer")
        await ws.send_json({"type": "input_audio_buffer.commit"})
        return True

    async def _receive_transcription(self, ws: ClientWebSocketResponse) -> str:
        """Wait for the final transcript, raising if the server reports a failure."""
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                raise TranscriptionError(f"WebSocket error: {ws.exception()}")
            if msg.type != WSMsgType.TEXT:
                continue

            data = msg.json()
            _LOGGER.debug("Received response: %s", redact_key(str(data), self.api_key))

            event = data.get("type")
            if event == f"{_TRANSCRIPTION_EVENT}.completed":
                return data.get("transcript") or ""
            if event in ("error", f"{_TRANSCRIPTION_EVENT}.failed"):
                raise TranscriptionError(error_reason(data, self.api_key))

        raise TranscriptionError(
            f"Connection closed (code {ws.close_code}) before a transcript was received"
        )

    def _create_session_config(self, language: str) -> dict:
        """Create configuration for the transcription session."""
        code = convert_language_code(language, self.model)
        transcription: dict = {"model": self.model}
        if uses_language_list(self.model):
            transcription["languages"] = [code]
        else:
            transcription["language"] = code
        # Some models reject the prompt field, so only send it when it is set
        if self.prompt:
            transcription["prompt"] = self.prompt

        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": REALTIME_SAMPLE_RATE},
                        "transcription": transcription,
                        "noise_reduction": _convert_noise_reduction(
                            self.noise_reduction
                        ),
                        # Home Assistant detects the end of speech. Server VAD would
                        # split the utterance and return only its first segment.
                        "turn_detection": None,
                    }
                },
            },
        }

    async def _transcribe(
        self,
        ws: ClientWebSocketResponse,
        metadata: SpeechMetadata,
        stream: AsyncIterable[bytes],
    ) -> str:
        """Send audio while listening for server errors, then return the transcript."""
        send_task = asyncio.create_task(self._send_audio_stream(ws, metadata, stream))
        recv_task = asyncio.create_task(self._receive_transcription(ws))
        try:
            await asyncio.wait(
                (send_task, recv_task), return_when=asyncio.FIRST_COMPLETED
            )
            # The receiver only finishes first on failure; its error is the root cause
            if not recv_task.done() and not await send_task:
                return ""
            async with asyncio.timeout(WEBSOCKET_TIMEOUT):
                return await recv_task
        finally:
            send_task.cancel()
            recv_task.cancel()
            await asyncio.gather(send_task, recv_task, return_exceptions=True)

    async def async_process_audio_stream(
        self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> SpeechResult:
        """Process audio stream via WebSocket to OpenAI Realtime API."""

        uri = f"{self.api_url}/realtime?intent=transcription"
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            _LOGGER.debug("Opening WebSocket connection to %s", redact_url(uri))
            async with (
                asyncio.timeout(CONNECT_TIMEOUT) as connect_timeout,
                self.client.ws_connect(uri, headers=headers, heartbeat=30) as ws,
            ):
                # Connected; the length of the speech must not count
                connect_timeout.reschedule(None)
                config = self._create_session_config(metadata.language)
                _LOGGER.debug("Sending configuration: %s", config)
                await ws.send_json(config)
                final_text = (await self._transcribe(ws, metadata, stream)).strip()
        except TranscriptionError as err:
            _LOGGER.error("Realtime transcription failed: %s", err)
            return SpeechResult("", SpeechResultState.ERROR)
        except TimeoutError:
            _LOGGER.error("No response in time from %s", redact_url(uri))
            return SpeechResult("", SpeechResultState.ERROR)
        except ClientError as err:
            _LOGGER.error("WebSocket connection error: %s", redact_url(str(err)))
            return SpeechResult("", SpeechResultState.ERROR)
        except Exception:
            _LOGGER.exception("Unexpected error in WebSocket communication")
            return SpeechResult("", SpeechResultState.ERROR)

        if not final_text:
            _LOGGER.warning("WebSocket transcription resulted in empty text")
        return SpeechResult(final_text, SpeechResultState.SUCCESS)
