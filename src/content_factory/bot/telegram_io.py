"""The only door to the Telegram Bot API (PLAN 5; docs/automation-inventory.md I1).

Everything that talks to a person goes through `bot/outbox.py`, which is the only caller of `send_message` and
`answer_callback`. The gateway and the sessions know this interface, never HTTP. Tests use `FakeTelegramIO`.
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # getFile limit of the hosted Bot API (PLAN 5.3; bigger files are T3.6)
MAX_TEXT = 4096                        # Telegram sendMessage limit
RECHECK_BYTES = 1024 * 1024            # a running download asks `allow()` again after every this many bytes
ALLOWED_UPDATES = ("message", "callback_query")  # what setWebhook must ask for; nothing else is ever handled


@dataclass(frozen=True)
class Button:
    text: str
    data: str  # callback_data, at most 64 bytes


class TelegramError(Exception):
    """Base class. Messages never carry the bot token."""


class Rejected(TelegramError):
    """Telegram answered `ok: false`: the call had no effect, so it is safe to know it failed."""

    def __init__(self, message: str, *, code: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class DownloadRejected(Rejected):
    """The file URL was refused after a successful getFile."""


def _retry_after(response: httpx.Response) -> float | None:
    if response.status_code != 429:
        return None
    header = response.headers.get("Retry-After", "")
    delay = int(header) if header.isascii() and header.isdigit() and len(header) <= 8 else None
    if response.request.method == "POST":  # getFile may include a longer delay in its Bot API error object.
        try:
            seconds = response.json()["parameters"]["retry_after"]
        except (ValueError, TypeError, KeyError):
            return delay
        if isinstance(seconds, (int, float)) and seconds > 0:
            return max(seconds, delay or 0)
    return delay


class FileTooLarge(Rejected):
    """The file is over the hosted Bot API limit. Permanent for this file."""


class Uncertain(TelegramError):
    """Timeout, reset, 5xx or an unreadable answer: the call may or may not have taken effect."""


class WindowClosed(TelegramError):
    """The caller's `allow()` said no (Shabbat window): the request was not made, or the stream was cut and its
    partial file removed. Nothing is wrong with the file; it is fetched again after the window."""


class TelegramIO(Protocol):
    def send_message(self, bot_id: str, chat_id: int, text: str,
                     buttons: Sequence[Sequence[Button]] = ()) -> int:
        """Send text, optionally with inline buttons. Returns the message_id."""

    def answer_callback(self, bot_id: str, callback_query_id: str, text: str = "") -> None: ...

    def download(self, bot_id: str, file_id: str, dest: Path, *, max_bytes: int = MAX_DOWNLOAD_BYTES,
                 allow: Callable[[], bool] | None = None) -> int:
        """Fetch a file into `dest` (written whole or not at all). Returns its size.

        `allow` is asked right before the file request and again every `RECHECK_BYTES` while it streams; False ends
        the download with `WindowClosed`. (`getFile`, the call before it, is covered by the caller's own check.)"""


class HttpTelegramIO:
    """Bot API over httpx. `tokens(bot_id)` returns the bot token; it is read per call and never stored or logged."""

    def __init__(self, client: httpx.Client, tokens: Callable[[str], str], *,
                 base_url: str = "https://api.telegram.org") -> None:
        self.client = client
        self.tokens = tokens
        self.base_url = base_url.rstrip("/")

    def _call(self, bot_id: str, method: str, payload: dict[str, Any]) -> Any:
        try:
            response = self.client.post(f"{self.base_url}/bot{self.tokens(bot_id)}/{method}", json=payload)
            # A rate-limiting proxy may not return a Bot API error object.
            if method == "getFile" and response.status_code == 429:
                raise Rejected("getFile: HTTP 429", code=429, retry_after=_retry_after(response))
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # The request URL holds the token: the exception text must not be carried along.
            raise Uncertain(f"{method}: {type(exc).__name__}") from None
        if not isinstance(data, dict) or "ok" not in data:
            raise Uncertain(f"{method}: unreadable answer (HTTP {response.status_code})")
        if data["ok"]:
            if "result" not in data:
                raise Uncertain(f"{method}: answer without result")
            return data["result"]
        if response.status_code >= 500:
            raise Uncertain(f"{method}: HTTP {response.status_code}")
        retry = data.get("parameters", {}).get("retry_after") if isinstance(data.get("parameters"), dict) else None
        if response.status_code == 429 and data["ok"] is False:
            retry = _retry_after(response)
        raise Rejected(f"{method}: {data.get('error_code', response.status_code)} {data.get('description', '')}"[:200],
                       code=data.get("error_code"), retry_after=retry if isinstance(retry, (int, float)) else None)

    def send_message(self, bot_id: str, chat_id: int, text: str,
                     buttons: Sequence[Sequence[Button]] = ()) -> int:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [
                [{"text": b.text, "callback_data": b.data} for b in row] for row in buttons]}
        result = self._call(bot_id, "sendMessage", payload)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise Uncertain("sendMessage: answer without message_id")
        return message_id

    def answer_callback(self, bot_id: str, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        self._call(bot_id, "answerCallbackQuery", payload)

    def download(self, bot_id: str, file_id: str, dest: Path, *, max_bytes: int = MAX_DOWNLOAD_BYTES,
                 allow: Callable[[], bool] | None = None) -> int:
        try:
            info = self._call(bot_id, "getFile", {"file_id": file_id})
        except Rejected as exc:
            if "too big" in str(exc).lower():
                raise FileTooLarge(str(exc), code=exc.code) from None
            raise
        path = info.get("file_path") if isinstance(info, dict) else None
        size = info.get("file_size") if isinstance(info, dict) else None
        if not isinstance(path, str):
            raise Uncertain("getFile: answer without file_path")
        if isinstance(size, int) and size > max_bytes:
            raise FileTooLarge(f"file is {size} bytes, limit {max_bytes}")
        part = dest.with_name(dest.name + ".part")
        dest.parent.mkdir(parents=True, exist_ok=True)
        written, next_check = 0, RECHECK_BYTES
        try:
            if allow is not None and not allow():
                raise WindowClosed("download: not allowed now")
            with self.client.stream("GET", f"{self.base_url}/file/bot{self.tokens(bot_id)}/{path}") as response:
                status = response.status_code
                if 400 <= status < 500 and status not in (408, 425):
                    # The error body or URL may contain the bot token. Keep only the status and retry delay.
                    raise DownloadRejected(f"download: HTTP {status}", code=status, retry_after=_retry_after(response))
                if status != 200:
                    raise Uncertain(f"download: HTTP {status}")
                with part.open("wb") as out:
                    for chunk in response.iter_bytes():
                        written += len(chunk)
                        if written > max_bytes:
                            raise FileTooLarge(f"file is over {max_bytes} bytes")
                        if allow is not None and written >= next_check:
                            next_check = written + RECHECK_BYTES
                            if not allow():
                                raise WindowClosed("download: cut at the end of the allowed time")
                        out.write(chunk)
            part.replace(dest)
        except httpx.HTTPError as exc:
            part.unlink(missing_ok=True)
            raise Uncertain(f"download: {type(exc).__name__}") from None
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        return written


@dataclass
class FakeTelegramIO:
    """Records every call, sends nothing. A test asserts silence with `assert not io.calls`."""
    files: dict[tuple[str, str], bytes] = field(default_factory=dict)  # (bot_id, file_id) -> content
    calls: list[tuple] = field(default_factory=list)                   # every call, in order, as (method, ...)
    sent: list[dict[str, Any]] = field(default_factory=list)           # messages that "reached" the chat
    answers: list[dict[str, Any]] = field(default_factory=list)
    failures: list[Exception] = field(default_factory=list)            # raised by the next calls, one per call
    next_message_id: int = 1000
    observe: Callable[[str], None] | None = None                      # hook run at the start of every call

    def _enter(self, *call: Any) -> None:
        self.calls.append(call)
        if self.observe:
            self.observe(call[0])
        if self.failures:
            raise self.failures.pop(0)

    def send_message(self, bot_id: str, chat_id: int, text: str,
                     buttons: Sequence[Sequence[Button]] = ()) -> int:
        self._enter("send_message", bot_id, chat_id, text)
        self.next_message_id += 1
        self.sent.append({"bot_id": bot_id, "chat_id": chat_id, "text": text,
                          "buttons": [[(b.text, b.data) for b in row] for row in buttons],
                          "message_id": self.next_message_id})
        return self.next_message_id

    def answer_callback(self, bot_id: str, callback_query_id: str, text: str = "") -> None:
        self._enter("answer_callback", bot_id, callback_query_id)
        self.answers.append({"bot_id": bot_id, "callback_query_id": callback_query_id, "text": text})

    def download(self, bot_id: str, file_id: str, dest: Path, *, max_bytes: int = MAX_DOWNLOAD_BYTES,
                 allow: Callable[[], bool] | None = None) -> int:  # one call, nothing to re-ask: `allow` is not used
        self._enter("download", bot_id, file_id)
        content = self.files.get((bot_id, file_id))
        if content is None:
            raise Rejected(f"no such file {file_id}", code=400)
        if len(content) > max_bytes:
            raise FileTooLarge(f"file is {len(content)} bytes, limit {max_bytes}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return len(content)
