"""Read-only screen models, kept separate so displaying a post never repairs or pins it.

Models are plain dictionaries (nested rows too), except the frozen TenantSummary and
ShabbatBanner. Every public builder takes the session's tenant slug. Dates in models
are aware datetimes; slot rows expose approval/hash/shabbat consistently on all screens.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from .. import shabbat
from ..config import Tenant
from ..curator.runner import BOT_ATTEMPT_SUFFIX, BOT_BATCH_PREFIX
from ..health import TICK_SERVICE, HealthConfig
from ..importers.common import IMPORT_RUN_EVENT
from ..library import catalog
from ..models import Asset, AssetOrigin, Role, Slot, State
from ..storage import Store, utc_text
from . import i18n
from .auth import Session

PAGE_SIZE = 50
# Local files the preview route may serve: images and video only, never SVG or anything that could carry script.
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
               ".gif": "image/gif", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
               ".webm": "video/webm"}
IMG_HOSTS_ENV = "CF_ADMIN_IMG_HOSTS"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HTTPS_ORIGIN = re.compile(rf"https://(?:{_LABEL}\.)*{_LABEL}(?::[0-9]{{1,5}})?")
THUMBS_SHOWN = 3
LEGACY_SOURCES = {"legacy_yourhelp": "YourHelp autopost", "legacy_autopost": "autopost"}


@dataclass(frozen=True)
class TenantSummary:
    slug: str
    name: str
    kind: str
    timezone: str
    ops_language: str


@dataclass(frozen=True)
class ShabbatBanner:
    kind: str
    text: str
    resume_at: datetime | None


def moment(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def public_url(value: object) -> str | None:
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {"http", "https"} and parsed.netloc else None
    except ValueError:
        return None


def https_origin(url: object) -> str | None:
    """`https://host[:port]` of an absolute https URL without credentials: lower case, default port dropped, the
    form a CSP source takes. None for anything else, so only these URLs can ever be matched against the allowlist."""
    if not isinstance(url, str) or any(ord(c) < 33 for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        return None
    return f"https://{parts.hostname}" + (f":{port}" if port not in (None, 443) else "")


def image_origins(value: str | Iterable[str]) -> tuple[str, ...]:
    """The CSP img-src allowlist (env CF_ADMIN_IMG_HOSTS): space-separated https origins such as
    `https://yourhelpfund.org.ua`. Anything else (http, a path, a wildcard, a quote or `;` that would add a CSP
    directive) refuses the whole value, so a typo stops the app at start instead of showing broken images."""
    items = value.split() if isinstance(value, str) else [item for part in value for item in part.split()]
    origins = []
    for item in items:
        # The pattern admits only host labels and digits, so nothing can leave the img-src directive; urlsplit then
        # refuses a port above 65535 and the suffix check a port 0.
        origin = https_origin(item) if _HTTPS_ORIGIN.fullmatch(item.lower()) else None
        if origin is None or origin.endswith(":0"):
            raise ValueError(f"{IMG_HOSTS_ENV}: {item!r} is not an https origin like https://example.org")
        origins.append(origin)
    return tuple(dict.fromkeys(origins))


def thumbnails(slot_id: str, media: list[dict[str, Any]], img_hosts: tuple[str, ...], lang: str) -> dict[str, Any]:
    """Small tiles for a slot card. A photo becomes an <img> when the media route serves its file or when it is at an
    allowlisted https origin (the browser loads it, the server never does); a video, a missing file or any other URL
    is a plain tile of its kind, never a broken image."""
    def image_url(row: dict[str, Any]) -> str | None:
        if row["kind"] != "photo":
            return None
        if row["on_disk"]:
            return f"/cf/media/{quote(slot_id, safe='')}/{quote(row['id'], safe='')}"
        return row["source_url"] if https_origin(row["source_url"]) in img_hosts else None

    items = [{"kind": row["kind"], "image_url": image_url(row)} for row in media]
    counts = Counter(row["kind"] for row in media)
    label = ", ".join(i18n.t(lang, f"media.{kind}", n=n) for kind, n in sorted(counts.items()))
    return {"tiles": items[:THUMBS_SHOWN], "more": max(0, len(items) - THUMBS_SHOWN), "label": label}


def page_number(value: str | None) -> int:
    try:
        number = int(value or "1")
        return number if 1 <= number <= (2**63-1)//PAGE_SIZE else 1
    except ValueError:
        return 1


def choice(value: str | None, allowed: tuple[str, ...], default: str = "") -> str:
    return value if value in allowed else default


def tenant_data(store: Store, slug: str) -> dict[str, Any]:
    row = store.db.execute("SELECT name,config FROM tenant WHERE tenant_slug=?", (slug,)).fetchone()
    if row is None:
        raise ValueError("tenant no longer exists")
    raw = json.loads(row["config"])
    # register() omits runtime owners from JSON; rehydrate them from the authoritative column, only in memory.
    owners = {r["id"]: r["active_publisher"] for r in store.db.execute(
        "SELECT id,active_publisher FROM channel WHERE tenant_slug=?", (slug,))}
    for channel in raw.get("channels", []):
        channel["active_publisher"] = owners.get(channel.get("id"))
    error = None
    try:
        raw = Tenant.model_validate_json(json.dumps(raw)).model_dump(mode="json")
    except ValueError as exc:
        # Keep policy readable when stored locations break validation; never treat that config as allowed.
        error = str(exc)
    summary = TenantSummary(slug, row["name"], raw.get("kind", "unknown"), raw.get("timezone", "UTC"),
                            raw.get("languages", {}).get("ops", "en"))
    # `lang` is the language of every page of this tenant; a value without a catalog, or none, is English.
    ops = summary.ops_language
    return {"summary": summary, "config": raw, "error": error,
            "lang": i18n.normalize_language(ops if isinstance(ops, str) else None)}


def language(data: dict[str, Any] | None) -> str:
    return data["lang"] if data else i18n.DEFAULT_LANGUAGE


def zone(data: dict[str, Any] | None) -> ZoneInfo:
    try:
        return ZoneInfo(data["summary"].timezone if data else "UTC")
    except (ValueError, KeyError):
        return ZoneInfo("UTC")


def verdict(at: datetime, data: dict[str, Any] | None, media: str | None = None) -> dict[str, Any]:
    try:
        if data and data["error"]:
            raise ValueError(data["error"])
        result = shabbat.check(at, data["config"]["shabbat_locations"] if data else (), media=media)
        return {"allowed": result.allowed, "code": result.code.value, "resume_at": result.resume_at,
                "reason": i18n.shabbat_reason(language(data), result.reason)}
    except Exception as exc:
        return {"allowed": False, "code": "error", "reason": i18n.shabbat_reason(language(data), str(exc)), "resume_at": None}


def banner(now: datetime, data: dict[str, Any] | None) -> ShabbatBanner | None:
    result = verdict(now, data)
    if result["allowed"]:
        return None
    kind = {"in_window": "window", "send_deadline": "deadline"}.get(result["code"], "error")
    return ShabbatBanner(kind, result["reason"], result["resume_at"])


def actor_name(store: Store, slug: str, actor: str, lang: str) -> str:
    if actor.startswith("tg:") and actor[3:].isdigit():
        member = store.member_by_tg(slug, int(actor[3:]))
        if member:
            return member.display_name
    return i18n.t(lang, "common.no_member", actor=actor)


def approver_rows(store: Store, slug: str, lang: str) -> list[dict[str, Any]]:
    return [{"actor": actor, "name": actor_name(store, slug, actor, lang)} for actor in store.approvers(slug)]


def preview_type(asset: Asset) -> str | None:
    """Content type of a local file the preview route may serve, else None (remote sources are linked, not served)."""
    if asset.source.startswith(("http://", "https://")):
        return None
    mime = MEDIA_TYPES.get(Path(asset.source).suffix.lower())
    return mime if mime and mime.startswith("image/" if asset.kind == "photo" else "video/") else None


def asset_row(asset: Asset) -> dict[str, Any]:
    def strings(key: str) -> list[str]:
        value = asset.meta.get(key)
        return value if isinstance(value, list) and all(isinstance(item, str) for item in value) else []

    post = asset.meta.get("post")
    post = post if isinstance(post, dict) else {}
    return {"id": asset.id, "kind": asset.kind, "origin": asset.origin or "unspecified", "size": asset.size,
            "width": asset.width, "height": asset.height, "duration": asset.duration,
            "captured_at": asset.captured_at, "hashed": asset.sha256 is not None,
            "tags": strings("tags"), "derivatives": strings("derivatives"), "source_url": public_url(asset.source),
            "previewable": preview_type(asset) is not None,
            "platform": post.get("platform") if isinstance(post.get("platform"), str) else None,
            "permalink": public_url(post.get("permalink")), "slot_count": 0, "next_slot_at": None,
            "published": False}


def slots_between(store: Store, slug: str, start: datetime | None, end: datetime | None = None, *,
                  open_only: bool = False) -> list[Slot]:
    """Slots with start <= at < end, read through the index instead of loading every slot of the tenant.
    `at` is stored as utc_text, whose ISO form orders like time. `open_only` drops cancelled and missed slots."""
    query, params = "SELECT id FROM slot WHERE tenant_slug=?", [slug]
    if start is not None:
        query, params = query + " AND at>=?", [*params, utc_text(start)]
    if end is not None:
        query, params = query + " AND at<?", [*params, utc_text(end)]
    if open_only:
        query += " AND cancelled=0 AND missed=0"
    return [store.get_slot(slug, r[0]) for r in store.db.execute(query + " ORDER BY at,id", params)]


def slot_row(store: Store, slug: str, slot: Slot, data: dict[str, Any], *, verify: bool = False,
             legacy_publication: tuple[set[str], set[str]] | None = None) -> dict[str, Any]:
    """`verify` hashes the bytes on disk, in memory only, the way `Store.approve` does. Lists keep the stored digests
    (cheap); the slot sheet and the approve POST verify, so the hash an approver is shown is the hash the card gets."""
    current_hash, hash_error, media = None, None, []
    try:
        media = store.media(slot)
        hashed = media
        if verify:
            hashed = [a.model_copy(deep=True) for a in media]
            for asset in hashed:
                store.pin_asset(asset)
        current_hash = store.content_hash(slot, media=hashed)
    except Exception:
        hash_error = i18n.t(data["lang"], "slot.hash_error")
    required = (data["config"]["approval"]["mode"] == "manual"
                or slot.kind in data["config"]["approval"]["require_for_kinds"])
    history = store.approvals(slug, slot.id)
    approved = bool(current_hash and slot.approved_version == slot.version and slot.approved_hash == current_hash
                    and store._journaled(slot))
    approval = "not_required" if not required else "approved" if approved else "stale" if history else "awaiting"
    planned, confirmed = legacy_publication or (set(), set())
    channel_ids = list(slot.channel_ids) + sorted(planned.difference(slot.channel_ids))
    deliveries = {d.channel_id: d.state for d in store.deliveries(slug, slot.id) if d.channel_id in channel_ids}
    for channel_id in confirmed.intersection(channel_ids):
        deliveries.setdefault(channel_id, State.PUBLISHED)
    unrecorded_channels = [channel_id for channel_id in channel_ids if channel_id not in deliveries]
    rank = {"published": 0, "accepted": 1, "submitting": 2, "deferred": 3, "failed": 4, "unknown": 5}
    delivery_state = max(deliveries.values(), key=lambda s: rank[s], default=None)
    if delivery_state == "published" and unrecorded_channels:
        delivery_state = "not_sent"
    refusal = store.db.execute("""SELECT ts,reasons FROM guard_event WHERE tenant_slug=? AND slot_id=?
        AND verdict='deny' ORDER BY ts DESC,rowid DESC LIMIT 1""", (slug, slot.id)).fetchone()
    preview_ids = [r[0] for r in store.db.execute(
        "SELECT postiz_post_id FROM postiz_post WHERE tenant_slug=? AND slot_id=? ORDER BY postiz_post_id", (slug, slot.id))]
    # Media that could not be read counts as video: the longer lead is the safe side of an unknown (7.1 fail closed).
    media_kind = "video" if hash_error or any(a.kind == "video" for a in media) else "photo" if media else None
    # `on_disk` is display only (approval still reads `previewable`): a legacy file that is not on this server would be
    # a broken <img>, so the pages show a plain tile or say so instead.
    shown = [{**asset_row(a), "on_disk": served_type(a) is not None} for a in media]
    # What the approver must not miss: a channel that publishes other words or other files than the shared ones.
    number = {asset_id: n for n, asset_id in enumerate(slot.all_media_ids, 1)}
    own = [{"channel_id": channel_id, "caption": content.caption, "media": None if content.media_ids is None
            else [number[a] for a in slot.for_channel(channel_id).media_ids]}
           for channel_id, content in sorted(slot.channel_content.items())]
    return {"id": slot.id, "at": slot.at, "kind": slot.kind, "channel_ids": channel_ids,
            "caption": slot.caption, "own": own, "media_count": len(slot.all_media_ids), "version": slot.version,
            "approved_hash": slot.approved_hash, "approval": approval, "approved": approved, "required": required,
            "cancelled": slot.cancelled, "missed": slot.missed, "delivery": delivery_state,
            "unrecorded_channels": unrecorded_channels if deliveries else [],
            "hash": current_hash, "hash_error": hash_error, "preview_ids": preview_ids,
            "refusal": {"ts": moment(refusal["ts"]), "reasons": json.loads(refusal["reasons"])} if refusal else None,
            "shabbat": verdict(slot.at, data, media_kind), "media": shown,
            # An approver must be able to look at every file: served here, or a link to its public source.
            "preview_ok": all(a["previewable"] or a["source_url"] for a in shown)}


def card_state(row: dict[str, Any], now: datetime, lang: str) -> dict[str, Any]:
    """What a card says about one post, in the owner's words: the approval chip only when this post needs approval,
    then where the post stands. A post with no delivery yet is `planned` while its time is ahead."""
    states = [row["approval"]] if row["required"] else []
    if row["delivery"]:
        states.append(row["delivery"])
        if row["unrecorded_channels"] and row["delivery"] != "not_sent":
            states.append("not_sent")
    states += [state for state in ("cancelled", "missed") if row[state]]
    phase = None
    if not (row["delivery"] or row["cancelled"] or row["missed"]):
        phase = "planned" if row["at"] > now else "not_sent"
        states.append(phase)
    chips = []
    for state in states:
        label = i18n.word(lang, "chip", state)
        if state == "not_sent" and row["unrecorded_channels"]:
            confirmation = i18n.word(lang, "chip", "unconfirmed")
            label = f"{confirmation}: {', '.join(row['unrecorded_channels'])}"
        chips.append((state, label))
    return {"chips": chips, "planned": phase == "planned"}


def plan_source(store: Store, slug: str, lang: str) -> dict[str, Any] | None:
    """Where a shadow plan comes from: only when every channel is still owned by a legacy publisher, so the old
    pipeline, not the factory, publishes these posts. The snapshot time is the newest recorded import run."""
    # The channel table is authoritative for owners: a channel missing from the stored config still counts.
    owners = [row[0] for row in store.db.execute("SELECT active_publisher FROM channel WHERE tenant_slug=?", (slug,))]
    if not owners or not all(isinstance(owner, str) and owner.startswith("legacy_") for owner in owners):
        return None
    names = dict.fromkeys(LEGACY_SOURCES.get(owner, owner.removeprefix("legacy_")) for owner in owners)
    run = store.db.execute("SELECT at FROM event_log WHERE tenant_slug=? AND event=? ORDER BY at DESC,rowid DESC LIMIT 1",
                           (slug, IMPORT_RUN_EVENT)).fetchone()
    return {"name": f" {i18n.t(lang, 'plan.source_and')} ".join(names), "snapshot_at": moment(run["at"]) if run else None}


def approval_rows(store: Store, slug: str, rows: list[dict[str, Any]], data: dict[str, Any],
                  known: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    result = []
    slots: dict[str, dict[str, Any]] = dict(known or {})
    for record in rows:
        sid = record["slot_id"]
        if sid not in slots:
            slots[sid] = slot_row(store, slug, store.get_slot(slug, sid), data)
        slot = slots[sid]
        previous = store.db.execute("""SELECT content_hash FROM approval WHERE tenant_slug=? AND slot_id=?
            AND (ts<? OR (ts=? AND rowid<?)) ORDER BY ts DESC,rowid DESC LIMIT 1""",
            (slug, sid, record["ts"], record["ts"], record["sequence"])).fetchone()
        result.append({**record, "ts": moment(record["ts"]), "at": slot["at"],
                       "actor_name": actor_name(store, slug, record["actor"], data["lang"]),
                       "previous_hash": previous[0] if previous else None,
                       "hash_changed": bool(previous and previous[0] != record["content_hash"]),
                       "current": bool(slot["approved"] and record["via"] != "import"
                                       and record["slot_version"] == slot["version"]
                                       and record["content_hash"] == slot["hash"])})
    return result


def approve_panel(store: Store, session: Session, slot: dict[str, Any], lang: str) -> dict[str, Any]:
    reason = None
    if session.role != Role.APPROVER:
        reason = i18n.t(lang, "approve.only_approvers")
    elif not store.is_approver(session.tenant_slug, f"tg:{session.member.tg_user_id}"):
        reason = i18n.t(lang, "approve.not_designated")
    elif slot["cancelled"]:
        reason = i18n.t(lang, "approve.cancelled")
    elif slot["missed"]:
        reason = i18n.t(lang, "approve.missed")
    elif slot["hash"] is None:
        reason = slot["hash_error"]
    elif slot["approved"]:
        reason = i18n.t(lang, "approve.already_approved")
    elif not slot["required"]:
        reason = i18n.t(lang, "approve.not_required")
    elif not slot["preview_ok"]:
        reason = i18n.t(lang, "approve.media_hidden")
    return {"can_approve": reason is None, "reason_not": reason, "slot_version": slot["version"],
            "content_hash": slot["hash"], "slot_id": slot["id"], "message": None, "history": []}


def is_local_file(path: str) -> bool:
    """A legacy source path is display data: a name the OS refuses (too long, a NUL byte) means "not on this
    server", never a 500 that would also hide the approval panel and the hash diagnostics."""
    try:
        return bool(path) and Path(path).is_file()
    except (OSError, ValueError):
        return False


