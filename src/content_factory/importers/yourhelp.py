"""YourHelp's plan plus the receipts written by slots.py and delivery.py."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..models import Kind, State
from .common import (CHANNEL_TYPES, VIDEO, Entry, Receipt, Report, entry_from_plan, has_public_receipt, identifier,
                     journal_rows, merge_receipts, read_json, read_receipts, reference, strings, time_at)

KYIV = ZoneInfo("Europe/Kyiv")
PROTECTED_DONOR = re.compile(r"(?:^|[-_ ])ND[-_ ]?0?(?:8|9|15)(?!\d)", re.IGNORECASE)


@dataclass
class YourHelpReport(Report):
    orphan_receipts: dict[str, dict[str, Receipt]] = field(default_factory=dict)
    missing_receipts: dict[str, dict[str, datetime]] = field(default_factory=dict)
    orphan_attempts: dict[str, dict[str | None, datetime]] = field(default_factory=dict)


def _progress_receipt(at: datetime, status: str, progress: dict, channel: str, *, for_match: bool) -> Receipt | None:
    # Telegram may have sent just one piece. An Instagram media_id follows media_publish.
    public = {key: progress[key] for key in ("message_ids", "media_id") if progress.get(key)}
    if for_match:
        public = {key: value for key, value in public.items() if has_public_receipt({key: value}, CHANNEL_TYPES[channel])}
    container = progress.get("container")
    if (status == "confirmed" and (public or (not for_match and not container))) or public.get("media_id"):
        return Receipt(at, public)
    if public or status in ("unknown", "confirmed") or (for_match and container):
        fields = {"container": container} if container else {}
        return Receipt(at, fields | public, State.UNKNOWN)
    return None


def _state_time(row: dict | None, state: dict, *, for_match: bool = True) -> datetime:
    delivery = state.get("delivery") or {}
    fallback = state.get("ts") or delivery.get("anchor") or (row and row.get("at"))
    if for_match and fallback is None:
        times = [time_at(record["ts"], KYIV) for channel, record in (delivery.get("channels") or {}).items()
                 if channel in CHANNEL_TYPES and isinstance(record, dict) and record.get("ts")]
        if times:
            return min(times)
    return time_at(fallback, KYIV)


def _state_receipts(row: dict | None, state: dict, *, for_match: bool) -> dict[str, Receipt]:
    if not state:
        return {}
    delivery = state.get("delivery") or {}
    at = _state_time(row, state, for_match=for_match)
    receipts = read_receipts(state.get("result"), at, for_match=for_match)
    # The anchor locates incomplete attempts. Only a timed confirmation dates a publication.
    has_state_time = for_match and bool(state.get("ts"))
    confirmed = set(receipts) if has_state_time else set()
    for channel, record in (delivery.get("channels") or {}).items():
        if channel not in CHANNEL_TYPES or not isinstance(record, dict):
            continue
        actual_time = for_match and record.get("ts")
        channel_at = time_at(record["ts"], KYIV) if actual_time else at
        status = record.get("status", "")
        receipt = _progress_receipt(channel_at, status, record.get("progress") or {}, channel,
                                    for_match=for_match)
        if actual_time and (status == "confirmed" or (receipt and receipt.state == State.PUBLISHED)):
            confirmed.add(channel)
            if channel in receipts:
                receipts[channel].at = channel_at
        if has_state_time and receipt and receipt.state == State.PUBLISHED:
            confirmed.add(channel)
        if receipt is not None:
            merge_receipts(receipts, {channel: receipt}, confirmation_time=for_match)
    if for_match:
        for channel in receipts.keys() - confirmed:
            receipts[channel].state = State.UNKNOWN
    if state.get("status") == "posted" and not for_match:
        successful = state.get("successful_channels") or []
        if not receipts and not successful and row is not None:
            # Old state sometimes records only the slot outcome.
            channels = strings(row.get("channels"), "channels")
            certainty = State.PUBLISHED if len(channels) == 1 else State.UNKNOWN
            receipts.update({channel: Receipt(at, {}, certainty) for channel in channels if channel in CHANNEL_TYPES})
        for channel in successful:
            if channel in CHANNEL_TYPES:
                receipts.setdefault(channel, Receipt(at, {}))
    return receipts


def _has_attempt(state: dict) -> bool:
    return bool(state.get("delivery") or state.get("result") or state.get("successful_channels")
                or state.get("status") not in (None, "pending", "planned"))


def _channel_attempts(row: dict | None, state: dict, journal: dict[str, datetime]) -> dict[str, datetime]:
    attempts = dict(journal)
    result = state.get("result")
    if isinstance(result, dict):
        for channel in CHANNEL_TYPES.keys() & result.keys():
            at = _state_time(row, state)
            attempts[channel] = min(at, attempts.get(channel, at))
    delivery = state.get("delivery") or {}
    for channel, record in (delivery.get("channels") or {}).items():
        if channel in CHANNEL_TYPES and isinstance(record, dict):
            at = time_at(record["ts"], KYIV) if record.get("ts") else _state_time(row, state)
            attempts[channel] = min(at, attempts.get(channel, at))
    return attempts


def _media(row: dict, receipts: dict[str, Receipt]) -> list[str]:
    urls = strings(row.get("urls", []), "urls")
    file = strings([row["file"]], "file") if row.get("file") is not None else []
    telegram = not receipts or "tgcamp" in receipts or "tg" in receipts
    tg_urls = strings(row.get("tg_urls", []), "tg_urls") if telegram else []
    if not receipts:
        return file + urls + tg_urls

    kind = row.get("kind")
    media = []
    if "fb" in receipts:
        if kind == "story":
            video_story = urls and _is_video(urls[0])
            media.extend(file if video_story else urls[:1])
        elif row.get("fb_feed_video"):
            media.extend(urls[:1])
        else:
            media.extend(file if kind == "reel" else urls)
    if "ig" in receipts:
        media.extend(urls[:1] if kind == "story" else urls)
    if telegram:
        media.extend(file if kind == "reel" else tg_urls or urls)
    return media


def _is_video(url: str) -> bool:
    return Path(urlsplit(url).path).suffix.lower() in VIDEO


def _legacy_content(row: dict, token: str) -> tuple[str, list[str]]:
    """Text and ordered media `slots.publish_channel` sends to this channel; an empty list where it needs a source."""
    kind, urls = row.get("kind"), row.get("urls") or []
    file = [row["file"]] if row.get("file") else []
    if token in ("tgcamp", "tg"):
        text = row.get("tg_caption") or row.get("caption") or ""
        if not isinstance(text, str):
            raise ValueError("invalid caption")
        return text.strip(), file if kind == "reel" else (row.get("tg_urls") or urls)[:10]
    text = row.get("caption", row.get("tg_caption", ""))
    if kind == "story":  # the story senders take no caption
        return "", file if token == "fb" and urls and _is_video(urls[0]) else urls[:1]
    if token == "fb":
        return text, urls[:1] if row.get("fb_feed_video") else file if kind == "reel" else urls
    return text, urls[:1] if kind == "reel" else urls


def _contents(row: dict, entry: Entry, parent: Path) -> dict[str, tuple[str | None, list[str] | None]]:
    """Per channel, only what differs from the shared content of a planned entry."""
    contents = {}
    for token in entry.channels:
        if token not in ("fb", "ig", "tgcamp", "tg"):
            continue  # slots.py sends nothing else
        text, sources = _legacy_content(row, token)
        media = list(dict.fromkeys(reference(value, parent) for value in sources))
        # Legacy fails on a reel, a story or a feed video without its source. Keep the shared media visible instead.
        broken = not media and (entry.kind != Kind.POST or row.get("fb_feed_video"))
        own = (None if text == entry.caption else text, None if broken or media == entry.media else media)
        if own != (None, None):
            contents[token] = own
    return contents


def planned_entry(row: dict, parent: Path) -> Entry:
    """What the import makes of a plan row nobody has sent yet."""
    entry = entry_from_plan(row, parent, KYIV, _media(row, {}), {})
    entry.contents = _contents(row, entry, parent)
    return entry


def read_yourhelp(source: Path, *, state_path: Path | None = None, journal_path: Path | None = None,
                  now: datetime | None = None, media_root: Path | None = None,
                  for_match: bool = False) -> YourHelpReport:
    now = datetime.now(timezone.utc) if now is None else now
    rows = read_json(source, list)
    report = YourHelpReport()
    if state_path is None:
        sibling = source.with_name("slots-state.json")
        state_path = sibling if sibling.exists() else None
    if journal_path is None:
        sibling = source.with_name("posted.jsonl")
        journal_path = sibling if sibling.exists() else None
    if state_path is None and journal_path is None:
        report.warnings.append("publication state and journal unavailable; past plan entries need a receipt")
    state = read_json(state_path, dict) if state_path else {}
    journal = defaultdict(dict)
    journal_times: dict[str, datetime] = {}
    journal_channels: dict[str, dict[str, datetime]] = defaultdict(dict)
    if journal_path is not None:
        for record in journal_rows(journal_path):
            try:
                legacy_id = identifier(record)
                at = time_at(record.get("ts"), KYIV)
            except ValueError:
                report.warnings.append("ignored malformed YourHelp journal record")
                continue
            result = record.get("result")
            channel = record.get("ch")
            progress = record.get("progress")
            if for_match and ((result is not None and not isinstance(result, dict))
                              or (channel is not None and not isinstance(channel, str))
                              or (progress is not None and not isinstance(progress, dict))):
                report.warnings.append("ignored malformed YourHelp journal record")
                continue
            journal_times[legacy_id] = min(at, journal_times.get(legacy_id, at))
            merge_receipts(journal[legacy_id], read_receipts(result, at, for_match=for_match),
                           confirmation_time=for_match)
            progress = progress or {}
            if for_match:
                tokens = CHANNEL_TYPES.keys() & (result.keys() if isinstance(result, dict) else ())
                if isinstance(channel, str) and channel in CHANNEL_TYPES:
                    tokens.add(channel)
                times = journal_channels[legacy_id]
                for token in tokens:
                    times[token] = min(at, times.get(token, at))
            if isinstance(channel, str) and channel in CHANNEL_TYPES and isinstance(progress, dict):
                receipt = _progress_receipt(at, record.get("event", ""), progress, channel, for_match=for_match)
                if receipt is not None:
                    merge_receipts(journal[legacy_id], {channel: receipt}, confirmation_time=for_match)

    seen = set()
    for row in rows:
        try:
            legacy_id = identifier(row)
            if legacy_id in seen:
                report.skipped["duplicate plan id"] += 1
                continue
            if for_match:
                seen.add(legacy_id)
            saved = state.get(legacy_id, {})
            if not isinstance(saved, dict):
                raise ValueError("invalid legacy state")
            receipts = dict(journal.get(legacy_id, {}))
            inline = row if row.get("status") or row.get("result") else {}
            combined = saved | inline
            state_receipts = _state_receipts(row, combined, for_match=for_match)
            merge_receipts(receipts, state_receipts, confirmation_time=for_match)
            attempted = legacy_id in journal_times or (
                _has_attempt(combined) if for_match else
                bool(saved) or row.get("status") not in (None, "pending", "planned"))
            if for_match and (attempted or receipts):
                channels = strings(row.get("channels"), "channels")
                if not channels or len(set(channels)) != len(channels) or not set(channels) <= CHANNEL_TYPES.keys():
                    raise ValueError("missing, duplicate or unsupported channels")
                missing = set(channels) - receipts.keys()
                if missing:
                    channel_times = _channel_attempts(row, combined, journal_channels.get(legacy_id, {}))
                    attempt_at = journal_times.get(legacy_id) or _state_time(row, combined)
                    report.missing_receipts[legacy_id] = {
                        channel: channel_times.get(channel, attempt_at) for channel in sorted(missing)}
            if not receipts:
                if attempted:
                    report.skipped["legacy state without a publication receipt"] += 1
                    continue
                ask = row.get("ask")
                if (ask is not None and ask is not False) or PROTECTED_DONOR.search(legacy_id):
                    report.skipped["held for manual approval"] += 1
                    continue
                if time_at(row.get("at"), KYIV) <= now:
                    report.skipped["past plan entry without a publication receipt"] += 1
                    continue
            parent = media_root or source.parent
            entry = (entry_from_plan(row, parent, KYIV, _media(row, receipts), receipts) if receipts
                     else planned_entry(row, parent))
            entry.variants = {key: row[key] for key in ("tg_caption", "fb_feed_video") if key in row}
            if "tg_urls" in row and (not receipts or "tgcamp" in receipts or "tg" in receipts):
                entry.variants["tg_urls"] = row["tg_urls"]
        except (ValueError, TypeError, AttributeError) as exc:
            report.skipped[str(exc) if isinstance(exc, ValueError) else "malformed plan entry or state"] += 1
            continue
        seen.add(legacy_id)
        report.entries.append(entry)
    if for_match:
        # A disappeared plan row cannot supply content, but its receipts still count as evidence.
        plan_ids = {row["id"] for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)}
        for legacy_id in sorted((state.keys() | journal.keys()) - plan_ids):
            receipts = dict(journal.get(legacy_id, {}))
            saved = state.get(legacy_id)
            try:
                if legacy_id in state and not isinstance(saved, dict):
                    raise ValueError("invalid legacy state")
                fallback = journal_times.get(legacy_id)
                if saved and _has_attempt(saved):
                    state_receipts = _state_receipts(None, saved, for_match=True)
                    merge_receipts(receipts, state_receipts, confirmation_time=True)
                    fallback = fallback or _state_time(None, saved)
                attempts = _channel_attempts(None, saved or {}, journal_channels.get(legacy_id, {}))
                unresolved = {channel: attempts[channel] for channel in sorted(attempts.keys() - receipts.keys())}
                if unresolved:
                    report.orphan_attempts[legacy_id] = unresolved
                elif not receipts and fallback is not None:
                    report.orphan_attempts[legacy_id] = {None: fallback}
            except (ValueError, TypeError, AttributeError):
                report.warnings.append("ignored malformed YourHelp state for a missing plan row")
            if receipts:
                report.orphan_receipts[legacy_id] = receipts
    return report
