"""Export approved factory slots to the legacy autopost engine (PLAN T2.5, 4 rule 4, 10 item 5, H01, H02).

The factory owns the plan; channels whose `active_publisher` is `legacy_autopost` are still published by
`server-root/scripts/autopost/engine.py`. This module writes the legacy runtime directory `target` (always an
argument, never a default): `slots.json`, `approvals.json` and `media/cf/<sha256><ext>`. It never writes `state.json`.

Guarantees, each proved by tests/test_bridge_legacy.py:
  * only legacy_autopost channels are exported, only slots with a live factory approval (actor-checked, journaled,
    hash current), only slots that pass `planner.admit` and `shabbat.check` at their own time (send_deadline lead
    included); any exception while evaluating Shabbat or policy denies (fail closed);
  * derivatives are copied to immutable sha256 paths (mode 0444, never overwritten, verified while copying), and
    the entry carries the factory approval hash (`cf.hash`);
  * the legacy network of a channel follows from its factory type and, with a legacy config, from the account id the
    channel is configured with (both are inside the approval hash), never from a free-form mapping;
  * dry-run (the default) writes nothing, not even a lock file or a journal row, and prints a diff; an empty diff
    means the engine's plan is already as the factory wants it;
  * apply journals in the factory event log before touching `target`, takes the engine's own `.plan.lock`, re-reads
    the three files AND the factory facts (cancel, revision, live approval, channel owner) under it, and writes
    `approvals.json` before `slots.json`, only the files that changed; it never writes an entry whose files are
    not on disk;
  * inside the Shabbat window, past a deadline, or when the window cannot be computed, apply only WITHDRAWS: a
    factory cancel or edit still reaches the legacy plan, nothing new is added or copied;
  * entries without this tenant's `cf` marker, entries malformed, and ids present in `state.json` are never touched.

Residual limit (PLAN 10 item 5, H02): the engine still checks Shabbat and approval once per slot
(engine.py:352-368) and fingerprints file paths, not bytes (engine.py:63,141-147). Sha256 paths and the factory hash
narrow that gap; the full guarantee needs the shared send_gate in the engine before every channel (T8.1).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import difflib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from .. import planner, shabbat
from ..config import Tenant, load_tenant
from ..models import ActivePublisher, Kind, Slot, is_imported_delivery_key
from ..storage import Store

CONTENT = ("at", "kind", "channels", "files", "caption", "ig_caption", "gbp_summary")
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
TOKENS = {"fb", "ig", "gbp"}
# The factory has a channel type for Facebook and Instagram only. Any other type reaches the engine as Google Business
# Profile and only through an explicit `--map` (PLAN section 8 adds the type; until then DEBT.md).
TYPED_TOKEN = {"fb_page": "fb", "ig": "ig"}
UNTYPED_TOKEN = "gbp"
Desired = dict[str, tuple[dict, str]]


def legacy_fingerprint(slot: dict) -> str:
    return hashlib.sha256(json.dumps({k: slot.get(k) for k in CONTENT}, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class LegacyConfig:
    timezone: str
    channels: list[str]
    hours: tuple[float, float]
    # The accounts the engine publishes to (`facebook.page_id`, `facebook.ig_id` of its tenant config).
    page_id: str | None = None
    ig_id: str | None = None

    @classmethod
    def load(cls, path: str | Path) -> LegacyConfig:
        try:
            value = json.loads(Path(path).read_text(encoding="utf-8"))
            facebook = value.get("facebook") or {}
            result = cls(value["timezone"], value["channels"], tuple(value["hours"]),
                         facebook.get("page_id"), facebook.get("ig_id"))
            if any(i is not None and not isinstance(i, str) for i in (result.page_id, result.ig_id)):
                raise ValueError("facebook ids must be strings")
            ZoneInfo(result.timezone)
            if (not isinstance(result.channels, list) or not result.channels
                    or any(c not in TOKENS for c in result.channels)
                    or len(result.hours) != 2
                    or any(isinstance(h, bool) or not isinstance(h, (int, float)) or not 0 <= h <= 24
                           for h in result.hours) or result.hours[0] > result.hours[1]):
                raise ValueError("invalid channels or hours")
            return result
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid legacy config {path}: {exc}") from exc


@dataclass(frozen=True)
class Decision:
    slot_id: str
    action: str
    reason: str


@dataclass(frozen=True)
class MediaCopy:
    source: Path
    relative: str
    sha256: str


@dataclass
class ExportPlan:
    target: Path
    current_slots: list
    current_approvals: dict
    slots: list
    approvals: dict
    decisions: list[Decision]
    media_copies: list[MediaCopy]
    additions_allowed: bool
    restriction: str = ""
    desired: Desired = field(default_factory=dict, repr=False)
    media: dict[str, list[MediaCopy]] = field(default_factory=dict, repr=False)
    rejected: dict[str, str] = field(default_factory=dict, repr=False)

    def diff(self) -> str:
        lines = []
        for name, before, after in (("slots.json", self.current_slots, self.slots),
                                    ("approvals.json", self.current_approvals, self.approvals)):
            if before != after:
                dumps = lambda v: (json.dumps(v, ensure_ascii=False, indent=1, sort_keys=True) + "\n").splitlines(True)
                lines.extend(difflib.unified_diff(dumps(before), dumps(after),
                                                fromfile=f"{name} (current)", tofile=f"{name} (after export)"))
        lines.extend(f"+ copy {copy.relative}\n" for copy in self.media_copies)
        return "".join(lines)


def _identity(entry: Any) -> str | None:
    return entry.get("id") if isinstance(entry, dict) and isinstance(entry.get("id"), str) else None


def _owned(entry: Any, slug: str) -> bool:
    """Malformed entries are opaque, even if they happen to carry our marker."""
    if not isinstance(entry, dict) or not isinstance(entry.get("cf"), dict) or entry["cf"].get("tenant") != slug:
        return False
    sid = _identity(entry)
    try:
        return bool(sid and ID_RE.fullmatch(sid) and isinstance(entry["at"], str)
                    and datetime.fromisoformat(entry["at"]) and entry["kind"] in {"photos", "reel", "story"}
                    and isinstance(entry["channels"], list) and all(isinstance(c, str) for c in entry["channels"])
                    and isinstance(entry["files"], list) and all(isinstance(f, str) for f in entry["files"])
                    and isinstance(entry["caption"], str))
    except (KeyError, TypeError, ValueError):
        return False


def merge(desired: Desired, current_slots: list, current_approvals: dict, state: dict,
          slug: str, additions_allowed: bool) -> tuple[list, dict, list[Decision]]:
    """Pure merge; never mutate inputs or an engine-owned approval/state entry.

    Entries we do not own stay verbatim. Our own entries are replaced in place (so a re-export of unchanged
    content is byte-for-byte the same list), new ones are appended sorted by (at, id), withdrawn ones vanish."""
    mine = [_identity(e) in state or not _owned(e, slug) for e in current_slots]
    owned, decisions, blocked = {}, [], set(state)
    for entry, untouched in zip(current_slots, mine):
        sid = _identity(entry)
        if untouched:
            if sid is not None:
                blocked.add(sid)
            decisions.append(Decision(sid or "<malformed>", "frozen" if sid in state else "foreign",
                                      "present in state.json" if sid in state else "foreign or malformed slot"))
        else:
            owned[sid] = entry
    accepted = {}
    approvals = dict(current_approvals)
    for sid, (entry, fingerprint) in desired.items():
        if sid in blocked:
            # Existing entries have already received their preservation decision.
            if sid not in state:
                decisions.append(Decision(sid, "skip", "id used by a foreign slot"))
            elif not any(d.slot_id == sid and d.action == "frozen" for d in decisions):
                decisions.append(Decision(sid, "frozen", "present in state.json"))
            continue
        identical = owned.get(sid) == entry and current_approvals.get(sid) == fingerprint
        if not additions_allowed and not identical:
            if sid not in owned:
                decisions.append(Decision(sid, "skip", "withdrawals only: additions denied"))
            continue
        accepted[sid] = entry
        approvals[sid] = fingerprint
        decisions.append(Decision(sid, "keep" if identical else "update" if sid in owned else "export",
                                  "identical entry and approval" if identical else "approved factory slot"))
    for sid in sorted(owned.keys() - accepted.keys() - blocked):
        approvals.pop(sid, None)
        decisions.append(Decision(sid, "withdraw", "no exportable slot" if additions_allowed else "withdrawals only"))
    slots, placed = [], set()
    for entry, untouched in zip(current_slots, mine):
        sid = _identity(entry)
        if untouched:
            slots.append(entry)
        elif sid in accepted and sid not in placed:
            slots.append(accepted[sid])
            placed.add(sid)
    slots.extend(sorted((e for sid, e in accepted.items() if sid not in placed), key=lambda e: (e["at"], e["id"])))
    return slots, approvals, decisions


def _read(target: Path) -> tuple[list, dict, dict]:
    values = []
    for name, default, expected in (("slots.json", [], list), ("approvals.json", {}, dict), ("state.json", {}, dict)):
        try:
            value = json.loads((target / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = default
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"invalid {name}: {exc}") from exc
        if not isinstance(value, expected):
            raise ValueError(f"invalid {name}: expected {expected.__name__}")
        values.append(value)
    return tuple(values)


def _shabbat(at: datetime, tenant: Tenant, media: str | None) -> tuple[bool, str]:
    try:
        verdict = shabbat.check(at, tenant.shabbat_locations, media=media)
        return verdict.allowed, f"{verdict.code}: {verdict.reason}"
    except Exception as exc:
        return False, f"Shabbat check failed: {type(exc).__name__}: {exc}"


def _hash(path: Path) -> str:
    if not path.is_file():
        raise ValueError(f"not a local regular file: {path}")
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _destination(target: Path, relative: str) -> Path:
    path = target / relative
    root = target.resolve() / "media"
    if not root.is_relative_to(target.resolve()) or root not in path.resolve().parents:
        raise ValueError("media path resolves outside target/media")
    return path


def _approval_required(tenant: Tenant, slot: Slot) -> bool:
    return tenant.approval.mode == "manual" or slot.kind in tenant.approval.require_for_kinds


def _tokens(store: Store, tenant: Tenant, slot: Slot, channel_map: dict[str, str],
            legacy: LegacyConfig | None) -> list[str]:
    """Engine channel tokens of the slot's legacy-owned channels, in channel order.

    The token is a function of the channel type, so the approval hash (which holds the channel config) also covers
    where the content goes. A `--map` entry can only name the one token its type allows; with a legacy config the
    account of the channel must be the one the engine publishes to."""
    tokens = []
    for cid in slot.channel_ids:
        if store.active_publisher(tenant.slug, cid) != ActivePublisher.LEGACY_AUTOPOST:
            continue
        channel = tenant.channel(cid)
        token = channel_map.get(cid, TYPED_TOKEN.get(channel.type))
        if token is None:
            raise ValueError(f"no legacy token for channel {cid}")
        if token != TYPED_TOKEN.get(channel.type, UNTYPED_TOKEN):
            raise ValueError(f"channel {cid} of type {channel.type} cannot be exported as {token!r}")
        if legacy is not None and token in {"fb", "ig"}:
            account = legacy.page_id if token == "fb" else legacy.ig_id
            if account is None or account != channel.external_id:
                raise ValueError(f"channel {cid} account differs from the legacy {token} account")
        tokens.append(token)
    return tokens


def _stale(store: Store, tenant: Tenant, entry: dict, channel_map: dict[str, str],
           legacy: LegacyConfig | None) -> str | None:
    """Factory facts that may have changed since planning, read again under the plan lock (cancel, revision, live
    approval, channel owner). Database reads only: media bytes were verified when they were copied. Errors deny."""
    mark = entry["cf"]
    try:
        slot = store.get_slot(tenant.slug, entry["id"])
        if slot.cancelled or slot.missed:
            return "slot cancelled" if slot.cancelled else "slot missed"
        if slot.version != mark["version"] or slot.approved_hash != mark["hash"]:
            return "slot changed since planning"
        if _approval_required(tenant, slot) and not (slot.approved_version == slot.version and store._journaled(slot)):
            return "approval is no longer live"
        if _tokens(store, tenant, slot, channel_map, legacy) != entry["channels"]:
            return "channel ownership changed since planning"
    except Exception as exc:  # noqa: BLE001 - the plan must not keep what cannot be re-proved
        return f"recheck failed: {type(exc).__name__}: {exc}"
    return None


def _entry(store: Store, tenant: Tenant, slot: Slot, competing: list[Slot], target: Path,
           legacy: LegacyConfig | None, channel_map: dict[str, str]) -> tuple[dict, list[MediaCopy]] | None:
    channels = _tokens(store, tenant, slot, channel_map, legacy)
    if not channels:
        return None
    if slot.cancelled or slot.missed:
        raise ValueError("slot cancelled" if slot.cancelled else "slot missed")
    if not ID_RE.fullmatch(slot.id):
        raise ValueError("invalid legacy slot id")
    if len(set(channels)) != len(channels):
        raise ValueError("two channels map to one legacy token: the engine would publish twice")
    approval_required = _approval_required(tenant, slot)
    # Cheap field check first; hashing every media file of every unapproved or old slot on each run is waste.
    if approval_required and not (slot.approved_version == slot.version and slot.approved_hash is not None):
        raise ValueError("approval required for current version")
    try:
        violations = planner.admit(slot, tenant, competing)
    except Exception as exc:
        raise ValueError(f"policy evaluation failed: {exc}") from exc
    if violations:
        raise ValueError("; ".join(violations))
    local = slot.at.astimezone(ZoneInfo(tenant.timezone))
    at = local.strftime("%Y-%m-%dT%H:%M")
    instant = datetime.fromisoformat(at).replace(tzinfo=ZoneInfo(tenant.timezone)).astimezone(timezone.utc)
    if instant != slot.at.astimezone(timezone.utc).replace(second=0, microsecond=0):
        raise ValueError("DST fold cannot round-trip through legacy local time")
    exported = [slot.for_channel(c) for c in slot.channel_ids
                if store.active_publisher(tenant.slug, c) == ActivePublisher.LEGACY_AUTOPOST]
    own = exported[0]
    if any((other.caption, other.media_ids) != (own.caption, own.media_ids) for other in exported):
        raise ValueError("legacy publishes one text and one file list for all its channels, this slot has several")
    assets = store.media(own)
    kind = {Kind.POST: "photos", Kind.REEL: "reel", Kind.STORY: "story"}.get(slot.kind)
    if kind is None:
        raise ValueError("invalid legacy kind")
    if not 1 <= len(assets) <= 10:
        raise ValueError("legacy requires 1-10 files")
    if kind == "photos" and any(a.kind != "photo" for a in assets):
        raise ValueError("post requires photo assets")
    if kind == "reel" and (len(assets) != 1 or assets[0].kind != "video"):
        raise ValueError("reel requires exactly one video")
    if kind == "story" and len(assets) != 1:
        raise ValueError("story requires exactly one asset")
    if not own.caption.strip():
        raise ValueError("caption must not be blank")
    if not set(channels) <= TOKENS or (legacy and not set(channels) <= set(legacy.channels)):
        raise ValueError("channels outside legacy allowed set")
    if "gbp" in channels and (kind != "photos" or not 0 < len(own.caption.replace("{link}", "").strip()) <= 1500):
        raise ValueError("gbp needs photos and a summary of 1-1500 chars")
    if legacy and not legacy.hours[0] <= local.hour + local.minute / 60 <= legacy.hours[1]:
        raise ValueError("outside legacy hours")
    allowed, reason = _shabbat(instant, tenant, "video" if any(a.kind == "video" for a in assets) else "photo")
    if not allowed:
        raise ValueError(reason)
    if approval_required and not (slot.approved_hash == store.content_hash(slot) and store._journaled(slot)):
        raise ValueError("approval required for current content and live journal row")
    media = []
    for asset in assets:
        if asset.source.lower().startswith(("http://", "https://")):
            raise ValueError("http(s) media source is not a local file")
        if asset.sha256 is None or not re.fullmatch(r"[a-f0-9]{64}", asset.sha256):
            raise ValueError("media needs a pinned sha256")
        source = Path(asset.source)
        if _hash(source) != asset.sha256:
            raise ValueError("media changed since approval")
        suffix = source.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            raise ValueError("media file needs a plain extension (.jpg, .mp4)")
        relative = f"media/cf/{asset.sha256}{suffix}"
        dest = _destination(target, relative)
        if dest.exists() and _hash(dest) != asset.sha256:
            raise ValueError("immutable media path holds other bytes")
        media.append(MediaCopy(source, relative, asset.sha256))
    return {"id": slot.id, "at": at, "kind": kind, "channels": channels,
            "files": [m.relative for m in media], "caption": own.caption,
            "cf": {"tenant": tenant.slug, "slot": slot.id, "version": slot.version, "hash": slot.approved_hash}}, media


def _assemble(target: Path, desired: Desired, media: dict[str, list[MediaCopy]], current: tuple,
              slug: str, allowed: bool, restriction: str, rejected: dict[str, str]) -> ExportPlan:
    before, approvals, state = current
    foreign_ids = {_identity(entry) for entry in before if not _owned(entry, slug)}
    rejected = {sid: "id used by a foreign slot" if sid in foreign_ids else reason
                for sid, reason in rejected.items()}
    after, approved, decisions = merge(desired, before, approvals, state, slug, allowed)
    decisions = [Decision(d.slot_id, d.action, rejected.get(d.slot_id, d.reason)
                          if d.action == "withdraw" else d.reason) for d in decisions]
    reported = {d.slot_id for d in decisions if d.action in {"withdraw", "frozen", "skip"}}
    decisions.extend(Decision(sid, "skip", reason) for sid, reason in rejected.items() if sid not in reported)
    decisions = [Decision(d.slot_id, "frozen", "present in state.json") if d.slot_id in state else d
                 for d in decisions]
    active = {d.slot_id for d in decisions if d.action in {"export", "update", "keep"}}
    copies = {m.relative: m for sid in active for m in media.get(sid, [])
              if allowed and not _destination(target, m.relative).exists()}
    return ExportPlan(target, before, approvals, after, approved, decisions,
                      [copies[k] for k in sorted(copies)], allowed, restriction, desired, media, rejected)


# Since 11.12.2026 the engine keeps approvals in a private authority directory beside its runtime
# (engine.py `authority_root`: `<runtime parent>/.autopost-snapshots/<tenant>`) and reads only v2 records with a
# frozen snapshot; a fingerprint string in `<target>/approvals.json` is never an approval there. The factory does not
# become a second writer of that authority (DECISIONS 2026-12-14), so the bridge refuses such an engine outright.
ENGINE_AUTHORITY_DIR = ".autopost-snapshots"


def engine_v2_authority(target: Path) -> Path | None:
    """The engine's approval authority beside `target`, if the engine there is v2 (it has created the directory).

    The engine takes `runtime.parent` of the path it is configured with; the bridge only has `target`, so both the
    lexical parent and the parent after resolving symlinks are checked and either one present means v2."""
    for base in (Path(os.path.abspath(target)), Path(target).resolve()):
        authority = base.parent / ENGINE_AUTHORITY_DIR
        if authority.exists():
            return authority
    return None


def plan_export(store: Store, tenant: Tenant, target: str | Path, *, now: datetime | None = None,
                legacy: LegacyConfig | None = None, channel_map: dict[str, str] | None = None) -> ExportPlan:
    target = Path(target)
    if not target.is_dir():
        raise ValueError("target must be an existing directory")
    authority = engine_v2_authority(target)
    if authority is not None:
        raise ValueError(f"engine approval v2 at {authority}: the bridge does not write engine approvals "
                         "(DECISIONS 2026-12-14); publish these channels through Postiz")
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if legacy and legacy.timezone != tenant.timezone:
        raise ValueError("legacy timezone differs from tenant timezone")
    current = _read(target)
    allowed, restriction = _shabbat(now, tenant, None)
    desired, media, rejected = {}, {}, {}
    # Caps and gaps are judged in precedence order, so two slots that clash never both lose: what the engine already
    # holds (plan or state.json) comes first, then the earlier time. A slot that will not go out takes nobody's room.
    held = set(current[2]) | {_identity(e) for e in current[0] if _owned(e, tenant.slug)}
    ranked = sorted(store.slots(tenant.slug), key=lambda s: (s.id not in held, s.at.astimezone(timezone.utc), s.id))
    archived = {delivery.slot_id for delivery in store.deliveries(tenant.slug)
                if is_imported_delivery_key(delivery.delivery_key)}
    out: set[str] = set()
    for index, slot in enumerate(ranked):
        if slot.id in current[2]:
            # Include a frozen decision even if the engine has already removed its plan entry.
            rejected[slot.id] = "present in state.json"
            continue
        if slot.id in archived:
            rejected[slot.id] = "legacy publication history"
            out.add(slot.id)
            continue
        try:
            competing = [s for s in ranked[:index] if s.id not in out]
            mapped = _entry(store, tenant, slot, competing, target, legacy, channel_map or {})
            if mapped is not None:
                entry, media[slot.id] = mapped
                desired[slot.id] = entry, legacy_fingerprint(entry)
        except (ValueError, OSError) as exc:
            rejected[slot.id] = str(exc)
            out.add(slot.id)
        except Exception as exc:  # noqa: BLE001 - one broken slot must not stop the withdrawal of the others
            rejected[slot.id] = f"{type(exc).__name__}: {exc}"
            out.add(slot.id)
    return _assemble(target, desired, media, current, tenant.slug, allowed, "" if allowed else restriction, rejected)


def _copy(target: Path, media: MediaCopy) -> None:
    dest = _destination(target, media.relative)
    if dest.exists():
        if _hash(dest) != media.sha256:
            raise ValueError("immutable media path holds other bytes")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".cf-", delete=False) as output:
            tmp = Path(output.name)
            digest = hashlib.sha256()
            with media.source.open("rb") as source:
                while block := source.read(1024 * 1024):
                    digest.update(block)
                    output.write(block)
            output.flush()
            os.fsync(output.fileno())  # a crash after the rename must not leave a truncated "immutable" file
        if digest.hexdigest() != media.sha256:
            raise ValueError("media changed since approval")
        tmp.chmod(0o444)
        # Concurrent bridges can only install the same verified digest at this path.
        if dest.exists():
            if _hash(dest) != media.sha256:
                raise ValueError("immutable media path holds other bytes")
        else:
            os.replace(tmp, dest)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _save(path: Path, value: Any) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def export(store: Store, tenant: Tenant, target: str | Path, *, apply: bool = False,
           now: datetime | None = None, legacy: LegacyConfig | None = None,
           channel_map: dict[str, str] | None = None) -> ExportPlan:
    plan = plan_export(store, tenant, target, now=now, legacy=legacy, channel_map=channel_map)
    if not apply:
        return plan
    journaled = set()

    def journal(candidate: ExportPlan) -> None:
        for decision in candidate.decisions:
            if decision.action not in {"export", "update", "withdraw"}:
                continue
            event = "bridge_withdraw" if decision.action == "withdraw" else "bridge_export"
            key = (decision.slot_id, event)
            if key in journaled:
                continue
            entry = next(s for s in (candidate.current_slots if event == "bridge_withdraw" else candidate.slots)
                         if _identity(s) == decision.slot_id)
            store.event(tenant.slug, event, slot_id=decision.slot_id,
                        details={"target": str(plan.target), "legacy_fingerprint": legacy_fingerprint(entry),
                                 "files": entry["files"]})
            journaled.add(key)

    journal(plan)
    desired, rejected = dict(plan.desired), dict(plan.rejected)
    active = {d.slot_id for d in plan.decisions if d.action in {"export", "update", "keep"}}
    if plan.additions_allowed:
        for sid in sorted(active):
            try:
                for media in plan.media[sid]:
                    _copy(plan.target, media)
            except (ValueError, OSError) as exc:
                desired.pop(sid, None)
                rejected[sid] = str(exc)
    with (plan.target / ".plan.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            allowed, restriction = plan.additions_allowed, plan.restriction
            # Copying and waiting for the lock take time: a cancel, revision, lost approval or cutover of a channel
            # that happened meanwhile must not be written back as if it were still approved.
            for sid, (entry, _) in list(desired.items()):
                reason = _stale(store, tenant, entry, channel_map or {}, legacy)
                if reason:
                    del desired[sid]
                    rejected[sid] = reason
            current = _read(plan.target)
            applied = _assemble(plan.target, desired, plan.media, current, tenant.slug, allowed, restriction, rejected)
            # An id that was blocked at planning time (and so never copied) may have been freed by another writer.
            unready = {d.slot_id for d in applied.decisions if d.action in {"export", "update"}
                       and not all(_destination(plan.target, m.relative).is_file() for m in plan.media[d.slot_id])}
            if unready:
                for sid in unready:
                    del desired[sid]
                    rejected[sid] = "media not copied: the id was blocked when the export was planned"
                applied = _assemble(plan.target, desired, plan.media, current, tenant.slug,
                                    allowed, restriction, rejected)
            # The window may have opened while media was copied, the lock awaited or the rows above read: it is asked
            # LAST, after every read of this apply and right before the journal and the writes, on a clock taken here.
            # Opened: nothing is added, the plan is only withdrawn from.
            if allowed:
                allowed, why = _shabbat(now if now is not None else datetime.now(timezone.utc), tenant, None)
                if not allowed:
                    restriction = f"window changed during apply: {why}"
                    applied = _assemble(plan.target, desired, plan.media, current, tenant.slug,
                                        allowed, restriction, rejected)
            journal(applied)
            if applied.current_approvals != applied.approvals:
                _save(plan.target / "approvals.json", applied.approvals)
            if applied.current_slots != applied.slots:
                _save(plan.target / "slots.json", applied.slots)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return applied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--legacy-config")
    parser.add_argument("--map", action="append", default=[], metavar="FACTORY_ID=TOKEN")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.apply and not args.legacy_config:
            raise ValueError("--apply needs --legacy-config: the engine's own config says which accounts it publishes to")
        mapping = {}
        for item in args.map:
            cid, sep, token = item.partition("=")
            if not sep or not cid or token not in TOKENS:
                raise ValueError(f"invalid channel map: {item}")
            mapping[cid] = token
        tenant = load_tenant(args.tenant)
        legacy = LegacyConfig.load(args.legacy_config) if args.legacy_config else None
        # Opening an uninitialised Store would create files even in dry-run mode.
        if not Path(args.db).is_file():
            raise ValueError("database must already exist")
        with Store(args.db) as store:
            plan = export(store, tenant, args.target, apply=args.apply, legacy=legacy, channel_map=mapping)
        diff = plan.diff()
        if diff:
            print(diff, end="")
        else:
            print("no changes", file=sys.stderr)
        if not plan.additions_allowed:
            print(f"withdrawals only: {plan.restriction}", file=sys.stderr)
        for decision in plan.decisions:
            print(f"{decision.slot_id}: {decision.action}: {decision.reason}", file=sys.stderr)
        return 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
