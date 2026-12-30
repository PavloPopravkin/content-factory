"""The WWG autopost receipt journal and current plan."""

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import (Receipt, Report, entry_from_plan, identifier, journal_rows, merge_receipts, read_json,
                     read_receipts, strings, time_at)

CHICAGO = ZoneInfo("America/Chicago")


def _shared_media(row: dict) -> list[str]:
    files = list(strings(row.get("files", []), "files"))
    for field in ("video", "file", "poster", "video_end_image"):
        if row.get(field) is not None:
            files.extend(strings([row[field]], field))
    return files


def _history_media(row: dict, channels: dict[str, Receipt], channel_files: dict) -> list[str]:
    # The legacy engine sends a poster or the first slide to Google Business Profile.
    if row.get("kind") == "video":
        fields = dict.fromkeys("poster" if channel == "gbp" else "video" for channel in channels)
        return [path for field in fields if row.get(field) is not None for path in strings([row[field]], field)]
    if row.get("kind") == "slides":
        slides = strings(row.get("slides", []), "slides")
        return slides[:1] if set(channels) == {"gbp"} else slides
    files = _shared_media(row) if channels.keys() - channel_files.keys() else []
    for items in channel_files.values():
        files.extend(strings(items, "channel_files"))
    return files


def _entry(row: dict, parent: Path, receipts: dict[str, Receipt]):
    channel_files = row.get("channel_files") or {}
    if not isinstance(channel_files, dict):
        raise ValueError("invalid channel_files")
    if receipts:
        channel_files = {channel: channel_files[channel] for channel in receipts if channel in channel_files}
        media = _history_media(row, receipts, channel_files)
    else:
        media = _shared_media(row)
        for items in channel_files.values():
            media.extend(strings(items, "channel_files"))
        media.extend(strings(row.get("slides", []), "slides"))
    entry = entry_from_plan(row, parent, CHICAGO, media, receipts)
    entry.variants = {key: row[key] for key in ("ig_caption", "gbp_summary") if key in row}
    if "channel_files" in row:
        entry.variants["channel_files"] = channel_files
    return entry


def read_autopost(source: Path, *, now: datetime | None = None) -> Report:
    now = datetime.now(timezone.utc) if now is None else now
    is_journal = source.suffix.lower() == ".jsonl"
    plan = source.with_name("slots.json") if is_journal else source
    journal = source if is_journal else source.with_name("posted.jsonl")
    rows = read_json(plan, list) if not is_journal or plan.exists() else []
    report = Report()
    plan_by_id = {row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)}
    journal_by_id = {}
    attempted = set()
    if is_journal or journal.exists():
        for row in journal_rows(journal):
            try:
                legacy_id = identifier(row)
                attempted.add(legacy_id)
                at = time_at(row.get("ts"), CHICAGO)
                receipts = read_receipts(row.get("result"), at)
                if not receipts:
                    raise ValueError("journal entry without a publication receipt")
                if legacy_id in journal_by_id:
                    merge_receipts(journal_by_id[legacy_id][1], receipts)
                    report.skipped["journal follow-up for the same slot"] += 1
                    continue
                journal_by_id[legacy_id] = (row, receipts)
            except ValueError as exc:
                report.skipped[str(exc)] += 1
    else:
        report.warnings.append("publication journal unavailable; past plan entries need a receipt")

    for legacy_id, (row, receipts) in journal_by_id.items():
        try:
            entry = _entry(plan_by_id.get(legacy_id, {}) | {"id": legacy_id, "kind": row.get("kind")}, plan.parent, receipts)
        except ValueError:
            try:
                entry = _entry(row, plan.parent, receipts)
            except ValueError as exc:
                report.skipped[str(exc)] += 1
                continue
            report.warnings.append("ignored malformed plan metadata for a journal receipt")
            entry.planned_channels = None  # fallback row is from the journal, not the plan
        report.entries.append(entry)

    seen = set()
    for row in rows:
        try:
            legacy_id = identifier(row)
            if legacy_id in attempted:
                report.skipped["plan entry covered by journal"] += 1
                continue
            if legacy_id in seen:
                report.skipped["duplicate plan id"] += 1
                continue
            if row.get("status") not in (None, "pending", "planned"):
                report.skipped["legacy state without a publication receipt"] += 1
                continue
            if time_at(row.get("at"), CHICAGO) <= now:
                report.skipped["past plan entry without a publication receipt"] += 1
                continue
            entry = _entry(row, plan.parent, {})
        except ValueError as exc:
            report.skipped[str(exc)] += 1
            continue
        seen.add(legacy_id)
        report.entries.append(entry)
    return report
