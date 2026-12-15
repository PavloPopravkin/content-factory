"""Local whisper.cpp implementation of the media QA Transcriber protocol."""
from datetime import timedelta
import json
from pathlib import Path

import httpx

from ..media.qa import Lease, ProviderError, Transcript, _DeadlineFile, _MAX_ANSWER

VOICE_RUNTIME = timedelta(seconds=90)


class InvalidAudio(ProviderError):
    """Whisper received the file and could not decode it."""


class LocalWhisper:
    name = "whisper.cpp"

    def __init__(self, client: httpx.Client, base_url: str) -> None:
        self.client = client
        self.url = base_url.rstrip("/") + "/inference"

    def transcribe(self, audio: Path, lease: Lease) -> Transcript:
        lease.gate()
        try:
            with audio.open("rb") as handle, self.client.stream(
                "POST", self.url, timeout=lease.timeout(VOICE_RUNTIME.total_seconds()),
                data={"response_format": "json", "language": "auto", "temperature": "0"},
                files={"file": (audio.name, _DeadlineFile(handle, lease), "application/octet-stream")},
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    lease.remaining()
                    body.extend(chunk)
                    if len(body) > _MAX_ANSWER:
                        raise ProviderError("whisper.cpp answer is too large")
                lease.remaining()
        except httpx.HTTPError as exc:
            raise ProviderError(f"whisper.cpp request failed: {type(exc).__name__}") from None
        try:
            payload = json.loads(body)
            if isinstance(payload, dict) and payload.get("error") in (
                "FFmpeg conversion failed.", "failed to read WAV file", "failed to read audio data",
            ):
                raise InvalidAudio("whisper.cpp could not decode the audio")
            text = payload["text"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("whisper.cpp answered without a transcript") from None
        if not isinstance(text, str):
            raise ProviderError("whisper.cpp transcript is not text")
        return Transcript(text.strip(), self.name)
