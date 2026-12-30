"""Compare a YourHelp snapshot with the shadow plan without publishing or changing SQLite.

Text and media are proven from two independent sides: `legacy_content` reads the raw plan row by the rules of the legacy
sender, the factory side is the stored slot as `Slot.for_channel` gives it to a publisher. Media files are not readable
from here, so the media hash covers the ordered list of references (type and path or URL), never the bytes: a file
replaced under the same name goes unnoticed.

After a channel handoff legacy sends nothing for the factory's slots. With the working database those slots are proven by
the factory's own delivery against the same raw row; without it they stay missing receipts.
"""

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, TypeAdapter, ValidationError

from . import shabbat, shadow_evidence
from .config import Schedule, Tenant
from .importers.common import (Report, has_public_receipt, legacy_channel_id, legacy_channels, legacy_slot, public_ids,
                               read_json)
from .importers.yourhelp import KYIV, PROTECTED_DONOR, YourHelpReport, legacy_plan_time, read_yourhelp
from .models import (IMPORTED_DELIVERY_PREFIX, ActivePublisher, Asset, Delivery, Kind, Model, Slot, State,
                     is_imported_delivery_key)
from .planner import admit, shabbat_violations
from .shadow_evidence import EXPECTED_SKIPS, Capture, covered_days, snapshot_paths
from .storage import PublisherHistory, Store, payload_hash, utc_text
from .yourhelp_handoff import _slot_id

log = logging.getLogger(__name__)

SIDECARS = ("-wal", "-shm", "-journal")
TOLERANCE = timedelta(minutes=5)
# What a recorded day proves. Independent of CAPTURE_VERSION, which names the capture event; days recorded up to 2
# stored that number here. A day of another version does not count until it is compared again.
MATCH_VERSION = 3
LEGACY_VIDEO = (".mp4", ".mov")  # slots.VIDEO


class Mismatch(Model):
    channel_id: str
    reason: str
    legacy_id: str | None = None
    factory_id: str | None = None


class Compared(Model):
    """One publication found on both sides, with the hashes of what legacy sends (absent: it cannot be evaluated)."""
    channel_id: str
    legacy_id: str | None = None
    factory_id: str
    text_sha256: str | None = None
    media_sha256: str | None = None
    evidence: str | None = None  # factory_delivery or operator (absent: a legacy receipt)


class DayMatch(Model):
    day: date
    matched: bool
    mismatches: list[Mismatch]
    streak: int = 0
    captured_at: AwareDatetime | None = None
    evidence_version: int | None = None
    baseline_sha256: str | None = None  # the platform places this day was judged by (`shabbat.fingerprint`)
    compared: list[Compared] = Field(default_factory=list)
    ownership_sha256: str | None = None  # the ownership journal a day with factory posts was judged by

    def summary(self) -> str:
        return (f"match day={self.day} matched={str(self.matched).lower()} "
                f"streak={self.streak} mismatches={len(self.mismatches)}")


HISTORY = TypeAdapter(list[DayMatch])


@dataclass(frozen=True)
class Publication:
    slot_id: str
    channel_id: str
    at: datetime  # UTC, for elapsed-time comparisons across DST changes
    content: tuple[str, str, str] | None  # kind, text hash, media hash; None: legacy could not send this row
    receipt: str | None
    legacy_id: str | None = None


@dataclass(frozen=True)
class Planned:
    """One channel of a raw plan row and the side that had to send it."""
    legacy_id: str
    token: str
    at: datetime
    row: dict[str, Any]
    factory: bool
    held: bool  # waits for a manual approval in the legacy plan: no send is due


@dataclass(frozen=True)
class Working:
    """The factory's working database as of one snapshot: whose slots are whose, and what the factory sent."""
    store: Store
    lateness: timedelta
    owners: dict[str, PublisherHistory]
    deliveries: dict[tuple[str, str], Delivery]  # by slot and channel, imported legacy receipts left out
    slots: dict[str, Slot]  # the delivered ones

    def ownership_sha256(self) -> str:
        return payload_hash({channel: [history.current, [event | {"held": sorted(event["held"])}
                                                         for event in history.events]]
                             for channel, history in self.owners.items()})


def _content(kind: Kind, text: str, media: list[tuple[str, str]]) -> tuple[str, str, str]:
    return kind, sha256(text.encode()).hexdigest(), payload_hash({"media": media})


