"""Local speech service (TinyASR, deploy/stt) behind the media QA Transcriber protocol."""
from datetime import timedelta
import json
from pathlib import Path

import httpx

from ..media.qa import Lease, ProviderError, Transcript, _DeadlineFile, _MAX_ANSWER

VOICE_RUNTIME = timedelta(seconds=90)


class InvalidAudio(ProviderError):
    """The speech service received the file and cannot use it: no readable sound, or a language it does not know."""


class LocalSpeech:
    name = "tinyasr"

    def __init__(self, client: httpx.Client, base_url: str) -> None:
        self.client = client
        self.url = base_url.rstrip("/") + "/v1/audio/transcriptions"

    def transcribe(self, audio: Path, lease: Lease) -> Transcript:
        lease.gate()
        try:
            with audio.open("rb") as handle, self.client.stream(
                "POST", self.url, timeout=lease.timeout(VOICE_RUNTIME.total_seconds()),
                data={"response_format": "json"},  # no language: the service detects it
                files={"file": (audio.name, _DeadlineFile(handle, lease), "application/octet-stream")},
                follow_redirects=False,
            ) as response:
                if response.status_code != 400:  # 400 is a verdict on the sound, given below after the same checks
                    response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    lease.remaining()
                    body.extend(chunk)
                    if len(body) > _MAX_ANSWER:
                        raise ProviderError("tinyasr answer is too large")
                lease.remaining()
        except httpx.HTTPError as exc:
            raise ProviderError(f"tinyasr request failed: {type(exc).__name__}") from None
        if response.status_code == 400:
            raise InvalidAudio("tinyasr cannot use this audio")
        try:
            text = json.loads(body)["text"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("tinyasr answered without a transcript") from None
        if not isinstance(text, str):
            raise ProviderError("tinyasr transcript is not text")
        return Transcript(text.strip(), self.name)
