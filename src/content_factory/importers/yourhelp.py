"""YourHelp's plan plus the receipts written by slots.py and delivery.py."""

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..models import State
from .common import (CHANNEL_TYPES, VIDEO, Receipt, Report, entry_from_plan, identifier, journal_rows,
                     merge_receipts, read_json, read_receipts, strings, time_at)

KYIV = ZoneInfo("Europe/Kyiv")
PROTECTED_DONOR = re.compile(r"(?:^|[-_ ])ND[-_ ]?0?(?:8|9|15)(?!\d)", re.IGNORECASE)


def _progress_receipt(at: datetime, status: str, progress: dict) -> Receipt | None:
    # Telegram may have sent just one piece. An Instagram media_id follows media_publish.
    public = {key: progress[key] for key in ("message_ids", "media_id") if progress.get(key)}
    container = progress.get("container")
    if (status == "confirmed" and (public or not container)) or public.get("media_id"):
        return Receipt(at, public)
    if public or status in ("unknown", "confirmed"):
        fields = {"container": container} if container else {}
        return Receipt(at, fields | public, State.UNKNOWN)
    return None


def _state_receipts(row: dict, state: dict) -> dict[str, Receipt]:
    if not state:
        return {}
    delivery = state.get("delivery") or {}
    at = time_at(state.get("ts") or delivery.get("anchor") or row.get("at"), KYIV)
    receipts = read_receipts(state.get("result"), at)
    for channel, record in (delivery.get("channels") or {}).items():
        if channel not in CHANNEL_TYPES or not isinstance(record, dict):
            continue
        receipt = _progress_receipt(at, record.get("status", ""), record.get("progress") or {})
        if receipt is not None:
            merge_receipts(receipts, {channel: receipt})
    if state.get("status") == "posted":
        successful = state.get("successful_channels") or []
        if not receipts and not successful:
            # Old state sometimes records only the slot outcome.
            channels = strings(row.get("channels"), "channels")
            certainty = State.PUBLISHED if len(channels) == 1 else State.UNKNOWN
            receipts.update({channel: Receipt(at, {}, certainty) for channel in channels if channel in CHANNEL_TYPES})
        for channel in successful:
            if channel in CHANNEL_TYPES:
                receipts.setdefault(channel, Receipt(at, {}))
    return receipts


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
            video_story = urls and Path(urlsplit(urls[0]).path).suffix.lower() in VIDEO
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


def read_yourhelp(source: Path, *, state_path: Path | None = None, journal_path: Path | None = None,
                  now: datetime | None = None) -> Report:
    now = datetime.now(timezone.utc) if now is None else now
    rows = read_json(source, list)
    report = Report()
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
    journal_seen = set()
    if journal_path is not None:
        for record in journal_rows(journal_path):
            try:
                legacy_id = identifier(record)
                at = time_at(record.get("ts"), KYIV)
            except ValueError:
                report.warnings.append("ignored malformed YourHelp journal record")
                continue
            journal_seen.add(legacy_id)
            merge_receipts(journal[legacy_id], read_receipts(record.get("result"), at))
            channel = record.get("ch")
            progress = record.get("progress") or {}
            if isinstance(channel, str) and channel in CHANNEL_TYPES and isinstance(progress, dict):
                receipt = _progress_receipt(at, record.get("event", ""), progress)
                if receipt is not None:
                    merge_receipts(journal[legacy_id], {channel: receipt})

    seen = set()
    for row in rows:
        try:
            legacy_id = identifier(row)
            if legacy_id in seen:
                report.skipped["duplicate plan id"] += 1
                continue
            saved = state.get(legacy_id, {})
            if not isinstance(saved, dict):
                raise ValueError("invalid legacy state")
            receipts = dict(journal.get(legacy_id, {}))
            inline = row if row.get("status") or row.get("result") else {}
            merge_receipts(receipts, _state_receipts(row, saved | inline))
            if not receipts:
                if saved or legacy_id in journal_seen or row.get("status") not in (None, "pending", "planned"):
                    report.skipped["legacy state without a publication receipt"] += 1
                    continue
                ask = row.get("ask")
                if (ask is not None and ask is not False) or PROTECTED_DONOR.search(legacy_id):
                    report.skipped["held for manual approval"] += 1
                    continue
                if time_at(row.get("at"), KYIV) <= now:
                    report.skipped["past plan entry without a publication receipt"] += 1
                    continue
            entry = entry_from_plan(row, source.parent, KYIV, _media(row, receipts), receipts)
            entry.variants = {key: row[key] for key in ("tg_caption", "fb_feed_video") if key in row}
            if "tg_urls" in row and (not receipts or "tgcamp" in receipts or "tg" in receipts):
                entry.variants["tg_urls"] = row["tg_urls"]
        except (ValueError, TypeError, AttributeError) as exc:
            report.skipped[str(exc) if isinstance(exc, ValueError) else "malformed plan entry or state"] += 1
            continue
        seen.add(legacy_id)
        report.entries.append(entry)
    return report