def _is_video(url: str) -> bool:
    return os.path.splitext(url.split("?")[0])[1].lower() in LEGACY_VIDEO


def legacy_content(row: dict[str, Any], channel: str, root: Path) -> tuple[Kind, str, list[tuple[str, str]]]:
    """Kind, text and ordered (type, reference) media that `slots.publish_channel` hands to its sender.

    Restates the legacy rules on the raw row and must not share content code with the importer it checks.
    Raises where legacy itself would fail."""
    kind, file = row["kind"], row.get("file")
    video = False  # the sender takes a video whatever the name says
    if channel == "tgcamp":
        text, video = (row.get("tg_caption") or row.get("caption") or "").strip(), kind == "reel"
        sources = [file] if video else (row.get("tg_urls") or row.get("urls") or [])[:10]
    elif channel not in ("fb", "ig"):
        raise ValueError("legacy does not send to this channel")
    elif kind == "story":  # the story senders take no text
        text, url = "", row["urls"][0]
        video = channel == "fb" and _is_video(url)
        sources = [file if video else url]
    else:
        text, video = row["caption"], kind == "reel"
        if channel == "fb" and row.get("fb_feed_video"):
            video, sources = True, [row["urls"][0]]
        elif kind == "reel":
            sources = [file if channel == "fb" else row["urls"][0]]
        else:
            sources = row["urls"]
    if not isinstance(text, str) or not isinstance(sources, list) or not all(
            isinstance(source, str) and source for source in sources):
        raise ValueError("unusable text or media")
    return (Kind(kind) if kind in ("reel", "story") else Kind.POST, text,
            [("video" if video or _is_video(source) else "photo",
              source if source.startswith(("http://", "https://")) else os.path.abspath(root / source))
             for source in sources])


def _expected_content(row: dict[str, Any], channel: str, root: Path) -> tuple[str, str, str] | None:
    try:
        return _content(*legacy_content(row, channel, root))
    except (ValueError, TypeError, LookupError, AttributeError):
        return None


def _stored_content(store: Store, own: Slot) -> tuple[str, str, str]:
    return _content(own.kind, own.caption, [(asset.kind, asset.source) for asset in store.media(own)])


def _planned(tenant: Tenant, plan: dict[str, dict[str, Any]], report: Report, working: Working
             ) -> dict[tuple[str, str], Planned]:
    known = {entry.legacy_id for entry in report.entries} | report.missing_receipts.keys()
    planned = {}
    for legacy_id, row in plan.items():
        try:
            at = legacy_plan_time(row.get("at")).astimezone(timezone.utc)
            channels = {token: legacy_channel_id(tenant, token) for token in row.get("channels") or []}
        except (ValueError, TypeError, LookupError):
            continue  # only a row held for approval can be this incomplete; a delivery for it has no plan row
        slot_id, ask = _slot_id(legacy_id), row.get("ask")
        held = legacy_id not in known and ((ask is not None and ask is not False)
                                           or PROTECTED_DONOR.search(legacy_id) is not None)
        for token, channel_id in channels.items():
            owner = working.owners[channel_id].publisher_for(slot_id, at)
            planned[slot_id, channel_id] = Planned(legacy_id, token, at, row, owner == ActivePublisher.FACTORY, held)
    return planned


def _working_posts(working: Working, planned: dict[tuple[str, str], Planned], since: datetime, until: datetime
                   ) -> list[tuple[Publication, Slot, list[Asset], str | None]]:
    """What the factory sent, for the calendar the policy is checked on. A failed delivery had no public effect."""
    posts = []
    for (slot_id, channel_id), delivery in working.deliveries.items():
        at = delivery.created_at.astimezone(timezone.utc)
        if delivery.state == State.FAILED or not since <= at < until:
            continue
        own, row = working.slots[slot_id].for_channel(channel_id), planned.get((slot_id, channel_id))
        # The policy does not read the content, _factory_owned compares it.
        posts.append((Publication(slot_id, channel_id, at, None, delivery.state, row.legacy_id if row else None),
                      own, working.store.media(own), slot_id))
    return posts


