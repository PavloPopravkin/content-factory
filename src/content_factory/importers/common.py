from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from ..config import Tenant
from ..models import (ActivePublisher, Asset, AssetOrigin, ChannelContent, Delivery, Kind, Part, Slot, State, TenantKind,
                      imported_delivery_key, telegram_message_id, telegram_receipt_fields)
from ..storage import LegacyOwnershipError, Store, require_legacy_publishers

KINDS = {"photos": Kind.POST, "post": Kind.POST, "carousel": Kind.POST, "slides": Kind.POST,
         "reel": Kind.REEL, "video": Kind.REEL, "story": Kind.STORY}
CHANNEL_TYPES = {"fb": "fb_page", "ig": "ig", "tgcamp": "tg_channel", "tg": "tg_channel",
                 "gbp": "gmb", "yt": "yt", "tt": "tiktok", "tiktok": "tiktok"}
PART_KINDS = {"post_id": "post", "video_id": "video", "photo_id": "photo", "media_id": "media",
              "message_id": "message", "message_ids": "message", "story_id": "story", "story_ids": "story",
              "id": "post", "name": "post"}
VIDEO = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
# One event_log row per applied import. The plan page dates a shadow plan's snapshot from the newest one.
IMPORT_RUN_EVENT = "legacy_import_run"


@dataclass
class Receipt:
    at: datetime
    fields: dict[str, Any]
    state: State = State.PUBLISHED


@dataclass
class Entry:
    legacy_id: str
    at: datetime
    kind: Kind
    channels: list[str]
    caption: str
    media: list[str]
    receipts: dict[str, Receipt] = field(default_factory=dict)
    variants: dict[str, Any] = field(default_factory=dict)
    # Channel token -> (own caption, own media sources, each a subset of `media`); None inherits.
    contents: dict[str, tuple[str | None, list[str] | None]] = field(default_factory=dict)
    planned_channels: list[str] | None = None  # original plan targets, for the history view only


@dataclass
class Report:
    entries: list[Entry] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    warnings: list[str] = field(default_factory=list)
    added: int = 0
    existing: int = 0
    refreshed: int = 0
    kept: dict[str, str] = field(default_factory=dict)  # slot ID -> why a refresh left it, or a part of it, as it was

    @property
    def published(self) -> int:
        return sum(bool(entry.receipts) for entry in self.entries)

    @property
    def planned(self) -> int:
        return len(self.entries) - self.published

    @property
    def total(self) -> int:
        return len(self.entries) + sum(self.skipped.values())


def read_json(path: Path, expected: type) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, expected):
        raise ValueError(f"{path}: expected a JSON {expected.__name__}")
    return data


def journal_rows(path: Path):
    with path.open(encoding="utf-8") as file:
        for line in file:
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                yield None


def identifier(row: Any) -> str:
    if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip():
        return row["id"]
    raise ValueError("missing or invalid id")


def time_at(value: Any, timezone: ZoneInfo) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("missing or invalid timestamp")
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("missing or invalid timestamp") from None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone)


def strings(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"invalid {field_name}")
    return value


def reference(value: str, parent: Path) -> str:
    if value.startswith(("http://", "https://")):
        if not urlsplit(value).hostname:
            raise ValueError("invalid media URL")
        return value
    return os.path.abspath(parent / value)


def entry_from_plan(row: dict, parent: Path, timezone: ZoneInfo, media: list[str],
                    receipts: dict[str, Receipt]) -> Entry:
    kind = KINDS.get(str(row.get("kind")))
    if kind is None:
        raise ValueError("unsupported kind")
    # Historical slots contain only channels with a receipt, so an incomplete legacy post has no sendable remainder.
    channels = list(receipts) if receipts else strings(row.get("channels"), "channels")
    if not channels or len(set(channels)) != len(channels) or not set(channels) <= CHANNEL_TYPES.keys():
        raise ValueError("missing, duplicate or unsupported channels")
    caption = row.get("caption", row.get("tg_caption", ""))
    if not isinstance(caption, str):
        raise ValueError("invalid caption")
    at = min(receipt.at for receipt in receipts.values()) if receipts else time_at(row.get("at"), timezone)
    planned_channels = None
    raw_channels = row.get("channels")
    if isinstance(raw_channels, list) and all(isinstance(item, str) and item in CHANNEL_TYPES for item in raw_channels):
        if raw_channels and len(set(raw_channels)) == len(raw_channels):
            planned_channels = raw_channels
    return Entry(identifier(row), at, kind, channels, caption,
                 list(dict.fromkeys(reference(value, parent) for value in media)), receipts,
                 planned_channels=planned_channels)