def served_type(asset: Asset) -> str | None:
    """Content type when the media route serves this asset now, else None. The route and the pages share this rule."""
    mime = preview_type(asset)
    return mime if mime and is_local_file(asset.source) else None


def slot_detail(store: Store, session: Session, slot: Slot, data: dict[str, Any], now: datetime,
                img_hosts: tuple[str, ...] = ()) -> dict[str, Any]:
    slug = session.tenant_slug
    publication = store.legacy_publications(slug, [slot.id]).get(slot.id)
    row = slot_row(store, slug, slot, data, verify=True, legacy_publication=publication)
    row.update(card_state(row, now, data["lang"]))
    for asset in row["media"]:
        asset["image_url"] = thumbnails(slot.id, [asset], img_hosts, data["lang"])["tiles"][0]["image_url"]
    channels = channels_view(store, slug, data, now)["channels"]
    records = [dict(r) for r in store.db.execute("""SELECT rowid AS sequence,* FROM approval
        WHERE tenant_slug=? AND slot_id=? ORDER BY ts DESC,rowid DESC""", (slug, slot.id))]
    deliveries = []
    for delivery in store.deliveries(slug, slot.id):
        deliveries.append({**delivery.model_dump(), "parts": [
            {"kind": p.kind, "external_id": p.external_id, "url": public_url(p.url)}
            for p in store.parts(slug, delivery.id)]})
    guards = guard_rows(store, slug, slot_id=slot.id)
    # A shadow plan (the old pipeline publishes) shows the post, not the factory's approval and hash machinery: there
    # those rows are never real, and red "could not be computed" reads as an error to the owner.
    return {"slot": row, "source": plan_source(store, slug, data["lang"]),
            "channels": [c for c in channels if c["id"] in row["channel_ids"]],
            "approvals": approval_rows(store, slug, records, data, {slot.id: row}), "deliveries": deliveries, "guards": guards,
            "approve": approve_panel(store, session, row, data["lang"])}