def _legacy_posts(tenant: Tenant, source: Path, start: datetime, end: datetime, media_root: Path,
                  working: Working | None
                  ) -> tuple[dict[str, list[Publication]], list[Mismatch], dict[tuple[str, str], Planned],
                             YourHelpReport]:
    # Keep enough history for the policy's own calendar and for min_gap across midnight.
    zone = ZoneInfo(tenant.timezone)
    policy_midnight = datetime.combine(start.astimezone(zone).date(), time.min, tzinfo=zone).astimezone(timezone.utc)
    history_start = min(policy_midnight, start - timedelta(minutes=tenant.schedule.min_gap_minutes))
    # Keep ordinary plans for the requested day even if no receipt arrived by the time of this report.
    try:
        report = read_yourhelp(source, state_path=source.with_name("slots-state.json"),
                               journal_path=source.with_name("posted.jsonl"),
                               now=history_start - timedelta(microseconds=1), media_root=media_root,
                               for_match=True)
    except (OSError, ValueError) as exc:
        raise ValueError("YourHelp snapshot has unreadable or unsupported records") from exc
    if report.warnings or report.skipped.keys() - EXPECTED_SKIPS:
        raise ValueError("YourHelp snapshot has unreadable or unsupported records")
    plan = {row["id"]: row for row in read_json(source, list)}  # the reader refused rows without a unique ID
    planned = _planned(tenant, plan, report, working) if working else {}
    owned = {key for key, item in planned.items() if item.factory}

    timeline: list[tuple[Publication, Slot, list[Asset], str | None]] = []  # the last item: sent by the factory
    for entry in report.entries:
        times = {token: (entry.receipts[token].at if entry.receipts else entry.at).astimezone(timezone.utc)
                 for token in entry.channels}
        times = {token: at for token, at in times.items() if history_start <= at < end}
        if not times:
            continue
        channels = legacy_channels(tenant, entry)
        slot, assets = legacy_slot(tenant, "yourhelp", entry, channels)
        by_id = {asset.id: asset for asset in assets}
        for token, at in times.items():
            receipt = entry.receipts.get(token)
            if receipt is None and (slot.id, channels[token]) in owned:
                continue  # not a legacy send; _factory_owned looks for the delivery
            own = slot.for_channel(channels[token])
            sent = [by_id[asset_id] for asset_id in own.media_ids]
            content = _expected_content(plan[entry.legacy_id], token, media_root)
            timeline.append((Publication(slot.id, channels[token], at, content,
                                         receipt.state if receipt else None, entry.legacy_id), own, sent, None))
    if working:
        timeline.extend(_working_posts(working, planned, history_start, end))
    timeline.sort(key=lambda item: (item[0].at, item[0].slot_id, item[0].channel_id))

    expected: dict[str, list[Publication]] = defaultdict(list)
    # Legacy sent a slot of the factory: a conflict on the slot's plan day, whatever day the receipt carries.
    sent = {entry.legacy_id: entry.receipts for entry in report.entries}
    mismatches = [Mismatch(channel_id=channel_id, legacy_id=item.legacy_id, reason="unexpected_legacy_receipt")
                  for (_, channel_id), item in planned.items()
                  if item.factory and start <= item.at < end and item.token in sent.get(item.legacy_id, {})]
    for legacy_id, times in report.duplicate_tgcamp.items():
        if any(start <= at < end for at in times):
            try:
                channel_id = legacy_channel_id(tenant, "tgcamp")
            except ValueError:
                channel_id = "tgcamp"
            mismatches.append(Mismatch(channel_id=channel_id, legacy_id=legacy_id,
                                       reason="duplicate_legacy_receipt"))
    history: dict[str, Slot] = {}
    attempts: list[tuple[str, str, datetime]] = []
    for post, slot, assets, factory_id in timeline:
        if post.at >= start and factory_id is None and (post.slot_id, post.channel_id) not in owned:
            expected[post.channel_id].append(post)
        candidate = slot.model_copy(update={"at": post.at})
        if post.at >= start:
            reasons = (shabbat_violations(post.at, tenant, "send", assets)
                       + admit(candidate, tenant, list(history.values()), channel_attempts=attempts))
            mismatches.extend(Mismatch(channel_id=post.channel_id, legacy_id=post.legacy_id, factory_id=factory_id,
                                       reason=f"policy:{reason}") for reason in reasons)
        if post.receipt == State.UNKNOWN:
            continue
        history.setdefault(post.slot_id, candidate)
        attempts.append((post.slot_id, post.channel_id, post.at))
    for legacy_id, receipts in report.missing_receipts.items():
        for token, at in receipts.items():
            if start <= at < end:
                channel_id = legacy_channel_id(tenant, token)
                if (_slot_id(legacy_id), channel_id) not in owned:
                    mismatches.append(Mismatch(channel_id=channel_id, legacy_id=legacy_id,
                                               reason="missing_legacy_receipt"))
    for legacy_id, receipts in report.orphan_receipts.items():
        for token, receipt in sorted(receipts.items()):
            if start <= receipt.at < end:
                try:
                    channel_id = legacy_channel_id(tenant, token)
                except ValueError:
                    channel_id = token
                reason = ("receipt_without_legacy_slot" if receipt.state == State.PUBLISHED
                          else "unconfirmed_receipt_without_legacy_slot")
                mismatches.append(Mismatch(channel_id=channel_id, legacy_id=legacy_id, reason=reason))
    for legacy_id, attempts in report.orphan_attempts.items():
        for token, at in attempts.items():
            if start <= at < end:
                try:
                    channel_id = legacy_channel_id(tenant, token) if token is not None else "unknown"
                except ValueError:
                    channel_id = token
                mismatches.append(Mismatch(channel_id=channel_id, legacy_id=legacy_id,
                                           reason="attempt_without_legacy_slot"))
    return expected, mismatches, planned, report


