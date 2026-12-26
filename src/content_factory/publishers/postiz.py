import hashlib
import os
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from typing import Any

import filetype  # type: ignore[import-untyped]  # filetype 1.2 has no type metadata
import httpx

from ..config import Channel
from ..models import Asset, Delivery, Kind, Part, Result, Slot, State
from .base import (
    HttpPublisher,
    PublishRejected,
    UnknownResult,
    UnsupportedOperation,
    media_file,
    remote_url,
    validate_context,
    verify_media_file,
)

PROVIDERS = {"fb_page": "facebook", "ig": "instagram", "tg_channel": "telegram",
             "yt": "youtube", "tiktok": "tiktok", "linkedin": "linkedin"}


PHOTO_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif", "image/bmp", "image/tiff"}


def upload_type(asset: Asset, *, first: bool) -> str | None:
    limit = 10 * 1024**2 if asset.kind == "photo" else 1024**3
    if asset.source.startswith(("http://", "https://")):
        remote_url(asset)
        if asset.size is not None and not 0 < asset.size <= limit:
            raise PublishRejected(f"Postiz {asset.kind} size must be 1–{limit} bytes")
        return None  # Remote bytes are checked by Postiz.
    with open(asset.source, "rb") as stream:
        if not 0 < os.fstat(stream.fileno()).st_size <= limit:
            raise PublishRejected(f"Postiz {asset.kind} size must be 1–{limit} bytes")
        mime: str | None = filetype.guess_mime(stream)
        # The first file goes straight to media_file(). Check later files now
        # as well as at upload, before staging any part of a changed batch.
        if not first:
            stream.seek(0)
            verify_media_file(stream, asset)
    if mime is None or mime not in (PHOTO_TYPES if asset.kind == "photo" else {"video/mp4"}):
        raise PublishRejected(f"unsupported Postiz {asset.kind} MIME type")
    return mime


def validate_media(provider: str, slot: Slot, media: list[Asset]) -> None:
    kind = slot.kind
    if provider == "tg_channel" and (len(media) > 10 or (media and len(slot.caption) > 1024)):
        raise PublishRejected("Telegram media supports up to 10 attachments and 1024 caption characters")
    videos = sum(asset.kind == "video" for asset in media)
    single_video = videos == len(media) == 1
    if provider == "ig":
        if not 1 <= len(media) <= 10:
            raise PublishRejected("Instagram requires 1–10 media items")
        if kind == Kind.REEL and not single_video:
            raise PublishRejected("Instagram Reel media must be one video")
    if provider == "yt" and not single_video:
        raise PublishRejected("YouTube media must be one video")
    if provider == "tiktok" and not media:
        raise PublishRejected("TikTok requires media")
    if provider == "fb_page" and kind == Kind.STORY:
        if not media:
            raise PublishRejected("Facebook Story requires media")
        return  # Each attachment is posted as a separate Story.
    if provider in ("tiktok", "linkedin", "fb_page") and videos and not single_video:
        raise PublishRejected(f"{provider} media must be photos or one video")