def inbox_view(store: Store, slug: str, query: Mapping[str, str]) -> dict[str, Any]:
    state = choice(query.get("state"), ("collecting", "ready", "abandoned"))
    page = page_number(query.get("page"))
    batches = [dict(r) for r in store.db.execute("""SELECT b.*,m.display_name,
        j.state AS curator_state FROM bot_batch b LEFT JOIN member m
        ON m.tenant_slug=b.tenant_slug AND m.id=b.member_id LEFT JOIN curator_job j
        ON j.tenant_slug=b.tenant_slug AND j.batch_key=? || b.batch_id ||
           CASE WHEN b.curator_attempt > 1 THEN ? || b.curator_attempt ELSE '' END
        WHERE b.tenant_slug=? AND b.state!='choosing' AND (?='' OR b.state=?)
        ORDER BY b.last_at DESC,b.batch_id LIMIT ? OFFSET ?""",
                               (BOT_BATCH_PREFIX, BOT_ATTEMPT_SUFFIX, slug, state, state, PAGE_SIZE, (page-1)*PAGE_SIZE))]
    for row in batches:
        counts = store.db.execute("""SELECT kind,COUNT(*) AS n,
            SUM(media_error IS NOT NULL OR process_error IS NOT NULL) AS errors FROM ingress_update
            WHERE tenant_slug=? AND batch_id=? AND bot_id=? GROUP BY kind""", (slug, row["batch_id"], row["bot_id"])).fetchall()
        row["counts"] = {kind: sum(r["n"] for r in counts if r["kind"] == kind)
                         for kind in ("media", "text", "voice", "callback")}
        row["errors"] = sum(r["errors"] for r in counts)
        for key in ("opened_at", "last_at", "claimed_at"):
            row[key] = moment(row[key])
    return {"batches": batches, "state": state, "page": page, "has_next": len(batches) == PAGE_SIZE}