def _factory_posts(tenant: Tenant, store: Store, start: datetime, end: datetime,
                   owned: set[tuple[str, str]]) -> dict[str, list[Publication]]:
    found: dict[str, list[Publication]] = defaultdict(list)
    rows = store.db.execute("""
        WITH channel_times AS (
            SELECT s.id, c.channel_id, coalesce(d.created_at, s.at) AS at, d.state AS receipt, d.external_ids
            FROM slot s
            JOIN slot_channel c ON c.tenant_slug=s.tenant_slug AND c.slot_id=s.id
            LEFT JOIN delivery d ON d.tenant_slug=s.tenant_slug AND d.slot_id=s.id AND d.channel_id=c.channel_id
                AND d.delivery_key=? || s.tenant_slug || ':' || s.id || ':' || c.channel_id
            WHERE s.tenant_slug=? AND s.cancelled=0 AND s.missed=0
        )
        SELECT id, channel_id, at, receipt, external_ids FROM channel_times WHERE at>=? AND at<? ORDER BY at,id,channel_id
        """, (IMPORTED_DELIVERY_PREFIX, tenant.slug, utc_text(start), utc_text(end)))
    slots: dict[str, Slot] = {}
    types = {channel.id: channel.type for channel in tenant.channels}
    for slot_id, channel_id, at, receipt, external_ids in rows:
        if (slot_id, channel_id) in owned:
            continue
        if receipt == State.PUBLISHED and not has_public_receipt(json.loads(external_ids), types.get(channel_id, "")):
            receipt = State.UNKNOWN
        if slot_id not in slots:
            slots[slot_id] = store.get_slot(tenant.slug, slot_id)
        content = _stored_content(store, slots[slot_id].for_channel(channel_id))
        found[channel_id].append(Publication(slot_id, channel_id, datetime.fromisoformat(at), content, receipt))
    return found


def _same_time(legacy: Publication, factory: Publication) -> bool:
    return abs(legacy.at - factory.at) <= TOLERANCE


def _same_content(legacy: Publication, factory: Publication) -> bool:
    return legacy.content is not None and legacy.content == factory.content


def _content_reasons(legacy: Publication, factory: Publication) -> list[str]:
    if legacy.content is None or factory.content is None:
        return ["legacy_content_not_evaluated"]
    return [reason for reason, expected, actual in zip(("kind_mismatch", "text_mismatch", "media_mismatch"),
                                                       legacy.content, factory.content, strict=True)
            if expected != actual]


def _pair(legacy: list[Publication], factory: list[Publication],
          condition: Callable[[Publication, Publication], bool]
          ) -> tuple[list[Publication], list[tuple[Publication, Publication]]]:
    remaining = []
    pairs = []
    for expected in legacy:
        index = next((i for i, actual in enumerate(factory) if condition(expected, actual)), None)
        if index is None:
            remaining.append(expected)
        else:
            pairs.append((expected, factory.pop(index)))
    return remaining, pairs


