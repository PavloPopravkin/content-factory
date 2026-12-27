"""Compare a YourHelp snapshot with the shadow plan without publishing or changing SQLite.

Text and media are proven from two independent sides: `legacy_content` reads the raw plan row by the rules of the legacy
sender, the factory side is the stored slot as `Slot.for_channel` gives it to a publisher. Media files are not readable
from here, so the media hash covers the ordered list of references (type and path or URL), never the bytes: a file
replaced under the same name goes unnoticed.
"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, TypeAdapter, ValidationError

from . import shabbat
from .config import Tenant
from .importers.common import has_public_receipt, legacy_channel_id, legacy_channels, legacy_slot, read_json
from .importers.yourhelp import KYIV, read_yourhelp
from .models import IMPORTED_DELIVERY_PREFIX, Kind, Model, Slot, State
from .planner import admit, shabbat_violations
from .shadow_evidence import EXPECTED_SKIPS, Capture, covered_days, snapshot_paths
from .storage import Store, payload_hash, utc_text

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


class DayMatch(Model):
    day: date
    matched: bool
    mismatches: list[Mismatch]
    streak: int = 0
    captured_at: AwareDatetime | None = None
    evidence_version: int | None = None
    baseline_sha256: str | None = None  # the platform places this day was judged by (`shabbat.fingerprint`)
    compared: list[Compared] = Field(default_factory=list)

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


def _legacy_posts(tenant: Tenant, source: Path, start: datetime, end: datetime, media_root: Path
                  ) -> tuple[dict[str, list[Publication]], list[Mismatch]]:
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

    timeline = []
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
            own = slot.for_channel(channels[token])
            sent = [by_id[asset_id] for asset_id in own.media_ids]
            content = _expected_content(plan[entry.legacy_id], token, media_root)
            timeline.append((Publication(slot.id, channels[token], at, content,
                                         receipt.state if receipt else None, entry.legacy_id), own, sent))
    timeline.sort(key=lambda item: (item[0].at, item[0].slot_id, item[0].channel_id))

    expected: dict[str, list[Publication]] = defaultdict(list)
    mismatches = []
    history: dict[str, Slot] = {}
    attempts: list[tuple[str, str, datetime]] = []
    for post, slot, assets in timeline:
        if post.at >= start:
            expected[post.channel_id].append(post)
        candidate = slot.model_copy(update={"at": post.at})
        if post.at >= start:
            reasons = (shabbat_violations(post.at, tenant, "send", assets)
                       + admit(candidate, tenant, list(history.values()), channel_attempts=attempts))
            mismatches.extend(Mismatch(channel_id=post.channel_id, legacy_id=post.legacy_id,
                                       reason=f"policy:{reason}") for reason in reasons)
        if post.receipt == State.UNKNOWN:
            continue
        history.setdefault(post.slot_id, candidate)
        attempts.append((post.slot_id, post.channel_id, post.at))
    for legacy_id, receipts in report.missing_receipts.items():
        for token, at in receipts.items():
            if start <= at < end:
                mismatches.append(Mismatch(channel_id=legacy_channel_id(tenant, token), legacy_id=legacy_id,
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
    return expected, mismatches


def _factory_posts(tenant: Tenant, store: Store, start: datetime, end: datetime) -> dict[str, list[Publication]]:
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
        if receipt == State.PUBLISHED and not has_public_receipt(json.loads(external_ids), types.get(channel_id, "")):
            receipt = State.UNKNOWN
        if slot_id not in slots:
            slots[slot_id] = store.get_slot(tenant.slug, slot_id)
        own = slots[slot_id].for_channel(channel_id)
        content = _content(own.kind, own.caption, [(asset.kind, asset.source) for asset in store.media(own)])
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


def _compare_day(tenant: Tenant, day: date, source: Path, store: Store, capture: Capture, baseline: str) -> DayMatch:
    start = datetime.combine(day, time.min, tzinfo=KYIV).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=KYIV).astimezone(timezone.utc)
    expected, mismatches = _legacy_posts(tenant, source, start, end, Path(capture.media_root))
    visible_orphans = {(m.legacy_id, m.channel_id) for m in mismatches if m.reason == "receipt_without_legacy_slot"}
    mismatches.extend(Mismatch(channel_id=channel, legacy_id=legacy, reason="receipt_without_legacy_slot")
                      for legacy, channel, orphan_day in capture.orphans
                      if orphan_day == day.isoformat() and (legacy, channel) not in visible_orphans)
    factory = _factory_posts(tenant, store, start, end)
    compared = []
    for channel in sorted(expected.keys() | factory.keys()):
        found, pairs = _compare_channel(expected.get(channel, []), factory.get(channel, []))
        mismatches.extend(found)
        for legacy, actual in pairs:
            _, text, media = legacy.content or (None, None, None)
            compared.append(Compared(channel_id=channel, legacy_id=legacy.legacy_id, factory_id=actual.slot_id,
                                     text_sha256=text, media_sha256=media))
    return DayMatch(day=day, matched=not mismatches, mismatches=mismatches, captured_at=capture.time(),
                    evidence_version=MATCH_VERSION, baseline_sha256=baseline, compared=compared)


def match_days(tenant: Tenant, day: date | None, source: Path, db: Path, path: Path) -> list[DayMatch]:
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
            return _record_days(tenant, day, days, source, store, path, capture)
    except sqlite3.Error as exc:
        raise ValueError("cannot read the shadow database") from exc


def _record_days(tenant: Tenant, day: date | None, days: list[date], source: Path, store: Store, path: Path,
                 capture: Capture) -> list[DayMatch]:
    path = path.resolve()
    lock_path = path.with_name(path.name + ".lock")
    db = store.path
    protected = [db, *snapshot_paths(source)]
    protected.extend(db.with_name(db.name + suffix) for suffix in ("-wal", "-shm", "-journal", ".lock", ".refresh.lock"))
    for output in (path, lock_path):
        if any(output.resolve() == item.resolve() or
               (output.exists() and item.exists() and output.samefile(item)) for item in protected):
            raise ValueError("match output overlaps the database or snapshot")

    with lock_path.open("a") as lock:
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
            result = _compare_day(tenant, selected_day, source, store, capture, baseline)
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