def _external_ids(value: Any):
    return (item for item in (value if isinstance(value, list) else [value])
            if isinstance(item, (int, str)) and not isinstance(item, bool) and str(item).strip())


def _public_receipt_url(value: Any, provider: str) -> bool:
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if url.scheme != "https" or not host or url.netloc.lower() not in {host, f"{host}:443"}:
            return False
    except ValueError:
        return False
    if provider == "ig" and host in {"instagram.com", "www.instagram.com"}:
        return bool(re.fullmatch(r"/(?:p|reels?)/[\w-]+/?|/stories/[\w.]+/[0-9]+/?", url.path, re.ASCII))
    if provider == "tg_channel" and host == "t.me":
        return bool(re.fullmatch(r"/(?:s/)?[A-Za-z][A-Za-z0-9_]*/[1-9][0-9]*/?", url.path))
    if provider == "fb_page" and host in {"facebook.com", "www.facebook.com", "m.facebook.com"}:
        if re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/(?:posts|videos)|reel)/[A-Za-z0-9_]+/?", url.path):
            return True
        key = {"/watch": "v", "/permalink.php": "story_fbid", "/story.php": "story_fbid",
               "/photo.php": "fbid"}.get(url.path.rstrip("/"))
        return bool(key and re.fullmatch(r"[A-Za-z0-9_]+", parse_qs(url.query).get(key, [""])[0]))
    return False


def public_ids(fields: dict[str, Any], provider: str) -> Iterator[int | str]:
    keys = {"ig": ("media_id", "id", "story_id", "story_ids"),
            "fb_page": ("post_id", "id", "video_id", "photo_id", "story_id", "story_ids"),
            "tg_channel": ("message_id", "message_ids")}.get(provider, PART_KINDS)
    ids = (item for key in keys for item in _external_ids(fields.get(key)))
    return (item for item in ids if telegram_message_id(item)) if provider == "tg_channel" else ids


def has_public_receipt(fields: Any, provider: str) -> bool:
    if not isinstance(fields, dict) or fields.get("error"):
        return False
    if provider == "tg_channel":
        for key in ("message_id", "message_ids"):
            if key in fields:
                ids = fields[key] if isinstance(fields[key], list) else [fields[key]]
                if not ids or not all(telegram_message_id(item) for item in ids):
                    return False
    return (any((item > 0 if isinstance(item, int) else re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*", item))
                for item in public_ids(fields, provider))
            or any(_public_receipt_url(fields.get(key), provider) for key in ("url", "permalink")))


def read_receipts(result: Any, at: datetime, *, channel: str | None = None,
                  for_match: bool = False) -> dict[str, Receipt]:
    if not isinstance(result, dict):
        return {}
    receipts = {}
    for name, fields in result.items():
        if name not in CHANNEL_TYPES or (channel is not None and name != channel):
            continue
        if not isinstance(fields, dict) or not fields or fields.get("error"):
            continue
        provider = CHANNEL_TYPES[name]
        public = (has_public_receipt(fields, provider) if for_match or provider == "tg_channel"
                  else any(fields.get(key) for key in (*PART_KINDS, "url", "permalink")))
        invalid_telegram_receipt = provider == "tg_channel" and ("message_id" in fields or "message_ids" in fields)
        if not public and not fields.get("container") and not invalid_telegram_receipt:
            continue
        state = State.PUBLISHED
        if (not public or (name == "gbp" and fields.get("state") not in (None, "LIVE"))
                or (name in {"tt", "tiktok"} and fields.get("note") and not fields.get("url"))):
            state = State.UNKNOWN
        receipts[name] = Receipt(at, telegram_receipt_fields(fields) if provider == "tg_channel" else fields, state)
    return receipts


def merge_receipts(target: dict[str, Receipt], incoming: dict[str, Receipt], *, confirmation_time: bool = False) -> None:
    for channel, receipt in incoming.items():
        previous = target.get(channel)
        if previous is not None:
            # Follow-up journal rows may add ids or a permalink to a receipt already present in state.
            fields = previous.fields | {key: value for key, value in receipt.fields.items() if value not in (None, "")}
            if CHANNEL_TYPES.get(channel) == "tg_channel":
                ids = dict.fromkeys(str(item) for source in (previous, receipt)
                                    for item in public_ids(source.fields, "tg_channel"))
                if ids and set(ids) != {str(item) for item in public_ids(fields, "tg_channel")}:
                    fields = {key: value for key, value in fields.items() if key != "message_id"}
                    fields["message_ids"] = list(ids)
            state = State.PUBLISHED if State.PUBLISHED in (previous.state, receipt.state) else receipt.state
            at = min(previous.at, receipt.at)
            if confirmation_time and previous.state != receipt.state:
                at = previous.at if previous.state == State.PUBLISHED else receipt.at
            receipt = Receipt(at, fields, state)
        target[channel] = receipt


def legacy_channel_id(tenant: Tenant, token: str) -> str:
    matches = [channel.id for channel in tenant.channels if channel.type == CHANNEL_TYPES[token]]
    for preferred in (token, f"{tenant.slug}-{token}"):
        if preferred in matches:
            return preferred
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"missing or ambiguous tenant channel {token}")