class PostizPublisher(HttpPublisher):
    def __init__(self, client: httpx.Client, key: str, url: str, **kwargs: Any) -> None:
        super().__init__(client, **kwargs)
        parsed = httpx.URL(url)
        if parsed.scheme not in ("http", "https") or not parsed.host or parsed.username or parsed.password:
            raise ValueError("Postiz URL must be HTTP(S) without embedded credentials")
        self.base = url.rstrip("/") + "/api/public/v1"
        self.headers = {"Authorization": key}
        self.rate_scope = hashlib.sha256((self.base + "\0" + key).encode()).hexdigest()
        self.api_limit = int(os.environ.get("CF_POSTIZ_API_LIMIT", os.environ.get("API_LIMIT", "30")))
        if self.api_limit < 1:
            raise ValueError("CF_POSTIZ_API_LIMIT must be a positive integer")
        self.clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        self.reserve_post: Callable[[], None] = lambda: None

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        return self.request(method, self.base + path, headers=self.headers, **kwargs)

    def publish(self, delivery: Delivery, slot: Slot, channel: Channel, media: list[Asset]) -> Result:
        validate_context(delivery, slot, channel, media)
        if channel.type == "fb_page" and slot.kind == Kind.REEL:
            raise PublishRejected("Postiz cannot guarantee FB Reel semantics; use meta publisher")
        validate_media(channel.type, slot, media)
        settings = {"__type": PROVIDERS[channel.type], **channel.settings}
        if channel.type in ("ig", "fb_page"):
            settings["post_type"] = "story" if slot.kind == Kind.STORY else "post"
        if channel.type == "yt" and not all(settings.get(k) for k in ("title", "type")):
            raise PublishRejected("Postiz YouTube requires channel.settings.title and type")
        if channel.type == "tiktok" and settings.get("content_posting_method") != "DIRECT_POST":
            raise PublishRejected("Postiz TikTok requires settings.content_posting_method=DIRECT_POST")
        images = []
        upload_types = [upload_type(asset, first=i == 0) for i, asset in enumerate(media)]
        for asset, mime in zip(media, upload_types, strict=True):
            if mime is None:
                uploaded = self._call("POST", "/upload-from-url", json={"url": remote_url(asset), "adjust": False})
            else:
                with ExitStack() as stack:
                    name, stream, _ = media_file(stack, asset)
                    uploaded = self._call("POST", "/upload", files={"file": (name, stream, mime)})
            if not isinstance(uploaded, dict) or not uploaded.get("id") or not uploaded.get("path"):
                raise UnknownResult("Postiz upload response missing id/path")
            images.append({"id": uploaded["id"], "path": uploaded["path"]})
            self.save(delivery, ids={"uploads": images.copy()})
        payload = {"type": "now", "date": datetime.now(timezone.utc).isoformat(), "shortLink": False, "tags": [],
                   "posts": [{"integration": {"id": channel.external_id},
                              "value": [{"content": slot.caption, "image": images}], "settings": settings}]}
        self.reserve_post()
        created = self._call("POST", "/posts", json=payload)
        if (not isinstance(created, list) or len(created) != 1
                or not isinstance(created[0], dict) or not created[0].get("postId")
                or created[0].get("integration") != channel.external_id):
            raise UnknownResult("Postiz create response missing postId or integration mismatch")
        return self.save(delivery, ids={"post_id": created[0]["postId"]}, state=State.ACCEPTED)

    def reconcile(self, delivery: Delivery) -> Result:
        post_id = delivery.external_ids.get("post_id")
        if not post_id:
            return Result(state=State.UNKNOWN, external_ids=delivery.external_ids,
                          error="Postiz response lost before postId; manual verification required")
        created = delivery.created_at or self.clock()
        payload = self._call("GET", "/posts", params={"startDate": (created - timedelta(days=1)).isoformat(),
                                                      "endDate": (created + timedelta(days=1)).isoformat()})
        if not isinstance(payload, dict) or not isinstance(payload.get("posts"), list):
            raise UnknownResult("Postiz list response missing posts")
        if any(not isinstance(item, dict) for item in payload["posts"]):
            raise UnknownResult("Postiz list contains an invalid post")
        post = next((p for p in payload["posts"] if p.get("id") == post_id), None)
        if post is None:
            return Result(state=State.UNKNOWN, error="Postiz post not found; verify manually")
        state = str(post.get("state", "")).upper()
        release = post.get("releaseId")
        url = post.get("releaseURL")
        if (release is not None and type(release) not in (str, int)) or (url is not None and not isinstance(url, str)):
            raise UnknownResult("Postiz returned invalid release metadata")
        if isinstance(release, str):
            release = release.strip()
        ids = {}
        if release:
            ids["release_id"] = release
        if url:
            ids["release_url"] = url
        parts = [self.part(delivery, "post", release, url)] if release else []
        if state == "PUBLISHED" and release:
            return Result(state=State.PUBLISHED, external_ids=ids, parts=parts)
        # A later listing can omit evidence. Never pair a new ID with a stale URL.
        if ids or delivery.external_ids.get("release_id") or delivery.external_ids.get("release_url"):
            return Result(state=State.UNKNOWN, external_ids=ids, parts=parts,
                          error=f"Postiz {state} with possible partial publication; verify manually")
        if state == "PUBLISHED":
            return Result(state=State.UNKNOWN, error="Postiz PUBLISHED without releaseId")
        if state == "ERROR":
            return Result(state=State.FAILED, error="Postiz reports publication ERROR")
        if state in ("QUEUE", "PENDING", "PROCESSING"):
            if self.clock() - created >= timedelta(hours=1):
                return Result(state=State.UNKNOWN, error="Postiz pending for at least one hour; verify manually")
            return Result(state=State.ACCEPTED)
        return Result(state=State.UNKNOWN, error=f"unrecognized Postiz state {state!r}")

    def delete(self, part: Part) -> None:
        # DELETE /posts only removes the internal schedule, not the social object.
        raise UnsupportedOperation("Postiz Public API cannot delete published social objects")