def _compare_channel(legacy: list[Publication], factory: list[Publication]
                     ) -> tuple[list[Mismatch], list[tuple[Publication, Publication]]]:
    # For equal content, assigning the earliest eligible slot leaves all later options open.
    legacy, compared = _pair(legacy, factory, lambda a, b: a.receipt == b.receipt and a.receipt in (None, State.PUBLISHED)
                             and _same_time(a, b) and _same_content(a, b))
    mismatches = []
    # Use the import's stable identity to diagnose a known pair even if both time and content changed.
    for condition in (lambda a, b: a.slot_id == b.slot_id, _same_content, _same_time):
        legacy, pairs = _pair(legacy, factory, condition)
        compared.extend(pairs)
        for expected, actual in pairs:
            ids = {"channel_id": expected.channel_id, "legacy_id": expected.legacy_id, "factory_id": actual.slot_id}
            if not _same_time(expected, actual):
                mismatches.append(Mismatch(**ids, reason="time_mismatch"))
            mismatches.extend(Mismatch(**ids, reason=reason) for reason in _content_reasons(expected, actual))
            if expected.receipt == State.UNKNOWN:
                mismatches.append(Mismatch(**ids, reason="unconfirmed_legacy_receipt"))
            elif actual.receipt not in (None, State.PUBLISHED):
                mismatches.append(Mismatch(**ids, reason="unconfirmed_factory_receipt"))
            elif expected.receipt != actual.receipt:
                reason = "missing_factory_receipt" if expected.receipt else "unexpected_factory_receipt"
                mismatches.append(Mismatch(**ids, reason=reason))
    mismatches.extend(Mismatch(channel_id=post.channel_id, legacy_id=post.legacy_id,
                               reason="unconfirmed_legacy_receipt" if post.receipt == State.UNKNOWN
                               else "missing_factory_slot")
                      for post in legacy)
    mismatches.extend(Mismatch(channel_id=post.channel_id, factory_id=post.slot_id,
                               reason="unconfirmed_factory_receipt" if post.receipt not in (None, State.PUBLISHED)
                               else "extra_factory_slot")
                      for post in factory)
    return mismatches, compared


def _undelivered(working: Working, tenant: str, slot_id: str, channel_id: str) -> tuple[str | None, str]:
    row = working.store.db.execute("""SELECT s.cancelled, s.missed FROM slot s
        JOIN slot_channel c ON c.tenant_slug=s.tenant_slug AND c.slot_id=s.id
        WHERE s.tenant_slug=? AND s.id=? AND c.channel_id=?""", (tenant, slot_id, channel_id)).fetchone()
    if row is None:
        return None, "missing_factory_delivery"
    return slot_id, ("cancelled_factory_slot" if row["cancelled"] else
                     "missed_factory_slot" if row["missed"] else "missing_factory_delivery")


def _reused_messages(tenant: Tenant, working: Working, planned: dict[tuple[str, str], Planned], report: YourHelpReport
                     ) -> set[tuple[str, str]]:
    """Slots and channels whose message another slot claims too, on any day: one message proves one slot."""
    tokens = {item.token: channel_id for (_, channel_id), item in planned.items()}
    claimed = [(key, delivery.external_ids.get("chat_id"), delivery.external_ids)
               for key, delivery in working.deliveries.items()]
    for legacy_id, receipts in [*((entry.legacy_id, entry.receipts) for entry in report.entries),
                                *report.orphan_receipts.items()]:
        claimed.extend(((_slot_id(legacy_id), tokens[token]), None, receipt.fields)  # None: the channel's own chat
                       for token, receipt in receipts.items() if token in tokens)
    configs = {channel_id: working.store.channel_config(tenant.slug, channel_id)
               for channel_id in {key[1] for key, _, _ in claimed}}
    messages: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for key, chat, fields in claimed:
        config = configs[key[1]]
        for message in public_ids(fields, config["type"]):
            messages[str(chat or config.get("external_id")), str(message)].add(key)
    return {key for keys in messages.values() if len(keys) > 1 for key in keys}


