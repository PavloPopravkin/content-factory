"""Postiz adapter: draft-upsert -> durable mapping -> promote -> reconcile (PLAN F1 T1.9, changelog H07, C02).

Postiz holds the factory's posts as DRAFT. A DRAFT never starts a workflow (posts.service.ts:964-966), so
everything before promote is inert: nothing public can happen and the Postiz guard has nothing to deny.

  1. draft-upsert  POST /posts type=draft (new) or type=update (existing id). `update` never touches the state
                   and never starts a workflow; the controller validates it like a real publication, which is
                   the provider-validity check a DRAFT-create skips (public.integrations.controller.ts:209-220).
                   A draft mirrored earlier is re-synced the same way right before promote, so the plan, not a
                   stale mirror, is what gets published (Postiz's list view does not show the media it holds).
  2. mapping       the Postiz post id is journaled (`note`) the moment Postiz returns it, and again with the
                   fingerprint of what Postiz itself reports holding. After verification, the policy mapping
                   records the post and the actual upload paths before the promoting checkpoint.
  3. promote       PUT /posts/:id/status schedule. This is the ONLY call that can start a workflow, and the one
                   chosen path: it leaves publishDate and content untouched, whereas type=now overwrites the
                   date with the current time (posts.service.ts:1190-1192), which would change the approved
                   hash (it contains when_utc to the minute). Journaled as stage "promoting" before the call.
                   A definitive refusal revokes this evidence. An uncertain reply leaves it in place.
  4. reconcile     read-only. Postiz ERROR without an explicit guard deny is `unknown`, never `failed`: the
                   workflow marks "sent but unconfirmed" as ERROR too (post.workflow.v1.1.2.ts:312-327).

POST /posts is only ever sent with type draft or update. type now/schedule would create a post and start its
workflow in one call, before any mapping can exist.
"""
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
import re
from typing import Any

import httpx

from ..config import Channel
from ..models import Asset, Delivery, Kind, Part, Result, Slot, State
from .base import (HttpPublisher, PolicyBlocked, PublishDeferred, PublishRejected, UnknownResult, UnsupportedOperation,
                   media_file, remote_url, validate_context, validate_slot_context)

PROVIDERS = {"fb_page": "facebook", "ig": "instagram", "tg_channel": "telegram",
             "yt": "youtube", "tiktok": "tiktok", "linkedin": "linkedin", "gmb": "gmb"}

# The only POST /posts types the adapter may send: neither can start a workflow.
STATE_NEUTRAL_TYPES = ("draft", "update")
# Stages in delivery.external_ids describe the current promotion attempt.
STAGE_DRAFT, STAGE_VERIFIED, STAGE_PROMOTING, STAGE_PROMOTED = "draft", "verified", "promoting", "promoted"
NOT_PROMOTED = (STAGE_DRAFT, STAGE_VERIFIED)
PROMOTION_STAGES = (STAGE_PROMOTING, STAGE_PROMOTED)
PROMOTION_REJECTED = "promotion_rejected"  # publisher-owned evidence of a definitive refusal
LIVE_STATES = ("QUEUE", "PENDING", "PROCESSING")


class DraftMoved(PublishRejected):
    """The mirrored Postiz post is no longer a DRAFT: another route may have queued or published it. Standalone
    that is a refusal to touch it; inside publish() it is `unknown`, because a workflow may already have run."""

    def __init__(self, post_id: str, state: str) -> None:
        super().__init__(f"Postiz post is {state or 'stateless'}, not DRAFT; refusing to touch it")
        self.post_id, self.state = post_id, state


@dataclass(frozen=True)
class DraftRef:
    """A Postiz DRAFT mirroring one slot x channel. `fingerprint` covers the text, settings, date and integration
    reported by Postiz. `media_paths` comes from this upsert's uploads because the draft read omits media."""
    post_id: str
    publish_date: str
    fingerprint: str | None
    media_paths: tuple[str, ...] = ()
    pending_date: str | None = None

    def ids(self, stage: str) -> dict[str, str]:
        assert self.fingerprint is not None
        return {"post_id": self.post_id, "publish_date": self.publish_date,
                "fingerprint": self.fingerprint, "stage": stage}


