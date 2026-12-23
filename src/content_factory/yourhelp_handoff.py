"""Read the legacy plan and receipts while the operator holds both legacy flocks."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import stat
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from .config import Schedule
from .models import Slot
from .storage import Store, utc_text

KYIV = ZoneInfo("Europe/Kyiv")
LEGACY_LATENESS = timedelta(hours=3)
CONFIG_NAME = ".tgcamp-handoff.json"
MANUAL_ID = re.compile(r"(?:^|[-_ ])ND[-_ ]?0?(?:8|9|15)(?!\d)", re.IGNORECASE)


def configured_root(db: Path, legacy_root: Path) -> Path:
    """The one trusted file inside the legacy root pairs it with the working database; arguments must agree."""
    root = legacy_root.resolve()
    location = root / CONFIG_NAME
    named = Path(os.environ.get("CF_YOURHELP_HANDOFF_CONFIG", ""))
    if named != location:
        raise ValueError(f"CF_YOURHELP_HANDOFF_CONFIG must be the shared configuration {location}")
    try:
        fd = os.open(location, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot open the shared configuration {location}") from exc
    with os.fdopen(fd, encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("unsafe shared YourHelp configuration file")
        pair = json.load(file)
    if not isinstance(pair, dict) or set(pair) != {"cf_db", "legacy_root"}:
        raise ValueError("invalid shared YourHelp configuration")
    for key, path in (("cf_db", db), ("legacy_root", root)):
        value = pair[key]
        if not isinstance(value, str) or not Path(value).is_absolute() or Path(value) != path.resolve():
            raise ValueError(f"{key} does not match the shared YourHelp configuration")
    if "CF_DB" in os.environ and Path(os.environ["CF_DB"]).resolve() != db:
        raise ValueError("CF_DB does not match the shared YourHelp configuration")
    return root


def _read(path: Path, shape, *, default=None):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if default is not None:
            return default
        raise ValueError(f"cannot read legacy {path.name}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read legacy {path.name}") from exc
    if not isinstance(data, shape):
        raise ValueError(f"invalid legacy {path.name}")
    return data


def plan_bytes(root: Path) -> bytes:
    """The plan version the operator checked; it must still be the live one at commit."""
    try:
        return (root / "slots.json").read_bytes()
    except OSError as exc:
        raise ValueError("cannot read legacy slots.json") from exc


def _slot_id(legacy_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"content-factory:yourhelp:legacy:yourhelp:{legacy_id}"))


def _receipt(entry: dict) -> bool:
    result = entry.get("result")
    successful = entry.get("successful_channels")
    return ((isinstance(result, dict) and "tgcamp" in result)
            or (isinstance(successful, list) and "tgcamp" in successful))


def _delivery_status(entry: dict) -> str | None:
    try:
        record = (entry.get("delivery") or {}).get("channels", {}).get("tgcamp")
    except AttributeError as exc:
        raise ValueError("invalid legacy slot delivery") from exc
    if record is None:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("progress", {}), dict):
        raise ValueError("invalid legacy tgcamp delivery")
    status = record.get("status")
    if (status in ("inflight", "unknown")
            or (status == "retrydue" and record.get("attempts", 0))
            or (status != "confirmed" and record.get("progress", {}).get("message_ids"))):
        raise ValueError("legacy tgcamp delivery is not drained")
    if status not in ("confirmed", "exhausted", "retrydue"):
        raise ValueError("invalid legacy tgcamp delivery state")
    return status


def check_legacy(root: Path, slot: Slot, *, require_plan: bool) -> tuple[
        dict[str, tuple[datetime, str | None]], set[str]]:
    """Return each tgcamp plan row with any explicit reason it cannot be sent."""
    plan = _read(root / "slots.json", list)
    state = _read(root / "slots-state.json", dict)
    rows = {}
    for item in plan:
        if not isinstance(item, dict):
            raise ValueError("invalid legacy plan row")
        channels = item.get("channels")
        if not isinstance(channels, list):
            raise ValueError("invalid legacy plan channels")
        if "tgcamp" not in channels:
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ident or channels.count("tgcamp") != 1 or ident in rows:
            raise ValueError("legacy tgcamp slot does not identify a unique plan row")
        try:
            at = datetime.fromisoformat(item["at"]).replace(tzinfo=KYIV)
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("invalid time for legacy tgcamp slot") from exc
        reason = None
        if _receipt(item):
            reason = "terminal"
        elif (item.get("ask") is not None and item["ask"] is not False) or MANUAL_ID.search(ident):
            reason = "manual"
        rows[ident] = (at, reason)

    closed = set()
    for ident, entry in state.items():
        if not isinstance(entry, dict):
            raise ValueError("invalid legacy slot state")
        status = _delivery_status(entry)
        terminal = (_receipt(entry) or status in ("confirmed", "exhausted") or entry.get("status") == "missed"
                    or ("delivery" not in entry and entry.get("status") in ("posted", "failed")))
        if _slot_id(ident) == slot.id and (status is not None or terminal):
            raise ValueError("next slot already has a legacy tgcamp outcome")
        if terminal:
            closed.add(ident)

    # The patched queue has no tgcamp admission. An earlier attempted effect still needs a definite outcome.
    queue = _read(root / "queue.json", dict, default={"items": []}).get("items")
    if not isinstance(queue, list) or not all(isinstance(item, dict) for item in queue):
        raise ValueError("invalid legacy queue")
    for item in queue:
        status = _delivery_status(item)
        if status in ("confirmed", "exhausted") or _receipt(item):
            ident = item.get("id")
            if not isinstance(ident, str):
                raise ValueError("missing ID for legacy tgcamp queue outcome")
            if _slot_id(ident) == slot.id:
                raise ValueError("next slot already has a legacy tgcamp queue outcome")
            closed.add(ident)

    # Old receipts can outlive the corresponding slots-state entry.
    journal = root / "posted.jsonl"
    open_journal = set()
    try:
        with journal.open(encoding="utf-8") as lines:
            for line in lines:
                if not line.strip():
                    continue
                row = json.loads(line)
                ident = row.get("id")
                targeted = row.get("ch") == "tgcamp"
                receipt = _receipt(row)
                if not isinstance(ident, str) or not (targeted or receipt):
                    continue
                if _slot_id(ident) == slot.id:
                    raise ValueError("next slot already has a legacy tgcamp journal entry")
                if ident in closed:
                    continue
                event = row.get("event")
                if event == "confirmed" or receipt or (
                        event == "exhausted" and not (row.get("progress") or {}).get("message_ids")):
                    open_journal.discard(ident)
                    closed.add(ident)
                elif event in ("progress", "retrydue", "inflight", "unknown", "exhausted"):
                    open_journal.add(ident)
    except FileNotFoundError:
        pass
    except (OSError, AttributeError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("cannot read legacy posted.jsonl") from exc
    if open_journal:
        raise ValueError("legacy tgcamp journal without saved outcome is not drained")
    closed.update(ident for ident, (_, reason) in rows.items() if reason == "terminal")
    closed_ids = {_slot_id(ident) for ident in closed}
    rows = {_slot_id(ident): (at, "terminal" if ident in closed else reason)
            for ident, (at, reason) in rows.items()}
    if slot.id in closed_ids:
        raise ValueError("next slot already has a legacy tgcamp outcome")
    matching = rows.get(slot.id)
    if matching is None:
        if require_plan:
            raise ValueError("next slot has no matching legacy tgcamp plan row")
    else:
        at, reason = matching
        if reason:
            raise ValueError(f"next legacy tgcamp slot is held: {reason}")
        if at != slot.at:
            raise ValueError("next slot time differs from the legacy plan")
    return rows, closed_ids


def check_pending_slots(store: Store, slot: Slot, channel: str,
                        legacy: dict[str, tuple[datetime, str | None]], legacy_closed: set[str],
                        now: datetime) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Reject disputed work, then return the rows held back and the later pending rows only one plan knows."""
    tenant = slot.tenant_slug
    config = store.db.execute("SELECT config FROM tenant WHERE tenant_slug=?", (tenant,)).fetchone()[0]
    lateness = timedelta(minutes=Schedule.model_validate(json.loads(config)["schedule"]).max_lateness_minutes)
    window = store.db.execute("""SELECT starts_at, next_slot_id FROM publisher_handoff
        WHERE tenant_slug=? AND channel_id=?""", (tenant, channel)).fetchone()
    excluded = {row[0] for row in store.db.execute("""SELECT slot_id FROM publisher_handoff_excluded
        WHERE tenant_slug=? AND channel_id=?""", (tenant, channel))}
    factory = {}
    for row in store.db.execute("""SELECT s.id, s.at, s.cancelled, s.missed,
            (EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=sc.tenant_slug
                AND d.channel_id=sc.channel_id AND d.slot_id=sc.slot_id)
             OR EXISTS (SELECT 1 FROM guard_attempt a WHERE a.tenant_slug=sc.tenant_slug
                AND a.channel_id=sc.channel_id AND a.slot_id=sc.slot_id AND a.state='published')
             OR EXISTS (SELECT 1 FROM attempt a WHERE a.tenant_slug=sc.tenant_slug
                AND a.channel_id=sc.channel_id AND a.slot_id=sc.slot_id AND a.state='done')) AS terminal
        FROM slot_channel sc JOIN slot s ON s.tenant_slug=sc.tenant_slug AND s.id=sc.slot_id
        WHERE sc.tenant_slug=? AND sc.channel_id=?""", (tenant, channel)):
        ident = row["id"]
        reason = None
        if row["cancelled"]:
            reason = "cancelled"
        elif row["missed"]:
            reason = "missed"
        elif row["terminal"]:
            reason = "terminal"
        factory[ident] = (datetime.fromisoformat(row["at"]), reason)

    held, unmatched = [], []
    for ident in sorted(factory.keys() | legacy.keys()):
        if ident == slot.id:
            continue
        candidates = []
        factory_row, legacy_row = factory.get(ident), legacy.get(ident)
        factory_reason = factory_row[1] if factory_row else None
        legacy_reason = "terminal" if ident in legacy_closed else (legacy_row[1] if legacy_row else None)
        if factory_row:
            candidates.append(("factory", factory_row[0], factory_reason or (
                f"legacy_{legacy_reason}" if legacy_reason else None), lateness))
        if legacy_row:
            candidates.append(("legacy", legacy_row[0], legacy_reason or factory_reason, LEGACY_LATENESS))
        if ident not in legacy_closed and all(at > slot.at for _, at, _, _ in candidates):
            source, at, reason, _ = candidates[0]
            if len(candidates) == 1 and not reason and ident not in excluded:
                unmatched.append({"slot_id": ident, "source": source, "at": utc_text(at)})
            continue
        for source, at, reason, limit in candidates:
            timestamp = utc_text(at)
            if not reason and ident in excluded:
                reason = "previously_held"
            if not reason and window:
                in_window = (timestamp == window["starts_at"] if ident == window["next_slot_id"]
                             else timestamp > window["starts_at"])
                if not in_window:
                    reason = "outside_previous_handoff"
            if not reason and now - at > limit:
                reason = "expired_for_reconciliation"
            if not reason:
                if at > slot.at:
                    raise ValueError(f"{source} tgcamp pending slot {ident} differs across plans at the handoff")
                state = "due" if at <= now else "future"
                raise ValueError(f"{source} tgcamp pending {state} slot {ident} at {timestamp} must be resolved first")
            held.append({"slot_id": ident, "source": source, "at": timestamp, "reason": reason})
    return held, unmatched