def _delivered(working: Working, item: Planned, delivery: Delivery, reused: set[tuple[str, str]]
               ) -> tuple[list[str], Compared | None]:
    """Everything wrong with the delivery of a slot the factory had to send, and the pair once it is confirmed."""
    slot, config = working.slots[delivery.slot_id], working.store.channel_config(delivery.tenant_slug, delivery.channel_id)
    own = slot.for_channel(delivery.channel_id)
    # The working database stores the live media paths, unlike the shadow one: its import reads the captured copies.
    expected = _expected_content(item.row, item.token, shadow_evidence.LEGACY_DIRECTORY)
    legacy = Publication(slot.id, delivery.channel_id, item.at, expected, None, item.legacy_id)
    factory = Publication(slot.id, delivery.channel_id, delivery.created_at, _stored_content(working.store, own),
                          delivery.state)
    reasons = [reason for reason, wrong in (("cancelled_factory_slot", slot.cancelled),
                                            ("missed_factory_slot", slot.missed)) if wrong]
    confirmed = delivery.state == State.PUBLISHED and has_public_receipt(delivery.external_ids, config["type"])
    if delivery.state == State.FAILED:
        reasons.append("failed_factory_delivery")
    elif not confirmed:
        reasons.append("unconfirmed_factory_receipt")
    elif config["type"].startswith("tg") and str(delivery.external_ids.get("chat_id")) != config.get("external_id"):
        reasons.append("factory_chat_mismatch")
    if (delivery.slot_id, delivery.channel_id) in reused:
        reasons.append("factory_message_reused")
    if delivery.delivery_key != f"{slot.tenant_slug}:{slot.id}:v{slot.version}:{delivery.channel_id}":
        reasons.append("factory_version_mismatch")
    if slot.at != item.at or not timedelta(0) <= delivery.created_at - item.at <= working.lateness:
        reasons.append("time_mismatch")
    reasons.extend(_content_reasons(legacy, factory))
    if not confirmed:
        return reasons, None
    resolved = working.store.db.execute("""SELECT 1 FROM event_log WHERE tenant_slug=? AND delivery_id=?
        AND event='delivery_resolved' LIMIT 1""", (delivery.tenant_slug, delivery.id)).fetchone()
    _, text, media = expected or (None, None, None)
    return reasons, Compared(channel_id=delivery.channel_id, legacy_id=item.legacy_id, factory_id=slot.id,
                             text_sha256=text, media_sha256=media,
                             evidence="operator" if resolved else "factory_delivery")


def _factory_owned(tenant: Tenant, working: Working, planned: dict[tuple[str, str], Planned], report: YourHelpReport,
                   start: datetime, end: datetime) -> tuple[list[Mismatch], list[Compared], str | None]:
    """Prove the day's factory slots by deliveries, then account for every other factory delivery of the day."""
    mismatches, compared, judged = [], [], False
    reused = _reused_messages(tenant, working, planned, report)
    for (slot_id, channel_id), item in sorted(planned.items(), key=lambda pair: (pair[1].at, pair[0])):
        if not item.factory or not start <= item.at < end:
            continue
        judged = True
        if item.held:
            continue
        delivery = working.deliveries.get((slot_id, channel_id))
        if delivery is None:
            factory_id, reason = _undelivered(working, tenant.slug, slot_id, channel_id)
            reasons = [reason]
        else:
            factory_id = slot_id
            reasons, pair = _delivered(working, item, delivery, reused)
            if pair is not None:
                compared.append(pair)
        mismatches.extend(Mismatch(channel_id=channel_id, legacy_id=item.legacy_id, factory_id=factory_id, reason=reason)
                          for reason in reasons)
    for (slot_id, channel_id), delivery in working.deliveries.items():
        item = planned.get((slot_id, channel_id))
        if item and item.factory and not item.held:
            continue  # judged above on its plan day
        times = [working.slots[slot_id].at, delivery.created_at] + ([item.at] if item else [])
        if not any(start <= at < end for at in times):
            continue
        judged = True
        reason = ("factory_delivery_without_legacy_slot" if item is None else
                  "factory_delivery_for_held_slot" if item.factory else "unexpected_factory_delivery")
        mismatches.append(Mismatch(channel_id=channel_id, legacy_id=item.legacy_id if item else None, factory_id=slot_id,
                                   reason=reason))
    return mismatches, compared, working.ownership_sha256() if judged else None