def minute(value: datetime) -> str:
    """Canonical publish date: UTC, minute precision (the approval hash carries when_utc to the minute)."""
    return value.astimezone(timezone.utc).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00.000Z")


def _postiz_minute(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise UnknownResult("Postiz returned an unparseable publishDate") from None
    return minute(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))


def _wire_settings(post: dict[str, Any]) -> Any:
    settings = post.get("settings")
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except ValueError:
            pass
    return settings


def _showcase_marker(slot: Slot, channel: Channel) -> dict[str, str]:
    return {"tenant_slug": slot.tenant_slug, "slot_id": slot.id, "channel_id": channel.id}


_CREATE_CAPTION = "created-caption:"


def draft_caption_fingerprint(caption: str) -> str:
    """Provisional draft evidence written before Postiz can create the draft."""
    return _CREATE_CAPTION + hashlib.sha256(caption.encode()).hexdigest()


def _matches_sent_caption(content: Any, expected: str) -> bool:
    if not isinstance(content, str):
        return False
    # Postiz returns sanitized HTML. The draft protocol also accepts the content in a single paragraph.
    # Only decode entities in text nodes without markup, so formatting, attributes and word boundaries survive.
    variants = [content]
    if content.startswith("<p>") and content.endswith("</p>"):
        variants.append(content[3:-4])
    for candidate in tuple(variants):
        if "<" not in candidate:
            decoded = html.unescape(candidate)
            if not re.search(r"</?[a-zA-Z]|<!", decoded):
                variants.append(decoded)
    return any(draft_caption_fingerprint(candidate) == expected for candidate in variants)


def fingerprint(post: dict[str, Any]) -> str:
    canonical = {"integration": (post.get("integration") or {}).get("id"), "date": _postiz_minute(post.get("publishDate")),
                 "content": post.get("content"), "settings": _wire_settings(post)}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def guard_doubt_error(doubt: str) -> str:
    """Describe uncertainty from the guard journal to the delivery operator."""
    return f"guard journal: an attempt of this post is {doubt}; verify manually, never retry"