def library_view(store: Store, slug: str, query: Mapping[str, str], now: datetime) -> dict[str, Any]:
    view = choice(query.get("view"), ("library", "history"), "library")
    kind = choice(query.get("kind"), ("photo", "video"))
    origin = choice(query.get("origin"), ("bot", "import", "archive", "history", "unspecified"))
    page = page_number(query.get("page"))
    assets = [a for a in store.assets(slug) if a.kind != "voice"
              and (a.origin == AssetOrigin.HISTORY) == (view == "history")
              and (not kind or a.kind == kind) and (not origin or (a.origin or "unspecified") == origin)]
    published = catalog.published_asset_ids(store, slug)
    rows = []
    for asset in assets[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
        row = asset_row(asset)
        uses = [moment(r[0]) for r in store.db.execute("""SELECT at FROM slot WHERE tenant_slug=:tenant AND id IN (
            SELECT slot_id FROM slot_asset WHERE tenant_slug=:tenant AND asset_id=:asset
            UNION SELECT slot_id FROM slot_channel_asset WHERE tenant_slug=:tenant AND asset_id=:asset)""",
                                                        {"tenant": slug, "asset": asset.id})]
        row.update(slot_count=len(uses), next_slot_at=min((at for at in uses if at >= now), default=None),
                   published=asset.id in published)
        rows.append(row)
    return {"assets": rows, "stats": catalog.stats(store, slug), "view": view, "kind": kind, "origin": origin,
            "page": page, "has_next": len(assets) > page*PAGE_SIZE}


def plan_view(store: Store, slug: str, data: dict[str, Any], query: Mapping[str, str], now: datetime,
              img_hosts: tuple[str, ...] = ()) -> dict[str, Any]:
    tz = zone(data)
    try:
        value = query.get("week", "")
        if len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise ValueError("expected YYYY-MM-DD")
        start = date.fromisoformat(value)
        if not date(2, 1, 1) <= start <= date(9998, 12, 1):
            raise ValueError("week is outside the supported date range")
    except ValueError:
        start = now.astimezone(tz).date()
    start -= timedelta(days=start.weekday())
    # One day of slack on both sides covers any timezone offset; the exact local-day filter follows.
    begin = datetime.combine(start - timedelta(days=1), datetime.min.time(), timezone.utc)
    slots = [slot for slot in slots_between(store, slug, begin, begin + timedelta(days=9))
             if start <= slot.at.astimezone(tz).date() < start + timedelta(days=7)]
    legacy = store.legacy_publications(slug, [slot.id for slot in slots])
    rows = [slot_row(store, slug, slot, data, legacy_publication=legacy.get(slot.id)) for slot in slots]
    for row in rows:
        row.update(card_state(row, now, data["lang"]), thumbs=thumbnails(row["id"], row["media"], img_hosts, data["lang"]))
    approval = data["config"]["approval"]
    return {"week": start, "today": now.astimezone(tz).date(), "prev_week": start-timedelta(weeks=1), "next_week": start+timedelta(weeks=1),
            "days": [{"date": start+timedelta(days=n), "slots": [r for r in rows
                        if r["at"].astimezone(tz).date() == start+timedelta(days=n)]} for n in range(7)],
            "totals": {"slots": len(rows), "published": sum(r["delivery"] == "published" for r in rows),
                       "planned": sum(r["planned"] for r in rows),
                       "awaiting": sum(r["approval"] in {"awaiting", "stale"} for r in rows),
                       "approved": sum(r["approval"] == "approved" for r in rows),
                       "blocked": sum(not r["shabbat"]["allowed"] for r in rows)},
            # An auto-approval tenant has no approval to count: its stats would read "0 approved".
            "approval_counts": approval["mode"] == "manual" or bool(approval["require_for_kinds"]),
            "source": plan_source(store, slug, data["lang"])}


def approvals_view(store: Store, slug: str, data: dict[str, Any], now: datetime,
                   img_hosts: tuple[str, ...] = ()) -> dict[str, Any]:
    rows = [slot_row(store, slug, slot, data) for slot in slots_between(store, slug, now, open_only=True)]
    waiting = [{**r, "thumbs": thumbnails(r["id"], r["media"], img_hosts, data["lang"])} for r in rows
               if r["required"] and not r["approved"]]
    records = [dict(r) for r in store.db.execute("""SELECT rowid AS sequence,* FROM approval
        WHERE tenant_slug=? ORDER BY ts DESC,rowid DESC LIMIT 50""", (slug,))]
    return {"waiting": waiting, "decisions": approval_rows(store, slug, records, data)}


def policy_view(store: Store, slug: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
    config, lang = data["config"], data["lang"]
    locations = config.get("shabbat_locations", [])
    try:
        today = now.astimezone(ZoneInfo(locations[0]["tz"])).date()
    except Exception:
        today = now.astimezone(zone(data)).date()
    friday = today + timedelta(days=4-today.weekday())
    try:
        baseline, baseline_error = shabbat.baseline(), None
    except shabbat.ShabbatError as exc:  # the page stays up and shows why every action is denied
        baseline, baseline_error = (), str(exc)
    weeks = []
    for n in range(8):
        day = friday+timedelta(weeks=n)
        groups, windows = [], []
        deny = bool(data["error"] or baseline_error)
        for label, places in ((i18n.t(lang, "policy.tenant_locations"), locations),
                              (i18n.t(lang, "policy.platform_baseline"), baseline)):
            rows = []
            for place in places:
                name = place["name"] if isinstance(place, dict) else place.name
                tz = place["tz"] if isinstance(place, dict) else place.tz
                row = {"name": name, "timezone": tz, "start": None, "end": None, "error": None}
                try:
                    location = shabbat.Location(**place) if isinstance(place, dict) else place
                    window = shabbat.window_for(location, day)
                    windows.append(window)
                    row.update(start=window.start, end=window.end)
                except Exception as exc:
                    row["error"] = str(exc)
                    deny = True
                rows.append(row)
            groups.append({"label": label, "rows": rows})
        if baseline_error:
            groups[-1]["rows"].append({"name": i18n.t(lang, "policy.places_file"),
                                       "timezone": i18n.word(lang, "shabbat", shabbat.Code.ERR_NO_BASELINE.value),
                                       "start": None, "end": None, "error": baseline_error})
        merged: list[shabbat.Window] = []
        for window in sorted(windows, key=lambda w: w.start):
            if merged and window.start <= merged[-1].end:
                last = merged[-1]
                merged[-1] = shabbat.Window(last.start, max(last.end, window.end), tuple(dict.fromkeys(last.names+window.names)))
            else:
                merged.append(window)
        weeks.append({"friday": day, "groups": groups, "union": merged, "deny": deny})
    return {"verdict": verdict(now, data), "weeks": weeks, "limits": config["schedule"],
            "approval_mode": ("required" if config["approval"]["mode"] == "manual" else
                              "required_for" if config["approval"]["require_for_kinds"] else "none"),
            "require_for_kinds": config["approval"]["require_for_kinds"], "approvers": approver_rows(store, slug, lang),
            "facts_ref": config.get("facts_ref"), "facts_version": config.get("facts_version"), "config_error": data["error"]}


def channels_view(store: Store, slug: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
    channels = []
    for record in store.db.execute("SELECT id,config,active_publisher FROM channel WHERE tenant_slug=? ORDER BY id", (slug,)):
        config = json.loads(record["config"])
        counts = {r["state"]: r["n"] for r in store.db.execute(
            "SELECT state,COUNT(*) AS n FROM delivery WHERE tenant_slug=? AND channel_id=? AND created_at>=? GROUP BY state",
            (slug, record["id"], utc_text(now-timedelta(days=7))))}
        newest = store.db.execute("SELECT MAX(created_at) FROM delivery WHERE tenant_slug=? AND channel_id=?",
                                  (slug, record["id"])).fetchone()[0]
        last = moment(newest)
        channels.append({**{key: config.get(key) for key in ("id", "type", "publisher", "external_id", "secret_ref", "capabilities", "voice")},
                         "active_publisher": record["active_publisher"], "delivery_counts": counts, "last_delivery_at": last,
                         "cap": data["config"]["schedule"]["per_channel_caps"].get(record["id"])})
    return {"channels": channels, "postiz_org_id": data["config"].get("postiz_org_id"),
            "postiz_api_key_ref": data["config"].get("postiz_api_key_ref")}


def guard_rows(store: Store, slug: str, *, slot_id: str | None = None, since: datetime | None = None,
               limit: int = -1, offset: int = 0) -> list[dict[str, Any]]:
    rows = store.db.execute("""SELECT * FROM guard_event WHERE tenant_slug=? AND (? IS NULL OR slot_id=?)
        AND (? IS NULL OR ts>=?) ORDER BY ts DESC,rowid DESC LIMIT ? OFFSET ?""",
                            (slug, slot_id, slot_id, since and utc_text(since), since and utc_text(since), limit, offset))
    return [{**dict(row), "ts": moment(row["ts"]), "reasons": json.loads(row["reasons"])} for row in rows]


def journal_view(store: Store, slug: str, query: Mapping[str, str]) -> dict[str, Any]:
    """One page of one tab. The big tables (deliveries, guard events, event log) are paged in SQL with one extra row
    to know whether a next page exists; only the small `unknown` tab is merged in Python."""
    tab = choice(query.get("tab"), ("deliveries", "unknown", "guard", "events"), "deliveries")
    state = choice(query.get("state"), tuple(s.value for s in State))
    page = page_number(query.get("page"))
    window = (PAGE_SIZE + 1, (page-1)*PAGE_SIZE)
    rows: list[dict[str, Any]] = []
    if tab == "unknown":
        # Two tables merge into one list, so each is read down to the end of the requested page and the merge is
        # sliced afterwards; an OFFSET per table would skip rows that the other table pushed off the page.
        depth = page*PAGE_SIZE + 1
        for row in store.db.execute("""SELECT d.*,s.at AS slot_at FROM delivery d JOIN slot s
            ON s.tenant_slug=d.tenant_slug AND s.id=d.slot_id WHERE d.tenant_slug=? AND d.state='unknown'
            ORDER BY d.created_at DESC,d.id DESC LIMIT ?""", (slug, depth)):
            rows.append({**dict(row), "row_type": "delivery", "at": moment(row["slot_at"]), "created_at": moment(row["created_at"]),
                         "order": (moment(row["created_at"]), "delivery", row["id"])})
        for row in store.db.execute("""SELECT rowid AS rid,* FROM attempt WHERE tenant_slug=? AND state IN ('sent','unknown')
            ORDER BY updated_at DESC,rowid DESC LIMIT ?""", (slug, depth)):
            rows.append({**dict(row), "row_type": "attempt", "created_at": moment(row["updated_at"]),
                         "order": (moment(row["updated_at"]), "attempt", f"{row['rid']:020d}")})
        rows.sort(key=lambda r: r["order"], reverse=True)
        rows = rows[(page-1)*PAGE_SIZE:page*PAGE_SIZE + 1]
    elif tab == "deliveries":
        for row in store.db.execute("""SELECT d.*,s.at AS slot_at FROM delivery d JOIN slot s
            ON s.tenant_slug=d.tenant_slug AND s.id=d.slot_id WHERE d.tenant_slug=? AND (?='' OR d.state=?)
            ORDER BY d.created_at DESC,d.id LIMIT ? OFFSET ?""", (slug, state, state, *window)):
            rows.append({**dict(row), "row_type": "delivery", "at": moment(row["slot_at"]), "created_at": moment(row["created_at"])})
    elif tab == "guard":
        rows = guard_rows(store, slug, limit=window[0], offset=window[1])
    else:
        rows = [{**dict(r), "at": moment(r["at"]), "details": json.dumps(json.loads(r["details"]), separators=(",", ":"), ensure_ascii=False)[:160]}
                for r in store.db.execute("SELECT * FROM event_log WHERE tenant_slug=? ORDER BY at DESC,rowid DESC LIMIT ? OFFSET ?",
                                          (slug, *window))]
    return {"tab": tab, "state": state, "page": page, "rows": rows[:PAGE_SIZE], "has_next": len(rows) > PAGE_SIZE}


def members_view(store: Store, slug: str, lang: str = i18n.DEFAULT_LANGUAGE) -> dict[str, Any]:
    rows = []
    actors = set()
    for member in store.db.execute("""SELECT m.*,COUNT(p.postiz_user_id) AS postiz_users FROM member m
        LEFT JOIN member_postiz_user p ON p.tenant_slug=m.tenant_slug AND p.member_id=m.id
        WHERE m.tenant_slug=? GROUP BY m.id ORDER BY m.display_name,m.id""", (slug,)):
        actor = f"tg:{member['tg_user_id']}"
        actors.add(actor)
        rows.append({**dict(member), "created_at": moment(member["created_at"]), "approver": store.is_approver(slug, actor)})
    return {"members": rows, "orphans": [r for r in approver_rows(store, slug, lang) if r["actor"] not in actors]}


def tick_heartbeat(store: Store, slug: str, now: datetime, lang: str) -> tuple[str, str]:
    """The publish tick's `service_beat` row (T5.3). The limit is the watchdog's own, so page and alert agree."""
    row = store.db.execute("SELECT started_at,finished_at,error FROM service_beat WHERE tenant_slug=? AND service=?",
                           (slug, TICK_SERVICE)).fetchone()
    if row is None:
        return "warn", i18n.t(lang, "health.tick_none")
    started, finished = moment(row["started_at"]), moment(row["finished_at"])
    last = max(started, finished) if finished else started
    age = int((now-last).total_seconds())
    at = i18n.utc_text(lang, last, seconds=True)
    detail = (i18n.t(lang, "health.tick_finished", at=at, age=age) if finished else
              i18n.t(lang, "health.tick_running", at=at, age=age))
    if row["error"]:
        return "fail", i18n.t(lang, "health.tick_failed", detail=detail, error=row["error"])
    if finished is None and now-started > HealthConfig.stuck_tick:
        return "fail", i18n.t(lang, "health.tick_stuck", detail=detail, limit=int(HealthConfig.stuck_tick.total_seconds()))
    if age < -60 or (finished is not None and age > HealthConfig.max_tick_lag.total_seconds()):
        return "warn", i18n.t(lang, "health.tick_late", detail=detail, limit=int(HealthConfig.max_tick_lag.total_seconds()))
    return "ok", detail


def health_view(store: Store, slug: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
    checks, lang = [], data["lang"]

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    def text(key: str, **params: object) -> str:
        return i18n.t(lang, f"health.{key}", **params)

    migration = store.db.execute("""SELECT sm.name FROM schema_migrations sm CROSS JOIN tenant t
        WHERE t.tenant_slug=? ORDER BY sm.version DESC LIMIT 1""", (slug,)).fetchone()
    add(text("database"), "ok", text("connected", migration=migration[0] if migration else i18n.t(lang, "common.none")))
    latest = store.db.execute("SELECT at,event FROM event_log WHERE tenant_slug=? ORDER BY at DESC,rowid DESC LIMIT 1", (slug,)).fetchone()
    add(text("last_activity"), "ok" if latest else "warn",
        f"{i18n.utc_text(lang, moment(latest['at']))} {i18n.word(lang, 'event', latest['event'])}" if latest else text("no_activity"))
    add(text("tick"), *tick_heartbeat(store, slug, now, lang))
    result = verdict(now, data)
    add(text("shabbat_now"), "ok" if result["allowed"] else "fail" if result["code"].startswith("error") else "warn", result["reason"])
    guards = guard_rows(store, slug, since=now-timedelta(days=1))
    reasons = Counter(reason for r in guards if r["verdict"] == "deny" for reason in r["reasons"])
    top = "; ".join(f"{i18n.reason(lang, reason)} ({n})" for reason, n in reasons.most_common(5)) or i18n.t(lang, "common.none")
    add(text("guard"), "warn" if reasons else "ok",
        text("guard_counts", allow=sum(r["verdict"] == "allow" for r in guards),
             deny=sum(r["verdict"] == "deny" for r in guards), top=top))
    unknown = store.db.execute("SELECT COUNT(*) FROM delivery WHERE tenant_slug=? AND state='unknown'", (slug,)).fetchone()[0]
    failed = store.db.execute("SELECT COUNT(*) FROM delivery WHERE tenant_slug=? AND state='failed' AND created_at>=?",
                              (slug, utc_text(now-timedelta(days=1)))).fetchone()[0]
    add(text("unknown"), "warn" if unknown else "ok", str(unknown))
    add(text("failed"), "fail" if failed else "ok", str(failed))
    stuck = store.db.execute("SELECT COUNT(*) FROM attempt WHERE tenant_slug=? AND state IN ('sent','unknown')", (slug,)).fetchone()[0]
    add(text("stuck"), "warn" if stuck else "ok", str(stuck))
    jobs = {r["state"]: r["n"] for r in store.db.execute("SELECT state,COUNT(*) AS n FROM curator_job WHERE tenant_slug=? GROUP BY state", (slug,))}
    run = store.db.execute("SELECT outcome FROM curator_run WHERE tenant_slug=? ORDER BY started_at DESC,rowid DESC LIMIT 1", (slug,)).fetchone()
    queue = ", ".join(text("job_count", count=n, state=i18n.word(lang, "curator", state))
                      for state, n in sorted(jobs.items())) or text("no_jobs")
    add(text("curator"), "fail" if jobs.get("failed") else "ok",
        text("curator_detail", queue=queue, outcome=i18n.word(lang, "outcome", run[0]) if run else i18n.t(lang, "common.none")))
    waiting = approvals_view(store, slug, data, now)["waiting"]
    count = sum(r["at"] <= now+timedelta(hours=48) for r in waiting)
    add(text("awaiting"), "warn" if count else "ok", str(count))
    return {"checks": checks}


def bots_view(store: Store, now: datetime) -> dict[str, Any]:
    bots = []
    for row in store.db.execute("SELECT * FROM bot_binding ORDER BY bot_id"):
        updates = [moment(r[0]) for r in store.db.execute("SELECT ts FROM ingress_update WHERE bot_id=?", (row["bot_id"],))]
        bots.append({**dict(row), "tenant_slugs": [r[0] for r in store.db.execute("SELECT tenant_slug FROM bot_binding_tenant WHERE bot_id=? ORDER BY tenant_slug", (row["bot_id"],))],
                     "newest_ingress": max(updates, default=None), "updates_24h": sum(at >= now-timedelta(days=1) for at in updates),
                     "outbox_counts": {r["state"]: r["n"] for r in store.db.execute("SELECT state,COUNT(*) AS n FROM bot_outbox WHERE bot_id=? GROUP BY state", (row["bot_id"],))}})
    return {"bots": bots}


def tenants_view(store: Store, now: datetime) -> dict[str, Any]:
    tenants = []
    for row in store.db.execute("SELECT tenant_slug,postiz_org_id,postiz_api_key_ref FROM tenant ORDER BY tenant_slug"):
        slug = row["tenant_slug"]
        data = tenant_data(store, slug)
        tenants.append({"tenant": data["summary"], "postiz_org_id": row["postiz_org_id"], "postiz_api_key_ref": row["postiz_api_key_ref"],
                        "members_by_role": {r["role"]: r["n"] for r in store.db.execute("SELECT role,COUNT(*) AS n FROM member WHERE tenant_slug=? GROUP BY role", (slug,))},
                        "channel_count": store.db.execute("SELECT COUNT(*) FROM channel WHERE tenant_slug=?", (slug,)).fetchone()[0],
                        "approval_mode": "required" if data["config"]["approval"]["mode"] == "manual" else "required_for" if data["config"]["approval"]["require_for_kinds"] else "none",
                        "facts_version": data["config"].get("facts_version"),
                        "upcoming_slots": store.db.execute("SELECT COUNT(*) FROM slot WHERE tenant_slug=? AND at>? AND cancelled=0 AND missed=0",
                                                           (slug, utc_text(now))).fetchone()[0],
                        "postiz_users": store.db.execute("SELECT COUNT(*) FROM member_postiz_user WHERE tenant_slug=?", (slug,)).fetchone()[0]})
    return {"tenants": tenants}