def _compare_day(tenant: Tenant, day: date, source: Path, store: Store, capture: Capture, baseline: str,
                 working: Working | None) -> DayMatch:
    start = datetime.combine(day, time.min, tzinfo=KYIV).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=KYIV).astimezone(timezone.utc)
    expected, mismatches, planned, report = _legacy_posts(tenant, source, start, end, Path(capture.media_root), working)
    visible_orphans = {(m.legacy_id, m.channel_id) for m in mismatches if m.reason == "receipt_without_legacy_slot"}
    mismatches.extend(Mismatch(channel_id=channel, legacy_id=legacy, reason="receipt_without_legacy_slot")
                      for legacy, channel, orphan_day in capture.orphans
                      if orphan_day == day.isoformat() and (legacy, channel) not in visible_orphans)
    factory = _factory_posts(tenant, store, start, end, {key for key, item in planned.items() if item.factory})
    compared = []
    for channel in sorted(expected.keys() | factory.keys()):
        found, pairs = _compare_channel(expected.get(channel, []), factory.get(channel, []))
        mismatches.extend(found)
        for legacy, actual in pairs:
            _, text, media = legacy.content or (None, None, None)
            compared.append(Compared(channel_id=channel, legacy_id=legacy.legacy_id, factory_id=actual.slot_id,
                                     text_sha256=text, media_sha256=media))
    ownership = None
    if working:
        found, proven, ownership = _factory_owned(tenant, working, planned, report, start, end)
        mismatches.extend(found)
        compared.extend(proven)
    return DayMatch(day=day, matched=not mismatches, mismatches=mismatches, captured_at=capture.time(),
                    evidence_version=MATCH_VERSION, baseline_sha256=baseline, compared=compared,
                    ownership_sha256=ownership)


def _sidecars(db: Path) -> list[str]:
    return [suffix for suffix in SIDECARS if db.with_name(db.name + suffix).exists()]


def _backup(live: Path, copy: Path) -> None:
    before = _sidecars(live)
    try:
        # No immutable: the tick may write now, and an immutable reader ignores the WAL.
        with (closing(sqlite3.connect(live.as_uri() + "?mode=ro", uri=True, timeout=2)) as source,
              closing(sqlite3.connect(copy)) as target):
            source.execute("PRAGMA query_only=ON")
            # Take the read lock here, under the timeout: backup() itself retries a busy database without end.
            source.execute("BEGIN")
            source.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            source.backup(target)
    finally:
        if set(_sidecars(live)) - set(before):
            # A read-only connection cannot remove the WAL files SQLite created for it; the last regular close does.
            # While a writer is connected this close is not the last one, and SQLite keeps the files for the writer.
            with (suppress(sqlite3.Error),
                  closing(sqlite3.connect(live.as_uri() + "?mode=rw", uri=True, timeout=0)) as last):
                last.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    log.info("factory database sidecars before=%s after=%s", ",".join(before) or "none",
             ",".join(_sidecars(live)) or "none")


@contextmanager
def _open_working(tenant: Tenant, live: Path, shadow: Path, folder: Path) -> Iterator[Working]:
    """The working database copied beside the snapshot; the read leaves no new file beside the live one."""
    folder = folder.resolve()
    if not live.is_file():
        raise ValueError("factory database file does not exist")
    if live.samefile(shadow):
        raise ValueError("factory database is the shadow database")
    if folder == live.parent:
        raise ValueError("snapshot is in the directory of the factory database")
    handle, name = tempfile.mkstemp(dir=folder, prefix="factory-", suffix=".db")
    os.close(handle)
    copy = Path(name)
    try:
        try:
            _backup(live, copy)
            store = Store(copy, read_only=True)
        except sqlite3.Error as exc:
            raise ValueError("cannot read the factory database") from exc
        with store:
            try:
                row = store.db.execute("SELECT config FROM tenant WHERE tenant_slug=?", (tenant.slug,)).fetchone()
                if row is None:
                    raise ValueError("tenant is not registered in the factory database")
                schedule = Schedule.model_validate(json.loads(row["config"])["schedule"])
                owners = {channel.id: store.publisher_history(tenant.slug, channel.id) for channel in tenant.channels}
                for channel_id, history in owners.items():
                    # Every YourHelp channel began with legacy: without that handoff no boundary tells whose a slot was.
                    if history.origin != ActivePublisher.LEGACY_YOURHELP:
                        raise ValueError(f"channel {channel_id} has no recorded handoff from legacy")
                deliveries = {(item.slot_id, item.channel_id): item for item in store.deliveries(tenant.slug)
                              if not is_imported_delivery_key(item.delivery_key)}
                slots = {slot_id: store.get_slot(tenant.slug, slot_id) for slot_id, _ in deliveries}
            except (sqlite3.Error, LookupError, TypeError) as exc:
                raise ValueError("cannot read the factory database") from exc
            yield Working(store, timedelta(minutes=schedule.max_lateness_minutes), owners, deliveries, slots)
    finally:
        for suffix in ("", *SIDECARS):
            copy.with_name(copy.name + suffix).unlink(missing_ok=True)


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _check_output(path: Path, source: Path, shadow: Path, live: Path | None) -> None:
    """Runs before the working database is opened: a refused run must not make SQLite create files beside it."""
    protected = snapshot_paths(source)
    for db in [shadow] + ([live] if live else []):
        protected.extend(db.with_name(db.name + suffix) for suffix in ("", *SIDECARS, ".lock", ".refresh.lock"))
    for output in (path, _lock_path(path)):
        if any(output.resolve() == item.resolve() or
               (output.exists() and item.exists() and output.samefile(item)) for item in protected):
            raise ValueError("match output overlaps the database or snapshot")
    if live and path.parent == live.parent:
        raise ValueError("match output is in the directory of the factory database")


