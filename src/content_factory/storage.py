from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import fcntl
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from typing import Any, Iterator

from pydantic import AwareDatetime

from .config import Tenant
from .models import (ActivePublisher, Asset, AssetOrigin, BotBinding, ChannelContent, Delivery, Member, Model, Part, Result,
                     Role, Slot, State, is_imported_delivery_key, new_id, telegram_message_id,
                     telegram_receipt_fields)

HASH_VERSION = 2
ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,127}")
YOURHELP_TGCAMP = ("yourhelp", "yourhelp-tgcamp")
LEGACY_PUBLICATION_EVENT = "legacy_delivery_projection"


def utc_text(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


def in_handoff_window(slot_id: str, at: str, starts_at: str, next_slot_id: str) -> bool:
    """Whether a handoff moved this slot: the chosen slot at its own time, then everything strictly later."""
    return at == starts_at if slot_id == next_slot_id else at > starts_at


@dataclass(frozen=True)
class PublisherHistory:
    """Checked ownership journal of one channel, read once for many slots: events have no index by channel."""
    current: ActivePublisher
    events: tuple[dict[str, Any], ...]

    @property
    def origin(self) -> ActivePublisher:
        """Who had the channel before the first recorded handoff."""
        return ActivePublisher(self.events[0]["from"]) if self.events else self.current

    def publisher_for(self, slot_id: str, at: datetime) -> ActivePublisher:
        """Who had to send this slot, also after later handoffs."""
        owner = self.origin
        for event in self.events:
            # Boundaries only grow. A held slot stays with the side that had it; at a rollback that includes sent ones.
            if (slot_id in event["held"]
                    or not in_handoff_window(slot_id, utc_text(at), event["starts_at"], event["next_slot_id"])):
                break
            owner = ActivePublisher(event["to"])
        return owner


class Via(StrEnum):
    """Channel an approval came through. IMPORT is journal history only and never approves anything."""
    BOT = "bot"
    ADMIN = "admin"
    GRANT = "grant"
    CLI = "cli"
    IMPORT = "import"


# bot and admin approvals answer a card the approver saw, so they must present its nonce.
CARD_VIA = (Via.BOT, Via.ADMIN)
DIRECT_VIA = (Via.GRANT, Via.CLI)


class ApprovalError(ValueError):
    pass


class ApprovalDenied(ApprovalError):
    """The actor or channel is not allowed to approve for this tenant; recorded in the event log."""


class LegacyOwnershipError(ValueError):
    """A planned legacy slot includes a channel outside legacy ownership."""


def require_legacy_publishers(owners: Iterable[ActivePublisher], importer: str) -> None:
    expected = ActivePublisher(f"legacy_{importer}")
    if any(owner != expected for owner in owners):
        raise LegacyOwnershipError(f"planned import requires legacy-owned channels for {importer} ({expected})")


class ApprovalChallenge(Model):
    tenant_slug: str
    slot_id: str
    nonce: str
    slot_version: int
    content_hash: str
    expires_at: AwareDatetime


class ApprovalRecord(Model):
    id: str
    tenant_slug: str
    slot_id: str
    slot_version: int
    content_hash: str
    actor: str
    via: Via
    nonce: str | None
    ts: AwareDatetime


def media_digest(asset: Asset) -> dict[str, Any]:
    """What is published, not where it lives: the byte digest of a local file.

    A remote asset is fetched by the provider and no code path verifies those bytes against sha256, so its URL gates
    the approval whatever digest it claims. Otherwise swapping the URL (or local path -> URL) keeps a stale approval.
    """
    entry: dict[str, Any] = {"kind": asset.kind, "sha256": asset.sha256, "size": asset.size,
                             "width": asset.width, "height": asset.height, "duration": asset.duration}
    if asset.sha256 is None or asset.source.startswith(("http://", "https://")):
        entry["source"] = asset.source
    return entry


def execution_payload(slot: Slot, channels: list[dict[str, Any]], media: list[Asset]) -> dict[str, Any]:
    """Canonical per-channel publish payload (PLAN-PLATFORM 4 п.1). Every part of it gates the approval."""
    when = slot.at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    digests = [media_digest(a) for a in media]
    by_id = {a.id: digest for a, digest in zip(media, digests)}

    def content(channel_id: str) -> dict[str, Any]:
        if not slot.channel_content:  # byte-identical to the payload approved before channels had their own content
            return {"text": slot.caption, "media": digests}
        own = slot.for_channel(channel_id)
        return {"text": own.caption, "media": [by_id[a] for a in own.media_ids]}

    return {"v": HASH_VERSION, "tenant": slot.tenant_slug, "kind": str(slot.kind), "when_utc": when,
            "channels": [{"config": config, **content(config["id"])}
                         for config in sorted(channels, key=lambda c: c["id"])]}


def payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class LockedError(RuntimeError):
    pass


def lock_file(db_path: str | Path) -> Path:
    path = Path(db_path).resolve()
    return path.with_suffix(path.suffix + ".lock")


@contextmanager
def existing_lock(path: Path) -> Iterator[Callable[[], None]]:
    """Lock the live inode and let the caller recheck it before committing."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise LockedError(f"not a regular lock file: {path.name}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)

        def verify() -> None:
            if not os.path.samestat(before, opened) or not os.path.samestat(opened, path.lstat()):
                raise LockedError(f"lock file changed: {path.name}")

        verify()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockedError(f"lock is busy: {path.name}") from exc
        verify()
        yield verify
    finally:
        os.close(fd)


def lock_is_held(db_path: str | Path) -> bool | None:
    """Whether a live process holds the database lock (a tick or a migration): True held, False free, None cannot be
    told (no lock file yet, no permission). Used by the health watchdog to tell a long tick from a dead one: the
    kernel drops a flock when its process dies. A shared non-blocking probe, released at once; it never waits."""
    try:
        fd = os.open(lock_file(db_path), os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def migration_files(directory: Path | None = None) -> list[tuple[int, str, str, str]]:
    """(version, file name, sha256, sql) of every migration shipped with this code, in order."""
    source = directory or files("content_factory").joinpath("migrations")
    checkout = Path(__file__).resolve().parents[2] / "migrations"
    if directory is None and checkout.is_dir() and (checkout.parent / "pyproject.toml").is_file():
        source = checkout
    migrations = []
    for path in sorted(source.iterdir(), key=lambda p: p.name):
        match = re.fullmatch(r"(\d{3})_.+\.sql", path.name)
        if match:
            sql = path.read_text()
            migrations.append((int(match[1]), path.name, hashlib.sha256(sql.encode()).hexdigest(), sql))
    return migrations


class Store:
    def __init__(self, path: str | Path, *, read_only: bool = False, existing: bool = False):
        self.path = Path(path).resolve()
        if read_only:
            uri = self.path.as_uri() + "?mode=ro"
            # A checkpointed shadow DB needs no WAL or SHM files created by the reader.
            if not any(self.path.with_name(self.path.name + suffix).exists() for suffix in ("-wal", "-journal")):
                uri += "&immutable=1"
            self.db = sqlite3.connect(uri, uri=True, timeout=10)
        elif existing:
            # Operator handoff must neither create a database nor wait for a busy writer.
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if not read_only and not existing:
            self.db.execute("PRAGMA journal_mode=WAL")

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    @contextmanager
    def lock(self) -> Iterator[None]:
        with lock_file(self.path).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockedError("another tick or migration holds the database lock") from exc
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def migrate(self, directory: Path | None = None) -> None:
        migrations = migration_files(directory)

        def pending() -> list:
            exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
            applied = {r["version"]: r for r in self.db.execute("SELECT * FROM schema_migrations")} if exists else {}
            for version, name, checksum, _ in migrations:
                if version in applied and (applied[version]["checksum"] != checksum or applied[version]["name"] != name):
                    raise ValueError(f"migration {name} changed after application")
            return [m for m in migrations if m[0] not in applied]

        if not pending():
            return
        with self.lock():
            # Migration metadata is global; '__schema__' is a reserved non-tenant scope.
            self.db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY, tenant_slug TEXT NOT NULL DEFAULT '__schema__',
                name TEXT NOT NULL, checksum TEXT NOT NULL)""")
            self.db.commit()
            for version, name, checksum, sql in pending():
                try:
                    self.db.executescript("BEGIN IMMEDIATE;\n" + sql)
                    self.db.execute("INSERT INTO schema_migrations(version,name,checksum) VALUES(?,?,?)",
                                    (version, name, checksum))
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    raise

    def register(self, tenant: Tenant) -> None:
        # The owner is runtime state: excluded from stored config and never updated here (see set_active_publisher).
        snapshot = {"channels": {"__all__": {"active_publisher"}}}
        try:
            with self.db:
                self.db.execute("""INSERT INTO tenant(tenant_slug,name,config,postiz_org_id,postiz_api_key_ref)
                    VALUES(?,?,?,?,?) ON CONFLICT(tenant_slug) DO UPDATE SET name=excluded.name,
                    config=excluded.config,postiz_org_id=excluded.postiz_org_id,
                    postiz_api_key_ref=excluded.postiz_api_key_ref
                    WHERE tenant.name IS NOT excluded.name OR tenant.config IS NOT excluded.config
                        OR tenant.postiz_org_id IS NOT excluded.postiz_org_id
                        OR tenant.postiz_api_key_ref IS NOT excluded.postiz_api_key_ref""",
                    (tenant.slug, tenant.name, tenant.model_dump_json(by_alias=True, exclude=snapshot),
                     tenant.postiz_org_id, tenant.postiz_api_key_ref))
                for channel in tenant.channels:
                    self.db.execute("""INSERT INTO channel(tenant_slug,id,config,active_publisher) VALUES(?,?,?,?)
                        ON CONFLICT(tenant_slug,id) DO UPDATE SET config=excluded.config
                        WHERE channel.config IS NOT excluded.config""",
                                    (tenant.slug, channel.id, channel.model_dump_json(exclude={"active_publisher"}),
                                     channel.active_publisher))
        except sqlite3.IntegrityError as exc:
            message = str(exc)  # SQLite names the column or the index, by version
            if tenant.postiz_org_id and "postiz_org" in message:
                raise ValueError(f"postiz_org_id {tenant.postiz_org_id!r} is already bound to another tenant") from exc
            if tenant.postiz_api_key_ref and ("postiz_api_key_ref" in message or "postiz_key" in message):
                raise ValueError(
                    f"postiz_api_key_ref {tenant.postiz_api_key_ref!r} is already used by another tenant") from exc
            raise

    def active_publisher(self, tenant: str, channel_id: str) -> ActivePublisher:
        row = self.db.execute("SELECT active_publisher FROM channel WHERE tenant_slug=? AND id=?",
                              (tenant, channel_id)).fetchone()
        if row is None:
            raise ValueError(f"unknown channel {channel_id!r} for tenant {tenant}")
        return ActivePublisher(row[0])

    def channel_config(self, tenant: str, channel_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT config FROM channel WHERE tenant_slug=? AND id=?", (tenant, channel_id)).fetchone()
        if row is None:
            raise ValueError(f"unknown channel {channel_id!r} for tenant {tenant}")
        return json.loads(row[0])

    def slot_in_publisher_window(self, slot: Slot, channel_id: str) -> bool:
        if (slot.tenant_slug, channel_id) != YOURHELP_TGCAMP:
            return True
        h = self.db.execute("""SELECT starts_at, next_slot_id FROM publisher_handoff
            WHERE tenant_slug=? AND channel_id=?""", (slot.tenant_slug, channel_id)).fetchone()
        excluded = self.db.execute("""SELECT 1 FROM publisher_handoff_excluded
            WHERE tenant_slug=? AND slot_id=? AND channel_id=?""", (slot.tenant_slug, slot.id, channel_id)).fetchone()
        if excluded or h is None:
            return not excluded
        return in_handoff_window(slot.id, utc_text(slot.at), h["starts_at"], h["next_slot_id"])

    def publisher_history(self, tenant: str, channel_id: str) -> PublisherHistory:
        """Ownership journal of a channel. Refuses when it disagrees with the current owner or boundary."""
        current = self.active_publisher(tenant, channel_id)
        # Events are only appended, so rowid is their order even when two share a timestamp.
        rows = self.db.execute("""SELECT details FROM event_log WHERE tenant_slug=? AND event='active_publisher_changed'
            AND json_extract(details,'$.channel_id')=? ORDER BY rowid""", (tenant, channel_id)).fetchall()
        stored = self.db.execute("""SELECT starts_at, next_slot_id FROM publisher_handoff
            WHERE tenant_slug=? AND channel_id=?""", (tenant, channel_id)).fetchone()
        excluded = {row[0] for row in self.db.execute("""SELECT slot_id FROM publisher_handoff_excluded
            WHERE tenant_slug=? AND channel_id=?""", (tenant, channel_id))}
        broken = f"ownership journal of channel {channel_id} is inconsistent"
        try:
            events = tuple({**{key: details[key] for key in ("from", "to", "starts_at", "next_slot_id")},
                            "held": frozenset(item["slot_id"] for item in details["held_slots"])}
                           for details in (json.loads(row[0]) for row in rows))
            owners = [(ActivePublisher(event["from"]), ActivePublisher(event["to"])) for event in events]
            starts = [event["starts_at"] for event in events]
            canonical = all(utc_text(datetime.fromisoformat(at)) == at for at in starts)
        except (ValueError, TypeError, LookupError) as exc:
            raise ValueError(broken) from exc
        if not events:
            if stored is not None or excluded:
                raise ValueError(broken)
            return PublisherHistory(current, events)
        if (not canonical or stored is None or owners[-1][1] != current
                or (stored["starts_at"], stored["next_slot_id"]) != (starts[-1], events[-1]["next_slot_id"])
                or excluded != frozenset().union(*(event["held"] for event in events))
                or any(before == after for before, after in owners)
                or any(left[1] != right[0] for left, right in zip(owners, owners[1:]))
                or any(left >= right for left, right in zip(starts, starts[1:]))):
            raise ValueError(broken)
        return PublisherHistory(current, events)

    def set_active_publisher(self, tenant: str, channel_id: str, owner: ActivePublisher, *,
                             expected: ActivePublisher, legacy_root: Path | None = None,
                             next_slot_id: str | None = None) -> list[dict[str, str]]:
        """Drain and compare-and-swap under the same writer lock used for Postiz admission.

        Returns the later pending slots only one of the two plans knows (YourHelp tgcamp)."""
        from .guard_journal import publisher_handoff_blocker

        managed = (tenant, channel_id) == YOURHELP_TGCAMP
        if managed:
            if legacy_root is None or next_slot_id is None:
                raise ValueError("YourHelp tgcamp requires the legacy root and next slot for handoff")
            allowed = {ActivePublisher.FACTORY, ActivePublisher.LEGACY_YOURHELP}
            if expected not in allowed or owner not in allowed:
                raise ValueError("YourHelp tgcamp can move only between factory and legacy_yourhelp")
        elif legacy_root is not None or next_slot_id is not None:
            raise ValueError("a coordinated legacy handoff is available only for YourHelp tgcamp")

        with ExitStack() as stack:
            checks = []
            if managed:
                from .yourhelp_handoff import configured_root, plan_bytes

                root = configured_root(self.path, legacy_root)
                for path in (root / ".slots.lock", root / ".queue.lock", lock_file(self.path)):
                    checks.append(stack.enter_context(existing_lock(path)))
                plan = plan_bytes(root)
            else:
                stack.enter_context(self.lock())
            timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.db.execute("PRAGMA busy_timeout=0")
            stack.callback(self.db.execute, f"PRAGMA busy_timeout={timeout}")
            stack.enter_context(self.db)
            self.db.execute("BEGIN IMMEDIATE")
            current = self.active_publisher(tenant, channel_id)
            if current != expected:
                raise ValueError(f"channel {channel_id} is owned by {current.value}, expected {expected.value}")
            if owner == current:
                raise ValueError(f"channel {channel_id} is already owned by {owner.value}")
            if managed and owner == ActivePublisher.FACTORY:
                # A dry publisher records "published" without sending, so both sides would skip the post in silence.
                config = self.channel_config(tenant, channel_id)
                if config.get("publisher") in (None, "dry"):
                    raise ValueError(f"channel {channel_id} cannot move to factory: publisher is {config.get('publisher')}")
                for name in ("external_id", "secret_ref"):
                    if not (config.get(name) or "").strip():
                        raise ValueError(f"channel {channel_id} cannot move to factory: {name} is empty")
            blocker = publisher_handoff_blocker(self, tenant, channel_id)
            if blocker:
                raise ValueError(f"channel {channel_id} is not drained: {blocker}")
            # A deferral had no public effect, and the tick never retries it once its slot is missed or cancelled.
            delivery = self.db.execute("""SELECT d.state FROM delivery d
                JOIN slot s ON s.tenant_slug=d.tenant_slug AND s.id=d.slot_id
                WHERE d.tenant_slug=? AND d.channel_id=? AND d.state NOT IN ('published','failed')
                  AND NOT (d.state='deferred' AND (s.missed OR s.cancelled)) LIMIT 1""",
                                       (tenant, channel_id)).fetchone()
            if delivery is not None:
                raise ValueError(f"channel {channel_id} is not drained: delivery {delivery['state']}")
            details = {"channel_id": channel_id, "from": current.value, "to": owner.value}
            if managed:
                details.update(self._handoff_slot(tenant, channel_id, next_slot_id, owner, root))
                details["expected"] = expected.value
            elif owner == ActivePublisher.FACTORY:
                # Imported planned slots carry no approval audit (auto tenants): the legacy engine still holds them,
                # so flipping the channel would publish them twice. Cancel or let them pass first.
                pending = self.db.execute(
                    """SELECT COUNT(*) FROM slot s JOIN slot_channel sc
                         ON sc.tenant_slug=s.tenant_slug AND sc.slot_id=s.id
                       WHERE s.tenant_slug=? AND sc.channel_id=? AND s.at>? AND NOT s.cancelled
                         AND NOT EXISTS (SELECT 1 FROM delivery d
                                         WHERE d.tenant_slug=s.tenant_slug AND d.slot_id=s.id AND d.channel_id=sc.channel_id)
                         AND EXISTS (SELECT 1 FROM event_log e WHERE e.tenant_slug=s.tenant_slug AND e.slot_id=s.id
                                     AND e.event='legacy_slot_imported')""",
                    (tenant, channel_id, utc_text(datetime.now(timezone.utc)))).fetchone()[0]
                if pending:
                    raise ValueError(f"channel {channel_id} cannot move to factory: {pending} imported planned "
                                     "slots (legacy_slot_imported, no deliveries, in the future) still reference it")
            changed = self.db.execute("""UPDATE channel SET active_publisher=?
                WHERE tenant_slug=? AND id=? AND active_publisher=?""",
                                      (owner, tenant, channel_id, expected)).rowcount
            if changed != 1:
                raise ValueError(f"channel {channel_id} owner changed")
            self._event(tenant, "active_publisher_changed", slot_id=next_slot_id, details=details)
            for verify in checks:
                verify()
            if managed:
                if details["starts_at"] <= utc_text(datetime.now(timezone.utc)):
                    raise ValueError("next slot became due before handoff could commit")
                # Last check before the commit, under .slots.lock: catches a writer that ignores the lock.
                if plan_bytes(root) != plan:
                    raise ValueError("legacy plan changed during handoff")
        return details.get("unmatched_slots", [])

    def _handoff_slot(self, tenant: str, channel_id: str, slot_id: str, owner: ActivePublisher,
                      root: Path) -> dict[str, Any]:
        from .yourhelp_handoff import (check_legacy, check_media, check_pending_slots, check_shared_content,
                                       check_shared_time)

        slot = self.get_slot(tenant, slot_id)
        at = utc_text(slot.at)
        previous = self.db.execute("""SELECT starts_at FROM publisher_handoff
            WHERE tenant_slug=? AND channel_id=?""", (tenant, channel_id)).fetchone()
        if (channel_id not in slot.channel_ids or slot.cancelled or slot.missed
                or not self.slot_in_publisher_window(slot, channel_id)
                or (previous is not None and at <= previous["starts_at"])):
            raise ValueError("next slot does not advance the selected channel's handoff")
        for table in ("delivery", "guard_attempt", "attempt"):
            if self.db.execute(f"""SELECT 1 FROM {table}
                WHERE tenant_slug=? AND slot_id=? AND channel_id=? LIMIT 1""",
                               (tenant, slot_id, channel_id)).fetchone():
                raise ValueError(f"next slot already has a {table} record for the selected channel")
        now = datetime.now(timezone.utc)
        if slot.at <= now:
            raise ValueError("next slot must be in the future at handoff")
        legacy, legacy_closed = check_legacy(root, slot, require_plan=owner == ActivePublisher.LEGACY_YOURHELP)
        held, unmatched, shared = check_pending_slots(self, slot, channel_id, legacy, legacy_closed, now)
        if owner == ActivePublisher.FACTORY:
            # Imported from the legacy plan, then removed there: legacy would not send it, so the factory must not.
            lone = [slot_id] * (slot_id not in legacy) + [
                item["slot_id"] for item in unmatched if item["source"] == "factory"]
            gone = [ident for ident in lone if self.db.execute("""SELECT 1 FROM event_log
                WHERE tenant_slug=? AND slot_id=? AND event='legacy_slot_imported' LIMIT 1""",
                (tenant, ident)).fetchone()]
            if gone:
                raise ValueError(f"imported tgcamp slots are no longer in the legacy plan: {', '.join(gone)}. "
                                 "Cancel them with `cf slot cancel` or restore the plan rows, then repeat the handoff")
            check_shared_content(self, root, channel_id, shared, legacy)
            check_media(self.db, slot.at, skip={item["slot_id"] for item in held})
        else:
            check_shared_time(self, shared, legacy)
        self.db.execute("""INSERT INTO publisher_handoff VALUES(?,?,?,?)
            ON CONFLICT(tenant_slug,channel_id) DO UPDATE SET next_slot_id=excluded.next_slot_id,
                starts_at=excluded.starts_at""", (tenant, channel_id, slot_id, at))
        self.db.executemany("INSERT OR IGNORE INTO publisher_handoff_excluded VALUES(?,?,?)",
                            ((tenant, item["slot_id"], channel_id) for item in held))
        return {"next_slot_id": slot_id, "starts_at": at, "held_slots": held, "unmatched_slots": unmatched}

    def add_member(self, member: Member, *, if_same: bool = False) -> str:
        conflict = " ON CONFLICT(tenant_slug,tg_user_id) DO NOTHING" if if_same else ""
        try:
            with self.db:
                added = self.db.execute("""INSERT INTO member(id,tenant_slug,tg_user_id,role,display_name,language,created_at)
                    VALUES(?,?,?,?,?,?,?)""" + conflict,
                    (member.id, member.tenant_slug, member.tg_user_id, member.role, member.display_name,
                     member.language, utc_text(datetime.now(timezone.utc)))).rowcount
                if not added:
                    saved = self.member_by_tg(member.tenant_slug, member.tg_user_id)
                    if saved and saved == member.model_copy(update={"id": saved.id}):
                        return saved.id
                    raise ValueError(f"Telegram member {member.tg_user_id} already has different settings in {member.tenant_slug}")
                self._event(member.tenant_slug, "member_added",
                            details={"member_id": member.id, "role": member.role.value})
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"cannot add member to tenant {member.tenant_slug}: {exc}") from exc
        return member.id

    def get_member(self, tenant: str, member_id: str) -> Member:
        row = self.db.execute("SELECT * FROM member WHERE tenant_slug=? AND id=?", (tenant, member_id)).fetchone()
        if row is None:
            raise ValueError(f"member {member_id} not found for tenant {tenant}")
        return Member.model_validate({k: row[k] for k in Member.model_fields})

    def member_by_tg(self, tenant: str, tg_user_id: int) -> Member | None:
        row = self.db.execute("SELECT * FROM member WHERE tenant_slug=? AND tg_user_id=?",
                              (tenant, tg_user_id)).fetchone()
        return Member.model_validate({k: row[k] for k in Member.model_fields}) if row else None

    def members(self, tenant: str, role: Role | None = None) -> list[Member]:
        query, params = "SELECT * FROM member WHERE tenant_slug=?", [tenant]
        if role is not None:
            query, params = query + " AND role=?", [*params, role]
        return [Member.model_validate({k: r[k] for k in Member.model_fields})
                for r in self.db.execute(query + " ORDER BY created_at,id", params)]

    def bind_bot(self, binding: BotBinding, *, if_same: bool = False) -> None:
        conflict = " ON CONFLICT DO NOTHING" if if_same else ""
        try:
            with self.db:
                added = self.db.execute("""INSERT INTO bot_binding(bot_id,token_ref,mode,secret_token_ref)
                    VALUES(?,?,?,?)""" + conflict,
                    (binding.bot_id, binding.token_ref, binding.mode, binding.secret_token_ref)).rowcount
                if not added:
                    if not self.db.execute("SELECT 1 FROM bot_binding WHERE bot_id=?", (binding.bot_id,)).fetchone():
                        raise ValueError(f"cannot bind bot {binding.bot_id}: token references already in use")
                    expected = binding.model_copy(update={"tenant_slugs": sorted(binding.tenant_slugs)})
                    if self.get_bot(binding.bot_id) == expected:
                        return
                    raise ValueError(f"bot {binding.bot_id} already has a different binding")
                for slug in binding.tenant_slugs:
                    self.db.execute("INSERT INTO bot_binding_tenant(bot_id,tenant_slug) VALUES(?,?)",
                                    (binding.bot_id, slug))
                    self._event(slug, "bot_bound", details={"bot_id": binding.bot_id, "mode": binding.mode.value})
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"cannot bind bot {binding.bot_id}: {exc}") from exc

    def get_bot(self, bot_id: str) -> BotBinding:
        row = self.db.execute("SELECT * FROM bot_binding WHERE bot_id=?", (bot_id,)).fetchone()
        if row is None:
            raise ValueError(f"bot {bot_id} not found")
        slugs = [r[0] for r in self.db.execute(
            "SELECT tenant_slug FROM bot_binding_tenant WHERE bot_id=? ORDER BY tenant_slug", (bot_id,))]
        return BotBinding.model_validate({**dict(row), "tenant_slugs": slugs})

    def _event(self, tenant: str, event: str, *, slot_id: str | None = None,
               delivery_id: str | None = None, details: dict | None = None) -> None:
        self.db.execute("INSERT INTO event_log VALUES(?,?,?,?,?,?,?)",
                        (new_id(), tenant, slot_id, delivery_id, utc_text(datetime.now(timezone.utc)),
                         event, json.dumps(details or {})))

    @staticmethod
    def pin_asset(asset: Asset) -> None:
        if not asset.source.startswith(("http://", "https://")):
            with Path(asset.source).open("rb") as file:
                asset.sha256 = hashlib.file_digest(file, "sha256").hexdigest()
                asset.size = Path(asset.source).stat().st_size

    def add_asset(self, asset: Asset) -> None:
        self.pin_asset(asset)
        with self.db:
            self.db.execute("INSERT INTO asset VALUES(?,?,?)", (asset.id, asset.tenant_slug, asset.model_dump_json()))

    def add_assets(self, tenant: str, assets: list[Asset], *, event: str, details: dict[str, Any] | None = None) -> None:
        """Bulk-register library assets in one transaction, without hashing them: a 19 GB library is digested lazily
        (library.catalog.ensure_digest). All or nothing, journaled as one event."""
        if self.db.execute("SELECT 1 FROM tenant WHERE tenant_slug=?", (tenant,)).fetchone() is None:
            raise ValueError(f"tenant {tenant!r} is not registered in this database")
        if any(a.tenant_slug != tenant for a in assets):
            raise ValueError(f"every asset must belong to tenant {tenant}")
        with self.db:
            self.db.executemany("INSERT INTO asset VALUES(?,?,?)",
                                [(a.id, a.tenant_slug, a.model_dump_json()) for a in assets])
            self._event(tenant, event, details={**(details or {}), "count": len(assets)})

    def get_asset(self, tenant: str, asset_id: str) -> Asset:
        row = self.db.execute("SELECT data FROM asset WHERE tenant_slug=? AND id=?", (tenant, asset_id)).fetchone()
        if row is None:
            raise ValueError(f"asset {asset_id} not found for tenant {tenant}")
        return Asset.model_validate_json(row[0])

    def assets(self, tenant: str) -> list[Asset]:
        """Every asset of the tenant in registration order."""
        return [Asset.model_validate_json(r[0]) for r in self.db.execute(
            "SELECT data FROM asset WHERE tenant_slug=? ORDER BY rowid", (tenant,))]

    def update_asset(self, asset: Asset) -> None:
        with self.db:
            changed = self.db.execute("UPDATE asset SET data=? WHERE tenant_slug=? AND id=?",
                                      (asset.model_dump_json(), asset.tenant_slug, asset.id)).rowcount
        if changed != 1:
            raise ValueError(f"asset {asset.id} not found for tenant {asset.tenant_slug}")

    # Match Slot.for_channel, including an explicit empty list overriding the shared media.
    _CHANNEL_MEDIA = """WITH media AS (
        SELECT sc.tenant_slug,sc.slot_id,sc.channel_id,sa.asset_id
        FROM slot_channel sc JOIN slot_asset sa USING (tenant_slug,slot_id)
        LEFT JOIN slot_channel_content c USING (tenant_slug,slot_id,channel_id)
        WHERE sc.tenant_slug=:tenant AND c.own_media IS NOT 1
        UNION ALL
        SELECT tenant_slug,slot_id,channel_id,asset_id FROM slot_channel_asset WHERE tenant_slug=:tenant)
    """

    def delivered_asset_ids(self, tenant: str) -> set[str]:
        """A failed delivery still counts when a public part went out before the failure."""
        return {r[0] for r in self.db.execute(self._CHANNEL_MEDIA + """
            SELECT asset_id FROM media JOIN delivery d USING (tenant_slug,slot_id,channel_id)
            WHERE d.state IN ('submitting','accepted','published','unknown')
               OR EXISTS (SELECT 1 FROM part p WHERE p.tenant_slug=d.tenant_slug AND p.delivery_id=d.id
                 AND (p.kind<>'message' OR (p.external_id GLOB '[1-9]*' AND p.external_id NOT GLOB '*[^0-9]*')))""",
                                               {"tenant": tenant})}

    def pending_slot_assets(self, tenant: str) -> list[tuple[str, str]]:
        """Frames still waiting for a send or an explicit retry, earliest slot first."""
        rows = self.db.execute(self._CHANNEL_MEDIA + """
            SELECT m.slot_id,m.asset_id FROM media m
            JOIN slot s ON s.tenant_slug=m.tenant_slug AND s.id=m.slot_id
            LEFT JOIN delivery d ON d.tenant_slug=m.tenant_slug AND d.slot_id=m.slot_id AND d.channel_id=m.channel_id
            WHERE NOT (s.cancelled OR s.missed) AND (d.id IS NULL OR d.state='deferred')
            ORDER BY s.at,s.id""", {"tenant": tenant})
        return [(r[0], r[1]) for r in rows]

    def media(self, slot: Slot) -> list[Asset]:
        """Every asset the slot publishes; for one channel pass `slot.for_channel(channel_id)`."""
        assets = []
        for asset_id in slot.all_media_ids:
            row = self.db.execute("SELECT data FROM asset WHERE tenant_slug=? AND id=?",
                                  (slot.tenant_slug, asset_id)).fetchone()
            if row is None:
                raise ValueError(f"asset {asset_id} does not belong to tenant {slot.tenant_slug}")
            asset = Asset.model_validate_json(row[0])
            if asset.tenant_slug != slot.tenant_slug or asset.id != asset_id:
                raise ValueError("asset payload tenant/id mismatch")
            if asset.kind == "voice":
                raise ValueError("voice assets are batch notes and cannot be attached to a slot")
            assets.append(asset)
        return assets

    def add_slot(self, slot: Slot) -> None:
        if any(a.origin == AssetOrigin.HISTORY for a in self.media(slot)):
            raise ValueError("history assets record past posts and cannot be published")
        with self.db:
            self._insert_slot(slot)

    def _insert_slot(self, slot: Slot) -> None:
        registered = {r[0] for r in self.db.execute("SELECT id FROM channel WHERE tenant_slug=?", (slot.tenant_slug,))}
        if not set(slot.channel_ids) <= registered:
            raise ValueError("slot references a channel outside its tenant")
        self.db.execute("""INSERT INTO slot(id,tenant_slug,at,kind,caption,version,approved_version,cancelled)
            VALUES(?,?,?,?,?,?,?,?)""",
                        (slot.id, slot.tenant_slug, utc_text(slot.at), slot.kind, slot.caption,
                         slot.version, slot.approved_version, slot.cancelled))
        self.db.executemany("INSERT INTO slot_channel VALUES(?,?,?)",
                            [(slot.tenant_slug, slot.id, c) for c in slot.channel_ids])
        self.db.executemany("INSERT INTO slot_asset VALUES(?,?,?,?)",
                            [(slot.tenant_slug, slot.id, a, i) for i, a in enumerate(slot.media_ids)])
        self._insert_channel_content(slot)
        self._event(slot.tenant_slug, "slot_added", slot_id=slot.id)

    def _insert_channel_content(self, slot: Slot) -> None:
        for channel_id, own in slot.channel_content.items():
            key = (slot.tenant_slug, slot.id, channel_id)
            self.db.execute("INSERT INTO slot_channel_content VALUES(?,?,?,?,?)",
                            (*key, own.caption, own.media_ids is not None))
            self.db.executemany("INSERT INTO slot_channel_asset VALUES(?,?,?,?,?)",
                                [(*key, a, i) for i, a in enumerate(own.media_ids or [])])

    def _channel_content(self, tenant: str, slot_id: str) -> dict[str, dict[str, Any]]:
        content = {}
        for channel_id, caption, own_media in self.db.execute("""SELECT channel_id,caption,own_media
                FROM slot_channel_content WHERE tenant_slug=? AND slot_id=? ORDER BY channel_id""",
                                                              (tenant, slot_id)).fetchall():
            content[channel_id] = {"caption": caption, "media_ids": [r[0] for r in self.db.execute(
                """SELECT asset_id FROM slot_channel_asset WHERE tenant_slug=? AND slot_id=? AND channel_id=?
                    ORDER BY position""", (tenant, slot_id, channel_id))] if own_media else None}
        return content

    def legacy_publications(self, tenant: str, slot_ids: list[str]) -> dict[str, tuple[set[str], set[str]]]:
        """View-only evidence, returned as (planned, confirmed) channel IDs per slot."""
        if not slot_ids:
            return {}
        channels = {row[0] for row in self.db.execute("SELECT id FROM channel WHERE tenant_slug=?", (tenant,))}
        evidence = {}
        for row in self.db.execute("""SELECT slot_id,details FROM event_log WHERE tenant_slug=? AND event=?
                AND slot_id IN (SELECT value FROM json_each(?)) ORDER BY rowid DESC""",
                (tenant, LEGACY_PUBLICATION_EVENT, json.dumps(slot_ids))):
            if row["slot_id"] in evidence:
                continue
            data = json.loads(row["details"])
            if not isinstance(data, dict):
                continue
            planned, confirmed = data.get("planned"), data.get("confirmed")
            if not isinstance(planned, list) or not isinstance(confirmed, list):
                continue
            evidence[row["slot_id"]] = (
                {channel for channel in planned if isinstance(channel, str) and channel in channels},
                {channel for channel in confirmed if isinstance(channel, str) and channel in channels},
            )
        return evidence

    def _record_legacy_publication(self, slot: Slot, importer: str, legacy_id: str | None,
                                   planned: set[str], confirmed: set[str], *, existing: bool) -> None:
        tenant = slot.tenant_slug
        assigned = {row[0] for row in self.db.execute(
            "SELECT channel_id FROM slot_channel WHERE tenant_slug=? AND slot_id=?", (tenant, slot.id))}
        documented = {row[0] for row in self.db.execute(
            "SELECT channel_id FROM delivery WHERE tenant_slug=? AND slot_id=?", (tenant, slot.id))}
        missing = confirmed - documented
        if not (planned - assigned or missing):
            return  # the normal import already carries all of this evidence
        if existing and not self.db.execute("""SELECT 1 FROM event_log WHERE tenant_slug=? AND slot_id=?
                AND event='legacy_slot_imported' AND json_extract(details,'$.legacy_id')=? LIMIT 1""",
                (tenant, slot.id, legacy_id)).fetchone():
            return
        old_planned, old_confirmed = self.legacy_publications(tenant, [slot.id]).get(slot.id, (set(), set()))
        owners = dict(self.db.execute("SELECT id,active_publisher FROM channel WHERE tenant_slug=?", (tenant,)))
        planned = old_planned or (planned & owners.keys())
        confirmed = old_confirmed | {channel for channel in missing & (assigned | planned)
                                    if owners.get(channel) == f"legacy_{importer}"}
        if (planned, confirmed) != (old_planned, old_confirmed):
            self._event(tenant, LEGACY_PUBLICATION_EVENT, slot_id=slot.id,
                        details={"planned": sorted(planned), "confirmed": sorted(confirmed)})

    def import_legacy_slot(self, slot: Slot, assets: list[Asset], deliveries: list[tuple[Delivery, list[Part]]],
                           *, importer: str, details: dict[str, Any], audit_approval: bool,
                           planned_channels: set[str] | None = None, confirmed_channels: set[str] | None = None) -> bool:
        """Insert one legacy slot and its evidence atomically, with approval audit when requested."""
        tenant = slot.tenant_slug
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not deliveries:
                require_legacy_publishers(
                    (self.active_publisher(tenant, channel) for channel in slot.channel_ids), importer)
            if self.db.execute("SELECT 1 FROM slot WHERE tenant_slug=? AND id=?", (tenant, slot.id)).fetchone():
                if deliveries and (planned_channels or confirmed_channels):
                    self._record_legacy_publication(slot, importer, details.get("legacy_id"),
                                                    planned_channels or set(), confirmed_channels or set(), existing=True)
                return False
            if slot.approved_version is not None or any(asset.tenant_slug != tenant for asset in assets):
                raise ValueError("legacy slot must be unpromoted and reference assets from its tenant")
            if deliveries and {delivery.channel_id for delivery, _ in deliveries} != set(slot.channel_ids):
                raise ValueError("legacy history must have a delivery fence for every channel")
            self.db.executemany("INSERT INTO asset VALUES(?,?,?)",
                                [(asset.id, tenant, asset.model_dump_json()) for asset in assets])
            self._insert_slot(slot)
            for delivery, parts in deliveries:
                if (delivery.tenant_slug, delivery.slot_id) != (tenant, slot.id):
                    raise ValueError("legacy delivery tenant/slot mismatch")
                self._insert_delivery(delivery)
                self._insert_parts(delivery, parts)
            self._event(tenant, "legacy_slot_imported", slot_id=slot.id, details=details)
            if deliveries and planned_channels:
                self._record_legacy_publication(slot, importer, details.get("legacy_id"),
                                                planned_channels, confirmed_channels or set(), existing=False)
            if audit_approval:
                actor = f"import:{importer}"
                now = datetime.now(timezone.utc)
                fingerprint = self.content_hash(slot, media=assets)
                self.db.execute("INSERT INTO approval VALUES(?,?,?,?,?,?,?,?,?)",
                                (new_id(), tenant, slot.id, slot.version, fingerprint, actor, Via.IMPORT,
                                 None, utc_text(now)))
                self._event(tenant, "legacy_approval_imported", slot_id=slot.id,
                            details={"actor": actor, "via": Via.IMPORT, "reason": "legacy approval"})
        return True

    def refresh_legacy_slot(self, slot: Slot, assets: list[Asset], *, importer: str) -> tuple[bool, str | None] | None:
        """Give an imported pending slot the text and media of the current legacy plan: a new version, no approval.

        Returns None for a slot that is not imported yet, else whether it changed and what kept it as it was."""
        tenant = slot.tenant_slug
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute("SELECT 1 FROM slot WHERE tenant_slug=? AND id=?", (tenant, slot.id)).fetchone():
                return None
            saved = self.get_slot(tenant, slot.id)
            if self.deliveries(tenant, slot.id):
                return False, "it has a delivery"
            for channel in saved.channel_ids:
                owner = self.active_publisher(tenant, channel)
                if owner != ActivePublisher(f"legacy_{importer}"):
                    return False, f"channel {channel} is owned by {owner.value}"
            if saved.cancelled or saved.missed:
                return False, "cancelled" if saved.cancelled else "missed"
            if saved.kind != slot.kind or set(saved.channel_ids) != set(slot.channel_ids):
                return False, "the plan gives it another kind or other channels"
            note = None if saved.at == slot.at else "its time only, the plan gives another one (`cf slot move`)"
            if (saved.caption, saved.media_ids, saved.channel_content) == (slot.caption, slot.media_ids, slot.channel_content):
                return False, note
            self.db.executemany("INSERT INTO asset VALUES(?,?,?) ON CONFLICT DO NOTHING",
                                [(asset.id, tenant, asset.model_dump_json()) for asset in assets])
            self.db.execute("""UPDATE slot SET caption=?,version=version+1,approved_version=NULL,approved_hash=NULL
                WHERE tenant_slug=? AND id=?""", (slot.caption, tenant, slot.id))
            for table in ("slot_asset", "slot_channel_asset", "slot_channel_content"):
                self.db.execute(f"DELETE FROM {table} WHERE tenant_slug=? AND slot_id=?", (tenant, slot.id))
            self.db.executemany("INSERT INTO slot_asset VALUES(?,?,?,?)",
                                [(tenant, slot.id, asset_id, i) for i, asset_id in enumerate(slot.media_ids)])
            self._insert_channel_content(slot)
            self._reset_postiz_mirror_backoff(tenant, slot.id)
            self._event(tenant, "legacy_slot_refreshed", slot_id=slot.id,
                        details={"importer": importer, "version": saved.version + 1})
        return True, note

    def get_slot(self, tenant: str, slot_id: str) -> Slot:
        row = self.db.execute("SELECT * FROM slot WHERE tenant_slug=? AND id=?", (tenant, slot_id)).fetchone()
        if row is None:
            raise ValueError(f"slot {slot_id} not found for tenant {tenant}")
        data = dict(row)
        data["channel_ids"] = [r[0] for r in self.db.execute(
            "SELECT channel_id FROM slot_channel WHERE tenant_slug=? AND slot_id=? ORDER BY channel_id", (tenant, slot_id))]
        data["media_ids"] = [r[0] for r in self.db.execute(
            "SELECT asset_id FROM slot_asset WHERE tenant_slug=? AND slot_id=? ORDER BY position", (tenant, slot_id))]
        data["channel_content"] = self._channel_content(tenant, slot_id)
        return Slot.model_validate(data)

    def slots(self, tenant: str) -> list[Slot]:
        return [self.get_slot(tenant, r[0]) for r in self.db.execute(
            "SELECT id FROM slot WHERE tenant_slug=? ORDER BY at,id", (tenant,)).fetchall()]

    def payload(self, slot: Slot, *, media: list[Asset] | None = None) -> dict[str, Any]:
        """The canonical payload the approval hash is taken over; admit diffs the guard's view against it."""
        if media is None:
            media = self.media(slot)
            for asset in media:
                self.pin_asset(asset)
        channels = []
        for channel_id in sorted(slot.channel_ids):
            row = self.db.execute("SELECT config FROM channel WHERE tenant_slug=? AND id=?",
                                  (slot.tenant_slug, channel_id)).fetchone()
            if row is None:
                raise ValueError(f"channel {channel_id} is not registered for tenant {slot.tenant_slug}")
            channels.append(json.loads(row[0]))
        return execution_payload(slot, channels, media)

    def content_hash(self, slot: Slot, *, media: list[Asset] | None = None) -> str:
        return payload_hash(self.payload(slot, media=media))

    def check_approval(self, slot: Slot) -> Slot:
        if slot.approved_version is not None:
            approval_row = self._last_live_approval_rowid(slot)
            try:
                valid = approval_row is not None and slot.approved_hash == self.content_hash(slot)
            except (ValueError, OSError):
                valid = False
            if not valid:
                with self.db:
                    # Hashing can overlap a new approval, including a reapproval with the same digest.
                    self.db.execute("BEGIN IMMEDIATE")
                    if self._last_live_approval_rowid(slot) == approval_row:
                        changed = self.db.execute("""UPDATE slot SET approved_version=NULL,approved_hash=NULL
                            WHERE tenant_slug=? AND id=? AND version=? AND approved_version=? AND approved_hash IS ?""",
                            (slot.tenant_slug, slot.id, slot.version, slot.approved_version, slot.approved_hash)).rowcount
                        if changed:
                            self._event(slot.tenant_slug, "approval_reset", slot_id=slot.id,
                                        details={"version": slot.approved_version,
                                                 "reason": "content or approval record changed"})
                slot.approved_version = None
                slot.approved_hash = None
        return slot

    def _last_live_approval_rowid(self, slot: Slot) -> int | None:
        return self.db.execute("""SELECT MAX(rowid) FROM approval WHERE tenant_slug=? AND slot_id=? AND slot_version=?
            AND content_hash=? AND via!='import'""",
            (slot.tenant_slug, slot.id, slot.approved_version, slot.approved_hash)).fetchone()[0]

    def _journaled(self, slot: Slot) -> bool:
        """The slot columns are a cache: an approval counts only while a live approval row backs it."""
        return self._last_live_approval_rowid(slot) is not None

    # --- approvers --------------------------------------------------------------------------------------------

    @staticmethod
    def _actor(actor: str) -> str:
        if not isinstance(actor, str) or not ACTOR.fullmatch(actor):
            raise ApprovalError("actor is required: a non-empty id such as tg:12345 without spaces")
        return actor

    def add_approver(self, tenant: str, actor: str, *, at: datetime | None = None) -> None:
        self._actor(actor)
        if self.db.execute("SELECT 1 FROM tenant WHERE tenant_slug=?", (tenant,)).fetchone() is None:
            raise ValueError(f"tenant {tenant} is not registered")
        with self.db:
            added = self.db.execute("INSERT INTO approver VALUES(?,?,?) ON CONFLICT DO NOTHING",
                                    (tenant, actor, utc_text(at or datetime.now(timezone.utc)))).rowcount
            if added:
                self._event(tenant, "approver_added", details={"actor": actor})

    def remove_approver(self, tenant: str, actor: str) -> None:
        with self.db:
            removed = self.db.execute("DELETE FROM approver WHERE tenant_slug=? AND actor=?", (tenant, actor)).rowcount
            if removed:
                self._event(tenant, "approver_removed", details={"actor": actor})

    def approvers(self, tenant: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT actor FROM approver WHERE tenant_slug=? ORDER BY actor", (tenant,))]

    def is_approver(self, tenant: str, actor: str) -> bool:
        return self.db.execute("SELECT 1 FROM approver WHERE tenant_slug=? AND actor=?",
                               (tenant, actor)).fetchone() is not None

    def _authorize(self, tenant: str, actor: str, via: Via) -> None:
        if not self.is_approver(tenant, actor):
            raise ApprovalDenied(f"{actor} is not an approver of tenant {tenant}")
        if via == Via.GRANT:
            row = self.db.execute("SELECT config FROM tenant WHERE tenant_slug=?", (tenant,)).fetchone()
            # Unknown kind fails closed: a standing grant is a charity exception, never for commerce (PLAN 7.2).
            if row is None or json.loads(row[0]).get("kind") != "charity":
                raise ApprovalDenied("grant approvals are allowed only for charity tenants")

    # --- approval ---------------------------------------------------------------------------------------------

    def _pinned(self, slot: Slot) -> tuple[list[Asset], list[Asset]]:
        original = self.media(slot)
        media = [a.model_copy(deep=True) for a in original]
        # Hash large files before taking SQLite's writer lock so cancel stays responsive.
        for asset in media:
            self.pin_asset(asset)
        return original, media

    def issue_approval_nonce(self, tenant: str, slot_id: str, *, expires_at: datetime,
                             at: datetime | None = None) -> ApprovalChallenge:
        """Open a card for the slot as it is now. Any edit makes the card stale; it works once, until expires_at."""
        now = at or datetime.now(timezone.utc)
        if expires_at.tzinfo is None or expires_at <= now:
            raise ApprovalError("card expiry must be a future timestamp with a UTC offset")
        slot = self.get_slot(tenant, slot_id)
        if slot.missed:
            raise ApprovalError("cannot approve a missed slot; create a new slot")
        _, media = self._pinned(slot)
        fingerprint = self.content_hash(slot, media=media)
        challenge = ApprovalChallenge(tenant_slug=tenant, slot_id=slot_id, nonce=secrets.token_urlsafe(12),
                                      slot_version=slot.version, content_hash=fingerprint, expires_at=expires_at)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get_slot(tenant, slot_id) != slot:
                raise ApprovalError("slot changed while the card was prepared; issue it again")
            self.db.execute("""INSERT INTO approval_nonce(nonce,tenant_slug,slot_id,slot_version,content_hash,created_at,expires_at)
                VALUES(?,?,?,?,?,?,?)""", (challenge.nonce, tenant, slot_id, slot.version, fingerprint,
                                           utc_text(now), utc_text(expires_at)))
        return challenge

    def approve(self, tenant: str, slot_id: str, *, actor: str, via: Via | str, nonce: str | None = None,
                at: datetime | None = None, clock: Callable[[], datetime] | None = None) -> ApprovalRecord:
        """Approve the slot's current content as `actor`, who must be an approver of the tenant.

        bot/admin approvals answer a card and must present its nonce. cli/grant approve what is stored now.
        `at` fixes the moment; `clock` is read at the atomic step instead, after hashing and the writer lock, so a
        card that expired while the approval waited is refused (a fixed `at` would keep the old moment).
        """
        try:
            via = Via(via)
        except ValueError:
            raise ApprovalError(f"unknown approval channel {via!r}") from None
        if via == Via.IMPORT:
            raise ApprovalError("import records are history and cannot approve a slot")
        self._actor(actor)
        if nonce is None and via in CARD_VIA:
            raise ApprovalError(f"a card nonce is required for {via} approvals")
        slot = self.get_slot(tenant, slot_id)
        try:
            self._authorize(tenant, actor, via)  # fail fast, before hashing large files; repeated under the lock
            if slot.missed:
                raise ApprovalError("cannot approve a missed slot; create a new slot")
            original_media, media = self._pinned(slot)
            fingerprint = self.content_hash(slot, media=media)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                # Decide on the clock at the atomic step: hashing a large file or waiting for the writer lock can
                # outlive a card, and the journal must show when the approval was actually given.
                now = at or (clock or (lambda: datetime.now(timezone.utc)))()
                if (self.get_slot(tenant, slot_id) != slot or self.media(slot) != original_media
                        or self.content_hash(slot, media=media) != fingerprint):
                    raise ApprovalError("slot changed during approval; review and approve again")
                self._authorize(tenant, actor, via)
                nonce = self._spend_nonce(tenant, slot, fingerprint, nonce, now)
                for asset in media:
                    self.db.execute("UPDATE asset SET data=? WHERE tenant_slug=? AND id=?",
                                    (asset.model_dump_json(), tenant, asset.id))
                self.db.execute("UPDATE slot SET approved_version=version,approved_hash=? WHERE tenant_slug=? AND id=?",
                                (fingerprint, tenant, slot_id))
                record = ApprovalRecord(id=new_id(), tenant_slug=tenant, slot_id=slot_id, slot_version=slot.version,
                                        content_hash=fingerprint, actor=actor, via=via, nonce=nonce, ts=now)
                self.db.execute("INSERT INTO approval VALUES(?,?,?,?,?,?,?,?,?)",
                                (record.id, tenant, slot_id, slot.version, fingerprint, actor, via, nonce, utc_text(now)))
                self._event(tenant, "slot_approved", slot_id=slot_id,
                            details={"actor": actor, "via": via, "version": slot.version, "hash": fingerprint})
        except ApprovalDenied as exc:
            # The failed attempt rolled back; the denial itself must stay visible.
            self.event(tenant, "approval_denied", slot_id=slot_id, details={"actor": actor, "via": via, "reason": str(exc)})
            raise
        return record

    def _spend_nonce(self, tenant: str, slot: Slot, fingerprint: str, nonce: str | None, now: datetime) -> str:
        if nonce is None:  # direct approval: mint and spend in one step so every live approval carries a nonce
            nonce = secrets.token_urlsafe(12)
            self.db.execute("""INSERT INTO approval_nonce(nonce,tenant_slug,slot_id,slot_version,content_hash,created_at,
                expires_at,consumed_at) VALUES(?,?,?,?,?,?,?,?)""",
                            (nonce, tenant, slot.id, slot.version, fingerprint, utc_text(now), utc_text(now), utc_text(now)))
            return nonce
        row = self.db.execute("SELECT * FROM approval_nonce WHERE tenant_slug=? AND nonce=?", (tenant, nonce)).fetchone()
        if row is None or row["slot_id"] != slot.id:
            raise ApprovalError("unknown approval nonce")
        if row["consumed_at"] is not None:
            raise ApprovalError("approval nonce was already used")
        if datetime.fromisoformat(row["expires_at"]) <= now:
            raise ApprovalError("approval nonce expired")
        if row["slot_version"] != slot.version or row["content_hash"] != fingerprint:
            raise ApprovalError("slot changed since the approval card was issued; request a new card")
        # The caller holds BEGIN IMMEDIATE, so no other writer can spend the nonce between the check and this update.
        self.db.execute("UPDATE approval_nonce SET consumed_at=? WHERE tenant_slug=? AND nonce=?", (utc_text(now), tenant, nonce))
        return nonce

    def approvals(self, tenant: str, slot_id: str) -> list[ApprovalRecord]:
        return [ApprovalRecord.model_validate(dict(r)) for r in self.db.execute(
            """SELECT id,tenant_slug,slot_id,slot_version,content_hash,actor,via,nonce,ts FROM approval
            WHERE tenant_slug=? AND slot_id=? ORDER BY ts,rowid""", (tenant, slot_id))]

    def event(self, tenant: str, event: str, *, slot_id: str | None, delivery_id: str | None = None,
              details: dict | None = None) -> None:
        with self.db:
            self._event(tenant, event, slot_id=slot_id, delivery_id=delivery_id, details=details)

    def log_postiz_draft_fence(self, tenant: str, slot_id: str, channel_id: str, reason: str) -> bool:
        with self.db:
            changed = self.db.execute("""UPDATE postiz_draft SET fence_deferred_logged=1
                WHERE tenant_slug=? AND slot_id=? AND channel_id=?
                  AND post_id IS NULL AND fence_deferred_logged=0""", (tenant, slot_id, channel_id)).rowcount
            if changed:
                self._event(tenant, "postiz_draft_fence_deferred", slot_id=slot_id,
                            details={"channel_id": channel_id, "reason": reason})
        return bool(changed)

    def _reset_postiz_mirror_backoff(self, tenant: str, slot_id: str) -> None:
        self.db.execute("""UPDATE postiz_mirror_work SET next_attempt_at=NULL,write_failures=0
            WHERE tenant_slug=? AND slot_id=?""", (tenant, slot_id))

    def miss(self, slot: Slot) -> bool:
        with self.db:
            changed = self.db.execute("""UPDATE slot SET missed=1 WHERE tenant_slug=? AND id=? AND version=? AND at=?
                AND NOT (missed OR cancelled)""", (slot.tenant_slug, slot.id, slot.version, utc_text(slot.at))).rowcount
            if changed:
                self._reset_postiz_mirror_backoff(slot.tenant_slug, slot.id)
                self._event(slot.tenant_slug, "slot_missed", slot_id=slot.id)
        return bool(changed)

    def beat_start(self, tenant: str, service: str, at: datetime) -> None:
        """A tick took the lock (migration 011). The row reads "running" until `beat_end` clears that."""
        with self.db:
            self.db.execute("""INSERT INTO service_beat(tenant_slug,service,started_at) VALUES(?,?,?)
                ON CONFLICT(tenant_slug,service) DO UPDATE SET started_at=excluded.started_at,
                finished_at=NULL,error=NULL""", (tenant, service, utc_text(at)))

    def beat_end(self, tenant: str, service: str, at: datetime, error: str | None = None) -> None:
        """The tick ended. `error` is an exception class name, not a message."""
        with self.db:
            self.db.execute("UPDATE service_beat SET finished_at=?,error=? WHERE tenant_slug=? AND service=?",
                            (utc_text(at), error, tenant, service))

    def consume_postiz_token(self, tenant: str, scope: str, limit: int, at: datetime) -> float:
        """Persistent per-org bucket, deliberately limited to one burst token."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM publisher_bucket WHERE scope=?", (scope,)).fetchone()
            elapsed = max(0, (at - datetime.fromisoformat(row["updated_at"])).total_seconds()) if row else 0
            tokens = min(1.0, row["tokens"] + elapsed * limit / 3600) if row else 1.0
            wait = (1 - tokens) * 3600 / limit if tokens < 1 - 1e-9 else 0
            self.db.execute("""INSERT INTO publisher_bucket VALUES(?,?,?,?) ON CONFLICT(scope)
                DO UPDATE SET tokens=excluded.tokens,updated_at=excluded.updated_at""",
                (scope, tenant, tokens if wait else 0, utc_text(at)))
        return wait

    def defer(self, delivery: Delivery, *, at: datetime, error: str) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.parts(delivery.tenant_slug, delivery.id):
                raise ValueError("cannot defer a delivery with public parts")
            changed = self.db.execute("""UPDATE delivery SET state='deferred',next_attempt_at=?,error=?
                WHERE tenant_slug=? AND id=? AND state='submitting'""",
                (utc_text(at), error, delivery.tenant_slug, delivery.id)).rowcount
            if not changed:
                raise ValueError("only a submitting delivery can be deferred")
            self._event(delivery.tenant_slug, "deferred", slot_id=delivery.slot_id, delivery_id=delivery.id,
                        details={"error": error, "next_attempt_at": utc_text(at)})
        delivery.state = State.DEFERRED
        delivery.next_attempt_at = at

    def postpone_postiz(self, tenant: str, scope: str, limit: int, at: datetime, retry_after: float) -> None:
        # Negative tokens represent a provider-imposed cooldown shared by all key aliases.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM publisher_bucket WHERE scope=?", (scope,)).fetchone()
            elapsed = max(0, (at - datetime.fromisoformat(row["updated_at"])).total_seconds()) if row else 0
            tokens = min(1.0, row["tokens"] + elapsed * limit / 3600) if row else 1.0
            tokens = min(tokens, 1 - retry_after * limit / 3600)
            self.db.execute("""INSERT INTO publisher_bucket VALUES(?,?,?,?) ON CONFLICT(scope)
                DO UPDATE SET tokens=excluded.tokens,updated_at=excluded.updated_at""",
                (scope, tenant, tokens, utc_text(at)))

    def retry_delivery(self, delivery: Delivery, *, at: datetime, keep_external_ids: bool = False) -> Delivery:
        # Only an explicit effect-free deferral is retryable. Keep the same unique fence.
        with self.db:
            changed = self.db.execute("""UPDATE delivery SET state='submitting',attempts=attempts+1,
                next_attempt_at=NULL,error=NULL,external_ids=CASE WHEN ? THEN external_ids ELSE '{}' END,created_at=?
                WHERE tenant_slug=? AND id=? AND state='deferred'
                AND next_attempt_at<=?""",
                (keep_external_ids, utc_text(at), delivery.tenant_slug, delivery.id, utc_text(at))).rowcount
            if not changed:
                raise ValueError("delivery is not due for retry")
            self._event(delivery.tenant_slug, "retry_submitting", slot_id=delivery.slot_id, delivery_id=delivery.id)
        return next(d for d in self.deliveries(delivery.tenant_slug, delivery.slot_id) if d.id == delivery.id)

    def cancel(self, tenant: str, slot_id: str, *, expected_version: int | None = None) -> None:
        """Cancel the slot. With `expected_version` only that version is cancelled: a decision taken on a card
        must not hit a newer version the approver has not seen."""
        self.get_slot(tenant, slot_id)
        with self.db:
            changed = self.db.execute(
                "UPDATE slot SET cancelled=1 WHERE tenant_slug=? AND id=? AND (? IS NULL OR version=?)",
                (tenant, slot_id, expected_version, expected_version)).rowcount
            if not changed:
                raise ApprovalError(f"slot is no longer at version {expected_version}; review the new version")
            self._reset_postiz_mirror_backoff(tenant, slot_id)
            self._event(tenant, "slot_cancelled", slot_id=slot_id)

    def revise(self, tenant: str, slot_id: str, *, caption: str | None, at: datetime,
               channel_content: dict[str, ChannelContent] | None = None) -> Slot:
        """Edit the slot: a new version, with the approval cleared and any open card stale.

        The delivery check and the version bump share one write transaction, and the bump names the version it
        read. A delivery cannot begin between them, and two revisions get two versions (a card issued for the
        older one stays invalid). `caption=None` keeps the caption as the transaction reads it, so a move does
        not overwrite a caption edited a moment earlier.

        `caption` is the shared text: a channel with its own text keeps it. `channel_content=None` keeps every
        channel's own content; a dict replaces all of it ({} returns every channel to the shared content)."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            slot = self.get_slot(tenant, slot_id)
            if slot.missed:
                raise ValueError("cannot revise a missed slot; create a new slot")
            if self.deliveries(tenant, slot_id):
                raise ValueError("cannot revise a slot after delivery started; create a new slot")
            candidate = Slot.model_validate({**slot.model_dump(), "caption": slot.caption if caption is None else caption,
                                            "at": at, "version": slot.version + 1,
                                            "approved_version": None, "approved_hash": None,
                                            **({} if channel_content is None else {"channel_content": channel_content})})
            # The legacy loader may not move the promised boundary slot, so the factory may not either.
            if (tenant == YOURHELP_TGCAMP[0] and utc_text(candidate.at) != utc_text(slot.at)
                    and not slot.cancelled and self.db.execute(
                        """SELECT 1 FROM publisher_handoff WHERE tenant_slug=? AND channel_id=? AND next_slot_id=?""",
                        (*YOURHELP_TGCAMP, slot_id)).fetchone()):
                raise ValueError("cannot move the selected handoff slot before the next publisher handoff")
            changed = self.db.execute("""UPDATE slot SET caption=?,at=?,version=version+1,approved_version=NULL,
                approved_hash=NULL WHERE tenant_slug=? AND id=? AND version=?""",
                (candidate.caption, utc_text(candidate.at), tenant, slot_id, slot.version)).rowcount
            if not changed:
                raise ValueError("slot changed during the revision; read it again")
            if channel_content is not None:
                if any(a.origin == AssetOrigin.HISTORY for a in self.media(candidate)):
                    raise ValueError("history assets record past posts and cannot be published")
                for table in ("slot_channel_asset", "slot_channel_content"):
                    self.db.execute(f"DELETE FROM {table} WHERE tenant_slug=? AND slot_id=?", (tenant, slot_id))
                self._insert_channel_content(candidate)
            self._reset_postiz_mirror_backoff(tenant, slot_id)
            self._event(tenant, "slot_revised", slot_id=slot_id)
        return candidate

    def deliveries(self, tenant: str, slot_id: str | None = None) -> list[Delivery]:
        query = "SELECT * FROM delivery WHERE tenant_slug=?"
        params = [tenant]
        if slot_id:
            query += " AND slot_id=?"
            params.append(slot_id)
        result = []
        for row in self.db.execute(query + " ORDER BY created_at,id", params):
            data = dict(row)
            data["external_ids"] = telegram_receipt_fields(json.loads(data["external_ids"]))
            result.append(Delivery.model_validate(data))
        return result

    def begin_delivery(self, slot: Slot, channel_id: str, *, at: datetime | None = None) -> Delivery:
        delivery = Delivery(tenant_slug=slot.tenant_slug, slot_id=slot.id, channel_id=channel_id,
                            delivery_key=f"{slot.tenant_slug}:{slot.id}:v{slot.version}:{channel_id}",
                            created_at=at or datetime.now(timezone.utc))
        with self.db:
            # The version check and the insert share one write transaction: `revise` cannot slip in between.
            self.db.execute("BEGIN IMMEDIATE")
            persisted = self.get_slot(slot.tenant_slug, slot.id)
            if persisted.version != slot.version or channel_id not in persisted.channel_ids:
                raise ValueError("stale slot or channel outside slot")
            if (slot.tenant_slug, channel_id) == YOURHELP_TGCAMP and (
                    self.active_publisher(slot.tenant_slug, channel_id) != ActivePublisher.FACTORY
                    or not self.slot_in_publisher_window(persisted, channel_id)):
                raise ValueError("publisher handoff no longer allows this delivery")
            self._insert_delivery(delivery)
            self._event(slot.tenant_slug, "submitting", slot_id=slot.id, delivery_id=delivery.id)
        return delivery

    def _insert_delivery(self, delivery: Delivery) -> None:
        self.db.execute("""INSERT INTO delivery(id,tenant_slug,slot_id,channel_id,state,attempts,external_ids,error,
            delivery_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (delivery.id, delivery.tenant_slug, delivery.slot_id, delivery.channel_id, delivery.state,
                         delivery.attempts, json.dumps(delivery.external_ids), delivery.error, delivery.delivery_key,
                         utc_text(delivery.created_at)))

    def _insert_parts(self, delivery: Delivery, parts: list[Part]) -> None:
        for part in parts:
            if (part.tenant_slug, part.delivery_id) != (delivery.tenant_slug, delivery.id):
                raise ValueError("part tenant/delivery mismatch")
            self.db.execute("""INSERT INTO part VALUES(?,?,?,?,?,?)
                ON CONFLICT(tenant_slug,delivery_id,kind,external_id) DO NOTHING""",
                            (part.id, part.tenant_slug, part.delivery_id, part.kind, part.external_id, part.url))

    def checkpoint(self, delivery: Delivery, result: Result) -> None:
        if result.state == State.DEFERRED:
            raise ValueError("use defer() to record the retry deadline")
        for part in result.parts:
            if part.tenant_slug != delivery.tenant_slug or part.delivery_id != delivery.id:
                raise ValueError("part tenant/delivery mismatch")
        row = self.db.execute("SELECT state,external_ids,error FROM delivery WHERE tenant_slug=? AND id=?",
                              (delivery.tenant_slug, delivery.id)).fetchone()
        if row is None:
            raise ValueError("delivery does not belong to tenant")
        if result.state == State.SUBMITTING and row["state"] != State.SUBMITTING:
            raise ValueError("an existing result cannot return to submitting")
        if row["state"] == State.PUBLISHED and result.state != State.PUBLISHED:
            raise ValueError("published is terminal")
        previous = json.loads(row["external_ids"])
        merged = previous | result.external_ids
        error = result.error
        if row["state"] == result.state == State.UNKNOWN and not error:
            error = row["error"]
        # A poll is not another delivery event. Parts are unique by kind and provider ID, not their local UUID.
        unchanged = (row["state"] == result.state and result.state in (State.ACCEPTED, State.UNKNOWN)
                     and previous == merged and row["error"] == error)
        if unchanged and result.parts:
            known = {(p.kind, p.external_id) for p in self.parts(delivery.tenant_slug, delivery.id)}
            unchanged = all((p.kind, p.external_id) in known for p in result.parts)
        if not unchanged:
            with self.db:
                self.db.execute("UPDATE delivery SET state=?,external_ids=?,error=? WHERE tenant_slug=? AND id=?",
                                (result.state, json.dumps(merged), error, delivery.tenant_slug, delivery.id))
                self._insert_parts(delivery, result.parts)
                self._event(delivery.tenant_slug, result.state, slot_id=delivery.slot_id,
                            delivery_id=delivery.id, details={"error": error, "external_ids": merged})
        delivery.external_ids = merged
        delivery.state = result.state
        delivery.error = error

    def resolve_unknown(self, tenant: str, slot_id: str, channel_id: str, *, published: bool,
                        message_ids: list[int], reason: str) -> State:
        """Record what a person saw in a Telegram channel after a lost answer. Sends nothing, retries nothing: the tick
        and the legacy engine both skip a slot whose delivery is `published` or `failed`."""
        if not reason.strip():
            raise ValueError("the reason must not be empty")
        ids = [str(i) for i in message_ids]
        if published != bool(ids) or len(set(ids)) != len(ids) or any(type(i) is not int or i <= 0 for i in message_ids):
            raise ValueError("give every message ID once, as a positive number, for `published` and none for `not-published`")
        with self.lock(), self.db:  # the tick reconciles `unknown` under the same lock and would overwrite the answer
            self.db.execute("BEGIN IMMEDIATE")
            config = self.channel_config(tenant, channel_id)
            if config.get("publisher") != "telegram":
                raise ValueError(f"channel {channel_id} publishes through {config.get('publisher')}, not telegram")
            delivery = next((d for d in self.deliveries(tenant, slot_id) if d.channel_id == channel_id), None)
            if delivery is None or delivery.state != State.UNKNOWN:
                raise ValueError(f"only an unknown delivery can be closed; slot {slot_id} in {channel_id} has "
                                 f"{delivery.state.value if delivery else 'no delivery'}")
            if is_imported_delivery_key(delivery.delivery_key):
                raise ValueError(f"the delivery of slot {slot_id} was imported from legacy: its outcome belongs to the "
                                 "legacy receipts, not to the factory")
            known = {str(i) for i in delivery.external_ids.get("message_ids", [])}
            known |= {part.external_id for part in self.parts(tenant, delivery.id)}
            if known - set(ids):
                raise ValueError(f"Telegram already returned message IDs {', '.join(sorted(known))}: "
                                 "close the delivery as published and list them too")
            state = State.PUBLISHED if published else State.FAILED
            external = delivery.external_ids | ({"chat_id": config["external_id"], "message_ids": ids} if ids else {})
            self.db.execute("UPDATE delivery SET state=?,external_ids=?,error=? WHERE tenant_slug=? AND id=?",
                            (state, json.dumps(external), None if published else "not published, checked by hand",
                             tenant, delivery.id))
            self._insert_parts(delivery, [Part(tenant_slug=tenant, delivery_id=delivery.id, kind="message", external_id=i)
                                          for i in ids if i not in known])
            self._event(tenant, "delivery_resolved", slot_id=slot_id, delivery_id=delivery.id,
                        details={"channel_id": channel_id, "from": State.UNKNOWN, "to": state, "reason": reason,
                                 "message_ids": ids, "previous_error": delivery.error})
        return state

    def parts(self, tenant: str, delivery_id: str) -> list[Part]:
        # Keep old raw rows for audit. Telegram's provisional ID 0 never identifies a public part.
        return [Part.model_validate(dict(r)) for r in self.db.execute(
            "SELECT * FROM part WHERE tenant_slug=? AND delivery_id=? ORDER BY rowid", (tenant, delivery_id))
                if r["kind"] != "message" or telegram_message_id(r["external_id"])]

    def channel_attempts(self, tenant: str) -> list[tuple[str, str, datetime]]:
        """(slot_id, channel_id, attempted_at) per delivery: a channel's day is its own attempt time, which
        history() hides by collapsing a slot's deliveries to the earliest one."""
        return [(r["slot_id"], r["channel_id"], datetime.fromisoformat(r["created_at"])) for r in self.db.execute(
            "SELECT slot_id,channel_id,created_at FROM delivery WHERE tenant_slug=?", (tenant,))]

    def history(self, tenant: str) -> list[Slot]:
        """One slot per attempted publication, at its real attempt time, including uncertain sends."""
        rows = self.db.execute("""SELECT slot_id,MIN(created_at) AS attempted_at FROM delivery
            WHERE tenant_slug=? GROUP BY slot_id""", (tenant,)).fetchall()
        return [self.get_slot(tenant, r["slot_id"]).model_copy(
            update={"at": datetime.fromisoformat(r["attempted_at"]), "cancelled": False}) for r in rows]