def _parts(delivery: Delivery, fields: dict[str, Any]) -> list[Part]:
    parts = []
    url = fields.get("url") or fields.get("permalink")
    for key, kind in PART_KINDS.items():
        for external_id in _external_ids(fields.get(key)):
            if kind == "message" and not telegram_message_id(external_id):
                continue
            parts.append(Part(tenant_slug=delivery.tenant_slug, delivery_id=delivery.id, kind=kind,
                              external_id=str(external_id), url=url if isinstance(url, str) else None))
    return parts


def _media_kind(source: str) -> str:
    path = urlsplit(source).path if source.startswith(("http://", "https://")) else source
    return "video" if Path(path).suffix.lower() in VIDEO else "photo"


def legacy_channels(tenant: Tenant, entry: Entry) -> dict[str, str]:
    channel_ids = {token: legacy_channel_id(tenant, token) for token in entry.channels}
    if len(set(channel_ids.values())) != len(channel_ids):
        raise ValueError("legacy channels map to the same tenant channel")
    return channel_ids


def legacy_slot(tenant: Tenant, importer: str, entry: Entry, channel_ids: dict[str, str]) -> tuple[Slot, list[Asset]]:
    slug = tenant.slug
    slot_id = str(uuid5(NAMESPACE_URL, f"content-factory:{slug}:legacy:{importer}:{entry.legacy_id}"))
    assets = [
        Asset(id=str(uuid5(NAMESPACE_URL, f"{slot_id}:{source}")), tenant_slug=slug, source=source,
              kind=_media_kind(source),
              origin=AssetOrigin.HISTORY if entry.receipts else AssetOrigin.IMPORT,
              captured_at=entry.at if entry.receipts else None,
              meta={"legacy_id": entry.legacy_id, "legacy_importer": importer})
        for source in entry.media
    ]
    by_source = {a.source: a.id for a in assets}
    content = {channel_ids[token]: ChannelContent(
        caption=caption, media_ids=None if media is None else [by_source[source] for source in media])
        for token, (caption, media) in entry.contents.items()}
    slot = Slot(id=slot_id, tenant_slug=slug, at=entry.at, kind=entry.kind, caption=entry.caption,
                channel_ids=list(channel_ids.values()), media_ids=[a.id for a in assets], channel_content=content)
    return slot, assets


def read_channel_owners(path: Path, tenant: str) -> dict[str, ActivePublisher]:
    uri = f"{path.as_uri()}?mode=ro"
    # A checkpointed database needs no WAL sidecars. Keep normal WAL reads for an active writer.
    if not path.with_name(path.name + "-wal").exists():
        uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(channel)")}
            if not columns:
                return {}
            # Migration 003 assigns factory to channels already in the database.
            owner_column = "active_publisher" if "active_publisher" in columns else "'factory'"
            rows = db.execute(f"SELECT id, {owner_column} FROM channel WHERE tenant_slug=?", (tenant,))
            return {channel: ActivePublisher(owner) for channel, owner in rows}
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read channel owners from database: {exc}") from exc