def match_days(tenant: Tenant, day: date | None, source: Path, db: Path, path: Path,
               factory_db: Path | None = None) -> list[DayMatch]:
    """Without the working database every slot is expected from legacy, as before a channel handoff."""
    if day is not None and day >= datetime.now(KYIV).date():
        raise ValueError("requested Kyiv day has not closed")
    try:
        with Store(db, read_only=True) as store:
            store.db.execute("BEGIN")
            if store.db.execute("SELECT 1 FROM tenant WHERE tenant_slug=?", (tenant.slug,)).fetchone() is None:
                raise ValueError("tenant is not registered in the shadow database")
            capture = Capture.from_db(store.db)
            days = covered_days(capture.time())
            if day is not None and day not in days:
                if day > days[-1]:
                    raise ValueError("requested Kyiv day had not closed when the snapshot was captured")
                raise ValueError("YourHelp capture does not cover the requested Kyiv day")
            capture.verify(source)
            path, live = path.resolve(), factory_db.resolve() if factory_db else None
            _check_output(path, source, store.path, live)
            with nullcontext() if live is None else _open_working(tenant, live, db, source.parent) as working:
                return _record_days(tenant, day, days, source, store, path, capture, working)
    except sqlite3.Error as exc:
        raise ValueError("cannot read the shadow database") from exc


def _record_days(tenant: Tenant, day: date | None, days: list[date], source: Path, store: Store, path: Path,
                 capture: Capture, working: Working | None) -> list[DayMatch]:
    with _lock_path(path).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            before = path.read_bytes()
            history = HISTORY.validate_json(before)
        except FileNotFoundError:
            before = b""
            history = []
        except ValidationError as exc:
            raise ValueError("invalid match state") from exc
        by_day = {row.day: row for row in history}
        selected = [day] if day is not None else days
        baseline = shabbat.fingerprint(shabbat.baseline())
        for selected_day in selected:
            result = _compare_day(tenant, selected_day, source, store, capture, baseline, working)
            existing = by_day.get(selected_day)
            # Daily runs cannot erase a recorded mismatch. Explicit review can replace that day.
            if day is None and existing and existing.mismatches:
                new_mismatches = [m for m in result.mismatches if m not in existing.mismatches]
                if not new_mismatches:
                    continue
                result.mismatches = existing.mismatches + new_mismatches
            by_day[selected_day] = result
        capture.verify(source)
        if shabbat.fingerprint(shabbat.baseline()) != baseline:  # every post reads the places file again
            raise ValueError("the platform Shabbat baseline changed during the comparison, run it again")
        history = [by_day[day] for day in sorted(by_day)]
        previous = None
        for row in history:
            row.matched = bool(row.captured_at and row.evidence_version == MATCH_VERSION and not row.mismatches)
            adjacent_streak = previous.streak if previous and (row.day - previous.day).days == 1 else 0
            row.streak = adjacent_streak + 1 if row.matched else 0
            previous = row

        updated = HISTORY.dump_json(history, indent=2, exclude_none=True) + b"\n"
        if updated != before:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as staged:
                temp_path = Path(staged.name)
                try:
                    staged.write(updated)
                    staged.flush()
                    os.fsync(staged.fileno())
                    os.replace(temp_path, path)
                finally:
                    temp_path.unlink(missing_ok=True)
        # A retry after a failed directory sync may already see the renamed file.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return [by_day[d] for d in selected]