class PostizPublisher(HttpPublisher):
    def __init__(self, client: httpx.Client, key: str, url: str, *,
                 link_post: Callable[[Slot, Channel, str, tuple[str, ...]], None] | None = None,
                 **kwargs: Any) -> None:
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
        self.reserve_post: Callable[[], None] = lambda: None
        # No gate means no shabbat/approval check before each request: the write entry points refuse to run.
        self.gated = kwargs.get("gate") is not None
        # Without a checkpoint the mapping is only in memory: a workflow could start for a post the journal
        # does not know. publish() refuses to run on the base class's no-op default.
        self.journaled = kwargs.get("checkpoint") is not None
        self.link_post = link_post
        # Durable lookup of a draft mirrored earlier (Slot.postiz_post_ids, PLAN 4). None means "create inline".
        self.lookup_draft: Callable[[Slot, Channel], DraftRef | None] = lambda slot, channel: None
        self.record_replacement: Callable[[str, str, str], None] = lambda old_id, post_id, date: None
        self.after_draft_update: Callable[[str, str, str], None] = lambda post_id, date, caption: None
        self.record_draft_fingerprint: Callable[[str, str], None] = lambda post_id, digest: None
        # True only if the guard journal PROVES nothing of this post went out (every attempt `none` or `failed`,
        # guard_journal.no_effect_proven; wired by the scheduler). Default is fail-closed.
        self.guard_denied: Callable[[str], bool] = lambda post_id: False
        # A live Postiz post remains unknown while the journal has an unknown or partial attempt for it.
        self.guard_doubt: Callable[[str], str | None] = lambda post_id: None
        # A late effect means even a confirmed release cannot resolve the post's uncertainty.
        self.guard_late_effect: Callable[[str], bool] = lambda post_id: False

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        return self.request(method, self.base + path, headers=self.headers, **kwargs)

    def _require_gate(self) -> None:
        if not self.gated:
            raise PolicyBlocked("Postiz writes need a policy gate; none configured (fail closed)")

    def _require_journal(self) -> None:
        if not self.journaled:
            raise PolicyBlocked("Postiz publish needs a durable journal checkpoint; none configured (fail closed)")

    # -- provider rules ----------------------------------------------------------------------------------

    def _settings(self, slot: Slot, channel: Channel) -> dict[str, Any]:
        settings = {"__type": PROVIDERS[channel.type], **channel.settings}
        if channel.type in ("ig", "fb_page"):
            settings["post_type"] = "story" if slot.kind == Kind.STORY else "post"
        return settings

    def _check_provider(self, slot: Slot, channel: Channel, media: list[Asset]) -> dict[str, Any]:
        if channel.type == "fb_page" and slot.kind == Kind.REEL:
            raise PublishRejected("Postiz cannot guarantee FB Reel semantics; use meta publisher")
        settings = self._settings(slot, channel)
        if channel.type == "yt" and not all(settings.get(k) for k in ("title", "type")):
            raise PublishRejected("Postiz YouTube requires channel.settings.title and type")
        if channel.type == "tiktok" and settings.get("content_posting_method") != "DIRECT_POST":
            raise PublishRejected("Postiz TikTok requires settings.content_posting_method=DIRECT_POST")
        if channel.type == "gmb":
            # gmb.provider.ts:59-74 and 439-447: plain posts only, at most one image, no video.
            if slot.kind != Kind.POST:
                raise PublishRejected("Google Business Profile supports only plain posts")
            if len(media) > 1 or any(a.kind == "video" for a in media):
                raise PublishRejected("Google Business Profile posts take at most one image and no video")
            if settings.get("topicType") == "EVENT" and not settings.get("eventTitle"):
                raise PublishRejected("Google Business Profile event posts require settings.eventTitle")
        return settings

    # -- protocol ----------------------------------------------------------------------------------------

    def _body(self, kind: str, date: str, channel: Channel, caption: str, images: list[dict],
              settings: dict[str, Any], post_id: str | None = None) -> dict[str, Any]:
        if kind not in STATE_NEUTRAL_TYPES:
            raise ValueError(f"POST /posts type {kind!r} would start a workflow before the mapping is durable")
        if (kind == "update") != (post_id is not None):
            raise ValueError("type=update needs the id of an existing draft, and only update carries one")
        value: dict[str, Any] = {"content": caption, "image": images}
        if post_id:
            value["id"] = post_id
        return {"type": kind, "date": date, "shortLink": False, "tags": [],
                "posts": [{"integration": {"id": channel.external_id}, "value": [value], "settings": settings}]}

    def _upload(self, media: list[Asset], note: Callable[[dict], None], uploaded_images: tuple[dict, ...]) -> list[dict]:
        images = list(uploaded_images)
        for asset in media[len(images):]:
            if asset.source.startswith(("http://", "https://")):
                uploaded = self._call("POST", "/upload-from-url", json={"url": remote_url(asset), "adjust": False})
            else:
                with ExitStack() as stack:
                    uploaded = self._call("POST", "/upload", files={"file": media_file(stack, asset)})
            if (not isinstance(uploaded, dict) or not uploaded.get("id")
                    or not isinstance(uploaded.get("path"), str) or not uploaded["path"]):
                raise UnknownResult("Postiz upload response missing id/path")
            images.append({"id": uploaded["id"], "path": uploaded["path"]})
            note({"uploads": images.copy()})
        return images

    def _write(self, body: dict[str, Any], channel: Channel, expect_id: str | None = None) -> str:
        created = self._call("POST", "/posts", json=body)
        if (not isinstance(created, list) or len(created) != 1
                or not isinstance(created[0], dict)
                or not isinstance(created[0].get("postId"), str) or not created[0]["postId"]
                or created[0].get("integration") != channel.external_id
                or (expect_id is not None and created[0]["postId"] != expect_id)):
            raise UnknownResult("Postiz create response missing postId or integration mismatch")
        return created[0]["postId"]

    def _list(self, around: datetime) -> list[dict[str, Any]]:
        return self._list_between(around - timedelta(days=1), around + timedelta(days=1))

    def _list_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        payload = self._call("GET", "/posts", params={"startDate": start.isoformat(), "endDate": end.isoformat()})
        if not isinstance(payload, dict) or not isinstance(payload.get("posts"), list):
            raise UnknownResult("Postiz list response missing posts")
        return [post for post in payload["posts"] if isinstance(post, dict)]

    def _find(self, post_id: str, around: datetime) -> dict[str, Any] | None:
        return next((p for p in self._list(around) if p.get("id") == post_id), None)

    def _find_showcase(self, slot: Slot, channel: Channel, date: str,
                       known_id: str | None = None) -> dict[str, Any] | None:
        # Native edits of factory drafts are blocked. Allow for date changes via older UI versions or
        # another API client within the recovery horizon. Bound each call because Postiz expands recurrences.
        center = datetime.fromisoformat(date.replace("Z", "+00:00")).astimezone(timezone.utc)
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        latest = datetime.max.replace(tzinfo=timezone.utc)
        start = center - min(center - earliest, timedelta(days=400))
        end = center + min(latest - center, timedelta(days=1500))
        window = timedelta(days=400)
        matches = {}
        marker = _showcase_marker(slot, channel)
        while start < end:
            stop = start + min(end - start, window)
            for post in self._list_between(start, stop):
                post_id = post.get("id")
                settings = _wire_settings(post)
                if (known_id is not None and post_id == known_id
                        or isinstance(settings, dict) and settings.get("__factory") == marker):
                    if not isinstance(post_id, str) or not post_id:
                        raise UnknownResult("Postiz post with the factory label is missing its id")
                    matches[post_id] = post
            if len(matches) > 1:
                raise UnknownResult("multiple Postiz posts have this factory label; draft creation remains paused")
            start = stop
        return next(iter(matches.values()), None)

    @staticmethod
    def _checked_showcase_fingerprint(post: dict[str, Any], expected: str | None) -> str:
        content = post.get("content")
        if not isinstance(content, str):
            raise UnknownResult("Postiz draft is missing its text")
        if expected is None:
            raise PublishRejected("Postiz draft has no saved evidence of the text sent")
        if not _matches_sent_caption(content, expected):
            raise PublishRejected("Postiz draft text changed before its first confirmed read")
        return fingerprint(post)

    def recover_showcase_draft(self, slot: Slot, channel: Channel, date: str,
                               remember: Callable[[str], None], expected: str | None = None) -> str | None:
        post = self._find_showcase(slot, channel, date)
        if post is None:
            return None
        post_id = post["id"]
        remember(post_id)
        self._validate_draft(post, post_id, channel, (date,))
        self.record_draft_fingerprint(post_id, self._checked_showcase_fingerprint(post, expected))
        return post_id

    def draft_exists(self, ref: DraftRef, slot: Slot, channel: Channel) -> bool:
        post = self._read_draft(ref.post_id, ref.publish_date, channel, pending_date=ref.pending_date,
                                slot=slot, missing_ok=True)
        if post is not None and (ref.fingerprint is None or ref.fingerprint.startswith(_CREATE_CAPTION)):
            # The budget can postpone the write well beyond this first successful read.
            self.record_draft_fingerprint(ref.post_id, self._checked_showcase_fingerprint(post, ref.fingerprint))
        return post is not None

    def _read_draft(self, post_id: str, date: str, channel: Channel, *, pending_date: str | None = None,
                    slot: Slot | None = None, missing_ok: bool = False) -> dict[str, Any] | None:
        """Postiz's own view of the draft; refuses anything that is not our untouched DRAFT."""
        dates = dict.fromkeys((date, pending_date or date))
        post = None
        for around in dates:
            post = self._find(post_id, datetime.fromisoformat(around.replace("Z", "+00:00")))
            if post is not None:
                break
        if post is None and slot is not None:
            post = self._find_showcase(slot, channel, date, post_id)
            if post is not None and post["id"] != post_id:
                raise PublishRejected("Postiz factory label belongs to another post; refusing to replace the draft")
        if post is None:
            if missing_ok:
                return None
            raise PublishRejected("Postiz draft not found; nothing was promoted")
        self._validate_draft(post, post_id, channel, tuple(dates))
        return post

    def _validate_draft(self, post: dict[str, Any], post_id: str, channel: Channel,
                        dates: tuple[str, ...]) -> None:
        state = str(post.get("state", "")).upper()
        if state != "DRAFT":
            raise DraftMoved(post_id, state)
        integration = post.get("integration") or {}
        if integration.get("id") != channel.external_id:
            raise PublishRejected("Postiz draft belongs to another integration")
        if str(integration.get("providerIdentifier", "")).split("-")[0] != PROVIDERS[channel.type]:
            raise PublishRejected(f"Postiz integration is {integration.get('providerIdentifier')!r}, "
                                  f"channel type {channel.type!r} expects {PROVIDERS[channel.type]!r}")
        if _postiz_minute(post.get("publishDate")) not in dates:
            raise PublishRejected("Postiz draft publishDate differs from the slot time")

    @staticmethod
    def _own_lost_update(current: dict[str, Any], existing: DraftRef, slot: Slot, settings: dict[str, Any]) -> bool:
        """True if an update whose reply was lost explains why the draft differs from its fingerprint: it was only
        moved to the requested date, or it holds exactly the slot's current text and settings."""
        if existing.pending_date is None or _postiz_minute(current.get("publishDate")) != existing.pending_date:
            return False
        if fingerprint({**current, "publishDate": existing.publish_date}) == existing.fingerprint:
            return True
        wire = _wire_settings(current)
        # Postiz replaces __type with the integration's own identifier ("instagram-standalone"); _validate_draft
        # has already checked the integration.
        return (_matches_sent_caption(current.get("content"), draft_caption_fingerprint(slot.caption))
                and isinstance(wire, dict) and all(wire.get(k) == v for k, v in settings.items() if k != "__type"))

    def upsert_draft(self, slot: Slot, channel: Channel, media: list[Asset], *, note: Callable[[dict], None],
                     existing: DraftRef | None = None,
                     showcase: bool = False,
                     replace_missing: bool = False,
                     uploaded_images: tuple[dict, ...] = (),
                     before_create: Callable[[], None] = lambda: None,
                     before_update: Callable[[str, str, str], None] = lambda post_id, current_date, date: None,
                     after_update: Callable[[str, str, str], None] = lambda post_id, date, caption: None) -> DraftRef:
        """Create or re-sync the DRAFT mirror from the slot. `note` journals ids durably and MUST raise if it
        cannot: it is called right after Postiz returns the post id and again with the fingerprint, both before
        any promote. A re-sync overwrites only what the factory itself wrote: the draft must still match the
        fingerprint recorded for `existing`, then text, media, settings and date are rewritten from the slot, so
        a mirror that went stale after the slot was edited can never be promoted."""
        self._require_gate()
        validate_slot_context(slot, channel, media)
        slot = slot.for_channel(channel.id)
        settings = self._check_provider(slot, channel, media)
        if showcase:
            # The fork uses this marker to make the factory's showcase read-only in its native editor.
            settings["__factory"] = _showcase_marker(slot, channel)
        date = minute(slot.at)
        current_date = date
        missing_id = None
        if existing is not None:
            # The id is known to the factory already: journal it before reading, so whatever the read finds
            # (a post another route moved out of DRAFT) stays reconcilable.
            note({"post_id": existing.post_id, "publish_date": existing.publish_date, "stage": STAGE_DRAFT})
            # type=update would overwrite a published or queued post in place: only a DRAFT is touched.
            current = self._read_draft(existing.post_id, existing.publish_date, channel,
                                       pending_date=existing.pending_date, slot=slot, missing_ok=replace_missing)
            if current is None:
                missing_id = existing.post_id
                existing = None
            else:
                current_date = _postiz_minute(current.get("publishDate"))
                digest = fingerprint(current)
                if existing.fingerprint and existing.fingerprint.startswith(_CREATE_CAPTION):
                    if showcase:
                        self.record_draft_fingerprint(existing.post_id,
                            self._checked_showcase_fingerprint(current, existing.fingerprint))
                    # The due tick can still restore the approved plan in the verified DRAFT.
                elif (existing.fingerprint is None or digest == existing.fingerprint
                        or self._own_lost_update(current, existing, slot, settings)):
                    # Record what was just verified: another lost or refused write must not orphan this evidence.
                    if digest != existing.fingerprint:
                        self.record_draft_fingerprint(existing.post_id, digest)
                elif showcase or existing.pending_date is None:
                    raise PublishRejected("Postiz draft changed after it was recorded")
                # Otherwise the slot is due and our own update has no confirmed outcome. The factory owns the plan:
                # the approved text is written over whatever the draft holds, so a lost reply never costs the post.
        images = self._upload(media, note, uploaded_images)
        if existing is None:
            before_create()
            post_id = self._write(self._body("draft", date, channel, slot.caption, images, settings), channel)
            note({"post_id": post_id, "publish_date": date, "stage": STAGE_DRAFT})
            if missing_id is not None:
                self.record_replacement(missing_id, post_id, date)
            if showcase:
                # The first update can be refused too. Keep Postiz's normalized draft as the baseline.
                created = self._read_draft(post_id, date, channel)
                assert created is not None
                self.record_draft_fingerprint(post_id,
                    self._checked_showcase_fingerprint(created, draft_caption_fingerprint(slot.caption)))
        else:
            post_id = existing.post_id
        # State-neutral update: the controller validates it as a real publication (provider rules, length).
        before_update(post_id, current_date, date)
        self._write(self._body("update", date, channel, slot.caption, images, settings, post_id), channel, post_id)
        after_update(post_id, date, slot.caption)
        post = self._read_draft(post_id, date, channel)
        assert post is not None
        digest = (self._checked_showcase_fingerprint(post, draft_caption_fingerprint(slot.caption))
                  if showcase else fingerprint(post))
        ref = DraftRef(post_id, date, digest, tuple(image["path"] for image in images))
        note(ref.ids(STAGE_VERIFIED))
        return ref

    def delete_draft(self, post_id: str, date: str, channel: Channel, *, pending_date: str | None = None,
                     slot: Slot | None = None) -> None:
        """Remove a showcase post only while Postiz still reports that integration's DRAFT."""
        self._require_gate()
        if self._read_draft(post_id, date, channel, pending_date=pending_date, slot=slot, missing_ok=True) is None:
            return
        body = self._call("DELETE", f"/posts/{post_id}")
        if not isinstance(body, dict) or body.get("id") != post_id:
            raise UnknownResult("Postiz delete response does not confirm the draft id")

    def _promote(self, ref: DraftRef) -> None:
        """PUT status=schedule: the only call that starts a workflow. publishDate and content stay as drafted.
        Private on purpose: only publish() may call it, after journaling stage=promoting."""
        self._require_gate()
        body = self._call("PUT", f"/posts/{ref.post_id}/status", json={"status": "schedule"})
        if not isinstance(body, dict) or body.get("id") != ref.post_id or str(body.get("state")).upper() != "QUEUE":
            raise UnknownResult("Postiz status response does not confirm QUEUE")

    def publish(self, delivery: Delivery, slot: Slot, channel: Channel, media: list[Asset]) -> Result:
        validate_context(delivery, slot, channel, media)
        ids = delivery.external_ids
        stage = ids.get("stage")
        rejected = ids.get(PROMOTION_REJECTED) is True
        if stage == STAGE_PROMOTED or (stage == STAGE_PROMOTING and not rejected):
            raise PublishRejected("a promote was already requested for this delivery; never resend it")
        self._require_gate()
        self._require_journal()
        if self.link_post is None:
            raise PolicyBlocked("Postiz publish needs a durable policy mapping; none configured (fail closed)")
        self._check_provider(slot, channel, media)
        self.reserve_post()

        def note(ids: dict) -> None:
            if ids.get("stage") == STAGE_VERIFIED:
                self.record_draft_fingerprint(ids["post_id"], ids["fingerprint"])
            self.save(delivery, ids=ids)

        try:
            # A mirrored draft is re-synced from the slot like a new one: the plan may have been edited and
            # re-approved since it was mirrored, and Postiz's list view does not show the media it holds.
            existing = self.lookup_draft(slot, channel)
            if rejected:
                # The delivery fence pins the id. The mirror journal, when it tracks that id,
                # also knows about any rewrite made after the last verified delivery checkpoint.
                if existing is None or existing.post_id != ids["post_id"]:
                    existing = DraftRef(ids["post_id"], ids["publish_date"], ids["fingerprint"])
            ref = self.upsert_draft(slot, channel, media, note=note, existing=existing, replace_missing=not rejected,
                                    after_update=self.after_draft_update)
            self.link_post(slot, channel, ref.post_id, ref.media_paths)
            note({**ref.ids(STAGE_PROMOTING), PROMOTION_REJECTED: False})
            try:
                self._promote(ref)
            except (PublishRejected, PolicyBlocked, PublishDeferred):
                # The last gate refused the PUT, or the provider definitively rejected it.
                note({PROMOTION_REJECTED: True})
                raise
        except DraftMoved as exc:
            # Another route took the post out of DRAFT (queued, published, errored): a workflow may be running
            # or have run. Not a proven non-effect; the id is journaled and reconcile reads the post.
            raise UnknownResult(f"Postiz post {exc.post_id} is {exc.state or 'stateless'}, not DRAFT; "
                                "verify before any retry") from None
        except (PublishRejected, PolicyBlocked) as exc:
            # A definitive refusal at or before promote is a proven non-effect: uploads and a DRAFT are inert,
            # a gate refusal sends nothing, a 4xx on the PUT changes nothing. Raising would let the scheduler
            # read the journaled ids as "maybe public" and call the delivery unknown.
            return Result(state=State.FAILED, error=f"not published, Postiz draft left unpromoted: {exc}")
        return self.save(delivery, ids={"stage": STAGE_PROMOTED}, state=State.ACCEPTED)

    def reconcile(self, delivery: Delivery) -> Result:
        post_id = delivery.external_ids.get("post_id")
        if not post_id:
            return Result(state=State.UNKNOWN, external_ids=delivery.external_ids,
                          error="Postiz response lost before postId; manual verification required")
        # Drafts carry the slot date; deliveries made before the draft protocol were created with date = now.
        anchor = delivery.external_ids.get("publish_date")
        center = (datetime.fromisoformat(anchor.replace("Z", "+00:00")) if anchor
                  else delivery.created_at or datetime.now(timezone.utc))
        post = self._find(post_id, center)
        if post is None:
            return Result(state=State.UNKNOWN, error="Postiz post not found; verify manually")
        state = str(post.get("state", "")).upper()
        # Written before the PUT, so a stage still in NOT_PROMOTED proves no promote was ever requested.
        never_promoted = delivery.external_ids.get("stage") in NOT_PROMOTED
        release = post.get("releaseId")
        if self.guard_late_effect(post_id):
            parts = [self.part(delivery, "post", release, post.get("releaseURL"))] if release else []
            return Result(state=State.UNKNOWN, external_ids={"release_id": release} if release else {}, parts=parts,
                          error=guard_doubt_error("unknown after a late effect"))
        if state == "PUBLISHED":
            if not release:
                return Result(state=State.UNKNOWN, error="Postiz PUBLISHED without releaseId")
            part = self.part(delivery, "post", release, post.get("releaseURL"))
            return Result(state=State.PUBLISHED, external_ids={"release_id": release}, parts=[part])
        if state == "ERROR":
            if release:
                # The post went live and a later step failed (post.activity.ts:305-324): partial, keep the id.
                part = self.part(delivery, "post", release, post.get("releaseURL"))
                return Result(state=State.UNKNOWN, external_ids={"release_id": release}, parts=[part],
                              error="Postiz ERROR after the post went live; verify manually, never retry")
            if self.guard_denied(post_id):
                return Result(state=State.FAILED, error="Postiz guard denied the send; nothing was published")
            return Result(state=State.UNKNOWN,
                          error="Postiz ERROR without an explicit guard deny may hide a sent post; verify manually")
        if state in LIVE_STATES:
            if never_promoted:
                return Result(state=State.UNKNOWN, error=f"Postiz post is {state} but the factory never requested "
                                                         "promote; it was queued by another route")
            doubt = self.guard_doubt(post_id)
            if doubt:
                return Result(state=State.UNKNOWN, error=guard_doubt_error(doubt))
            return Result(state=State.ACCEPTED)
        if state == "DRAFT" and never_promoted:
            return Result(state=State.FAILED, error="promote was never requested and the post is still a DRAFT")
        return Result(state=State.UNKNOWN, error=f"unrecognized Postiz state {state!r}")

    def delete(self, part: Part) -> None:
        # DELETE /posts only removes the internal schedule, not the social object.
        raise UnsupportedOperation("Postiz Public API cannot delete published social objects")