def process_report(tenant: Tenant, importer: str, report: Report, *, store: Store | None = None,
                   owners: dict[str, ActivePublisher] | None = None, refresh: bool = False) -> None:
    """`refresh` also brings the text and media of already imported pending slots up to the plan."""
    preview_owners = {channel.id: channel.active_publisher for channel in tenant.channels}
    if owners is not None:
        preview_owners.update(owners)
    accepted = []
    for entry in report.entries:
        # Previous behaviour: planned slots import with an audit row when the tenant is manual or the kind
        # requires approval. Only YourHelp (charity, auto, kind not requiring approval) imports without one.
        requires_approval = tenant.approval.mode == "manual" or entry.kind in tenant.approval.require_for_kinds
        no_audit_exception = (importer == "yourhelp" and tenant.kind == TenantKind.CHARITY
                              and not requires_approval)
        audit_approval = not entry.receipts and requires_approval
        try:
            channel_ids = legacy_channels(tenant, entry)
            if not entry.receipts:
                if not requires_approval and not no_audit_exception:
                    raise ValueError("planned import needs a tenant approval policy for this kind")
                if store is None:
                    require_legacy_publishers((preview_owners[channel] for channel in channel_ids.values()), importer)
        except ValueError as exc:
            report.skipped[str(exc)] += 1
            continue
        if store is None:
            accepted.append(entry)
            continue
        slug = tenant.slug
        slot, assets = legacy_slot(tenant, importer, entry, channel_ids)
        if refresh and not entry.receipts:
            outcome = store.refresh_legacy_slot(slot, assets, importer=importer)
            if outcome is not None:
                changed, reason = outcome
                report.existing += 1
                report.refreshed += changed
                if reason:
                    report.kept[slot.id] = reason
                accepted.append(entry)
                continue
        deliveries = []
        for token, receipt in entry.receipts.items():
            channel_id = channel_ids[token]
            delivery_key = imported_delivery_key(slug, slot.id, channel_id)
            delivery = Delivery(id=str(uuid5(NAMESPACE_URL, f"content-factory:{delivery_key}")),
                                tenant_slug=slug, slot_id=slot.id, channel_id=channel_id,
                                delivery_key=delivery_key, state=receipt.state,
                                external_ids=receipt.fields, created_at=receipt.at)
            deliveries.append((delivery, _parts(delivery, receipt.fields)))
        details = {"source": "import_legacy", "legacy_id": entry.legacy_id, "variants": entry.variants}
        planned_channels: set[str] = set()
        if deliveries and entry.planned_channels:
            try:
                targets = [legacy_channel_id(tenant, token) for token in entry.planned_channels]
                if len(set(targets)) == len(targets):
                    planned_channels = set(targets)
            except ValueError:
                # The receipt stays useful even if this tenant cannot identify one of the original targets.
                pass
        confirmed_channels = {channel_ids[token] for token, receipt in entry.receipts.items()
                              if receipt.state == State.PUBLISHED
                              and has_public_receipt(receipt.fields, CHANNEL_TYPES[token])}
        try:
            added = store.import_legacy_slot(slot, assets, deliveries, importer=importer, details=details,
                                             audit_approval=audit_approval, planned_channels=planned_channels,
                                             confirmed_channels=confirmed_channels)
        except LegacyOwnershipError as exc:
            report.skipped[str(exc)] += 1
            continue
        accepted.append(entry)
        if added:
            report.added += 1
        else:
            report.existing += 1
    report.entries = accepted
    # A run that wrote slots is recorded; re-applying the same snapshot leaves the database unchanged. A run that wrote
    # nothing is recorded only when no run of this importer is on record yet: an earlier run that saved its slots and
    # failed before this event must not leave the plan without a snapshot time forever.
    if store is not None and (report.added or report.refreshed or not store.db.execute(
            "SELECT 1 FROM event_log WHERE tenant_slug=? AND event=? AND json_extract(details,'$.importer')=? LIMIT 1",
            (tenant.slug, IMPORT_RUN_EVENT, importer)).fetchone()):
        store.event(tenant.slug, IMPORT_RUN_EVENT, slot_id=None, details={
            "importer": importer, "total": report.total, "published": report.published, "planned": report.planned,
            "skipped": sum(report.skipped.values()), "added": report.added, "existing": report.existing,
            **({"refreshed": report.refreshed, "kept": len(report.kept)} if refresh else {})})
