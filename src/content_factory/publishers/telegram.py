from contextlib import ExitStack
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from typing import Any

import httpx

from ..config import Channel
from ..models import Asset, Delivery, Part, Result, Slot, State
from .base import (REQUEST_TIMEOUT, HttpPublisher, PublishRejected, UnknownResult, media_file, validate_context,
                   video_metadata)

UPLOAD_TIMEOUT = 300.0  # seconds; Telegram answers after it has processed the file
DOWNLOAD_TIMEOUT = 120.0  # seconds for all files of one post
# Telegram answered 400 because it could not take a file by its URL: nothing was posted, and an upload may still pass.
URL_REFUSED = re.compile(r"(?:provider HTTP|Telegram error) 400: .*(?:failed to get HTTP URL content"
                         r"|wrong file identifier/HTTP URL specified|wrong type of the web page content"
                         r"|WEBPAGE_[A-Z_]+|EXTERNAL_URL_INVALID)", re.IGNORECASE | re.DOTALL)
UPLOAD_LIMIT = {"photo": 10 * 1024 ** 2, "video": 50 * 1024 ** 2}  # bytes, Bot API multipart
POST_BYTES = 50 * 1024 ** 2  # all uploaded files of one post
ALBUM_ITEMS = 10  # files in one post, sendMediaGroup
TEXT_LIMIT, TEXT_PARTS = 4096, 4  # characters in one message, messages in one post
UPLOAD_SPEED = 2_000_000 / 8  # bytes per second, the slowest link a send is planned for
# Seconds of the longest allowed send: the refused URL, the download, the bytes, Telegram's answer, the text messages.
# The limits of the tick unit and of the watchdog stand on it (tests/test_yourhelp_units.py).
WORST_SEND_S = math.ceil(REQUEST_TIMEOUT + DOWNLOAD_TIMEOUT + POST_BYTES / UPLOAD_SPEED + UPLOAD_TIMEOUT
                         + TEXT_PARTS * REQUEST_TIMEOUT)
SUFFIXES = {"photo": (".jpg", ".jpeg", ".png", ".webp"), "video": (".mp4", ".mov", ".m4v")}  # the first is the default


def _is_url(asset: Asset) -> bool:
    return asset.source.startswith(("http://", "https://"))


def _kind(asset: Asset) -> str:
    return "video" if asset.kind == "video" else "photo"


def _check_files(media: list[Asset]) -> None:
    """The local files exist and fit the limits, one by one and together. A URL has no size until it is downloaded."""
    total = 0
    for asset in media:
        if _is_url(asset):
            continue
        path, limit = Path(asset.source), UPLOAD_LIMIT[_kind(asset)]
        if not path.is_file():
            raise PublishRejected("Telegram media file does not exist")
        size = path.stat().st_size
        if size > limit:
            raise PublishRejected(f"Telegram {_kind(asset)} is over {limit // 1024 ** 2} MB")
        total += size
    if total > POST_BYTES:
        raise PublishRejected(f"Telegram files of one post are together over {POST_BYTES // 1024 ** 2} MB")


class UrlRefused(PublishRejected):
    """Telegram could not take a file by its URL. Nothing was posted."""


class TelegramPublisher(HttpPublisher):
    def __init__(self, client: httpx.Client, token: str, chat_id: str, *, base_url: str = "https://api.telegram.org", **kwargs: Any) -> None:
        super().__init__(client, **kwargs)
        self.secrets = (token,)
        self.base = f"{base_url.rstrip('/')}/bot{token}"
        self.chat_id = chat_id

    def rejected(self, what: str, why: object) -> PublishRejected:
        # Our words instead of Telegram's: it can quote the URL in any shape, and no mask knows them all.
        if URL_REFUSED.match(f"{what}: {why}"):
            return UrlRefused(f"{what}: Telegram could not take the file by its URL")
        return super().rejected(what, why)

    def _call(self, method: str, **kwargs: Any) -> Any:
        data = self.request("POST", f"{self.base}/{method}", **kwargs)
        if not isinstance(data, dict) or "ok" not in data:
            raise UnknownResult("Telegram response missing ok")
        if not data["ok"]:
            code = data.get("error_code")
            raise self.rejected(f"Telegram error {code if type(code) is int else 'unknown'}", data.get("description"))
        if "result" not in data:
            raise UnknownResult("Telegram response missing result")
        return data["result"]

    def _messages(self, delivery: Delivery, result: Any, kind: str) -> list[Part]:
        messages = result if isinstance(result, list) else [result]
        returned = [m.get("message_id") for m in messages if isinstance(m, dict)]
        parts = [self.part(delivery, kind, mid) for mid in returned if type(mid) is int and mid > 0]
        if parts:
            ids = delivery.external_ids.get("message_ids", []) + [p.external_id for p in parts]
            self.save(delivery, ids={"chat_id": self.chat_id, "message_ids": ids}, parts=parts)
        if not messages or len(parts) != len(messages):
            raise UnknownResult("Telegram response missing message_id or containing an invalid message_id")
        return parts

    def _send_media(self, stack: ExitStack, media: list[Asset], caption: str) -> Any:
        attachments = {}
        items = []
        for i, asset in enumerate(media):
            source = asset.source
            if not _is_url(asset):
                name = f"media{i}"
                attachments[name] = media_file(stack, asset)
                source = f"attach://{name}"
            item = {"type": _kind(asset), "media": source}
            if asset.kind == "video":
                item.update(video_metadata(asset))
                item["supports_streaming"] = True
            if i == 0 and caption:
                item["caption"] = caption
            items.append(item)
        if len(items) > 1:
            method = "sendMediaGroup"
            payload = {"chat_id": self.chat_id, "media": items}
        else:
            item = items[0].copy()
            kind = item.pop("type")
            source = item.pop("media")
            method = "sendVideo" if kind == "video" else "sendPhoto"
            payload = {"chat_id": self.chat_id, kind: source, **item}
            if attachments:
                attachments = {kind: attachments["media0"]}
                del payload[kind]
        if attachments:
            data = {k: json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v) for k, v in payload.items()}
            return self._call(method, data=data, files=attachments, timeout=UPLOAD_TIMEOUT)
        return self._call(method, json=payload)

    def _downloaded(self, stack: ExitStack, media: list[Asset]) -> list[Asset]:
        """The same media with every URL fetched into a temporary directory that `stack` removes."""
        folder = Path(stack.enter_context(TemporaryDirectory(prefix="cf-telegram-")))
        deadline = time.monotonic() + DOWNLOAD_TIMEOUT
        local = list(media)
        for i, asset in enumerate(media):
            if _is_url(asset):
                kind = _kind(asset)
                suffix = Path(httpx.URL(asset.source).path).suffix.lower()
                path = folder / f"media{i}{suffix if suffix in SUFFIXES[kind] else SUFFIXES[kind][0]}"
                self.download(asset.source, path, limit=UPLOAD_LIMIT[kind], deadline=deadline)
                local[i] = asset.model_copy(update={"source": str(path)})
                _check_files(local)  # this size is known only now
        return local

    def preflight(self, slot: Slot, channel: Channel, media: list[Asset]) -> None:
        if len(media) > ALBUM_ITEMS:
            raise PublishRejected(f"Telegram album requires 2-{ALBUM_ITEMS} items")
        caption = slot.for_channel(channel.id).caption
        if not media and not caption.strip():
            raise PublishRejected("Telegram message is empty")
        if len(caption) > TEXT_PARTS * TEXT_LIMIT:
            raise PublishRejected(f"Telegram text is over {TEXT_PARTS * TEXT_LIMIT} characters")
        _check_files(media)

    def publish(self, delivery: Delivery, slot: Slot, channel: Channel, media: list[Asset]) -> Result:
        self.preflight(slot, channel, media)
        validate_context(delivery, slot, channel, media)
        parts = []
        caption = slot.for_channel(channel.id).caption
        if not media or len(caption) > 1024:
            # Plain text avoids entity parsing ambiguity; Telegram limits the length of a message.
            for start in range(0, len(caption), TEXT_LIMIT):
                result = self._call("sendMessage", json={"chat_id": self.chat_id, "text": caption[start:start + TEXT_LIMIT]})
                parts.extend(self._messages(delivery, result, "message"))
            if not media:
                return self.save(delivery, state=State.PUBLISHED, ids=delivery.external_ids, parts=parts)
            caption = ""
        with ExitStack() as stack:
            try:
                result = self._send_media(stack, media, caption)
            except UrlRefused as refused:
                if not any(map(_is_url, media)):
                    raise
                # One attempt, as legacy does. This call was refused as a whole; a text sent before it stays as it is.
                try:
                    local = self._downloaded(stack, media)
                except PublishRejected as failed:
                    raise PublishRejected(f"{refused}; {failed}") from None
                result = self._send_media(stack, local, caption)
            media_parts = self._messages(delivery, result, "media")
            parts.extend(media_parts)
            if len(media_parts) != len(media):
                raise UnknownResult("Telegram returned a different number of messages than requested")
        return self.save(delivery, state=State.PUBLISHED, ids=delivery.external_ids, parts=parts)

    def reconcile(self, delivery: Delivery) -> Result:
        # Bot API cannot read arbitrary channel history or look up a lost send response.
        return Result(state=State.UNKNOWN, external_ids=delivery.external_ids,
                      error="Telegram needs manual channel-history verification; never resend automatically")

    def delete(self, part: Part) -> None:
        self._call("deleteMessage", json={"chat_id": self.chat_id, "message_id": part.external_id})
