#!/usr/bin/env python3
r"""Seed the working YourHelp SQLite once, or read its plan and receipts.

Run with the project's Python and PYTHONPATH pointing to the worktree's src.
Both commands require CF_DB and CF_TENANTS_ROOT. The production operator runs
seed with both existing locks from LEGACY_DIRECTORY held for the whole command:
    flock --shared --nonblock "$LEGACY_DIRECTORY/.slots.lock" \
        flock --shared --nonblock "$LEGACY_DIRECTORY/.queue.lock" \
        "$PROJECT_PYTHON" ops/yourhelp_bootstrap.py seed
Set LEGACY_DIRECTORY to the canonical capture directory and PROJECT_PYTHON to
the project's interpreter. If either lock is busy, retry in another allowed
window. The standard capture reads the editor files twice to detect changes.
The locks and double-read do not turn the capture into a transaction.

Run status on a prepared, quiescent checkpoint without SQLite sidecars.
"""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from tempfile import mkdtemp, TemporaryDirectory

SECURE = Path("/secure")
TMPFS = Path("/dev/shm")
TENANT = "yourhelp"
CHANNELS = {"yourhelp-fb": "fb_page", "yourhelp-ig": "ig", "yourhelp-tgcamp": "tg_channel"}
SIDECARS = ("-wal", "-shm", "-journal")
SYS_DEV_BLOCK = Path("/sys/dev/block")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Refused(Exception):
    """Fixed diagnostic safe to show to the operator."""


def canonical_env(name: str, *, exists: bool) -> Path:
    value = os.environ.get(name, "")
    path = Path(value)
    if (not path.is_absolute() or any(ord(char) < 32 for char in value)
            or str(path.resolve(strict=exists)) != value):
        raise Refused(f"invalid_{name.lower()}")
    return path


def metadata(*command: str) -> str:
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=5)
    return result.stdout.strip()


def secure_mount(path: Path) -> str:
    mount = metadata("findmnt", "-rn", "-o", "ID,MAJ:MIN,FSTYPE,FSROOT,TARGET",
                     "--mountpoint", str(SECURE))
    fields = mount.split()
    if len(fields) != 5 or "\n" in mount:
        raise Refused("secure_mount_unavailable")
    mount_id, device, filesystem, root, target = fields
    if (not mount_id.isdecimal() or not re.fullmatch(r"[0-9]+:[0-9]+", device)
            or filesystem not in {"ext4", "xfs"} or root != "/" or target != str(SECURE)
            or metadata("lsblk", "-dnro", "TYPE", "--", f"/dev/block/{device}") != "crypt"):
        raise Refused("secure_mount_mismatch")
    try:
        luks = (SYS_DEV_BLOCK / device / "dm" / "uuid").read_bytes()
    except OSError:
        raise Refused("secure_mount_mismatch") from None
    if (not luks.startswith((b"CRYPT-LUKS1-", b"CRYPT-LUKS2-"))
            or metadata("findmnt", "-rn", "-o", "ID", "--target", str(path)) != mount_id):
        raise Refused("secure_mount_mismatch")
    return mount_id


def operator_paths(*, existing: bool) -> tuple[Path, Path, str]:
    db = canonical_env("CF_DB", exists=existing)
    tenants = canonical_env("CF_TENANTS_ROOT", exists=True)
    if (SECURE not in db.parent.parents or db.name.endswith((*SIDECARS, ".lock"))
            or any(word in str(db).casefold() for word in ("shadow", "backup", "legacy", "yourhelp-autopost"))):
        raise Refused("invalid_working_path")
    if not tenants.is_dir():
        raise Refused("invalid_cf_tenants_root")
    parent = db.parent.stat()
    if (not stat.S_ISDIR(parent.st_mode) or stat.S_IMODE(parent.st_mode) != 0o700
            or parent.st_uid != os.geteuid()):
        raise Refused("nonprivate_database_directory")
    return db, tenants, secure_mount(db.parent)


def file_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def require_fresh(db: Path) -> None:
    if any(file_exists(db.with_name(db.name + suffix)) for suffix in ("", *SIDECARS, ".lock")):
        raise Refused("database_or_sidecar_exists")


def fd_path(fd: int) -> Path:
    return Path("/proc/self/fd") / str(fd)


def require_directory(path: Path, fd: int, reason: str) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise Refused(reason) from None
    if not os.path.samestat(current, os.fstat(fd)):
        raise Refused(reason)


def clean_stage(stage: Path, stage_fd: int, parent_fd: int) -> None:
    try:
        require_directory(fd_path(parent_fd) / stage.name, stage_fd, "stage_directory_changed")
    except Refused:
        return
    shutil.rmtree(stage.name, dir_fd=parent_fd)


def publish(staged_fd: int, db: Path, parent_fd: int, stage: Path, stage_fd: int,
            mount_id: str) -> None:
    os.fsync(staged_fd)
    if secure_mount(stage) != mount_id:
        raise Refused("secure_mount_changed")
    require_directory(db.parent, parent_fd, "database_directory_changed")
    require_directory(stage, stage_fd, "stage_directory_changed")
    require_fresh(fd_path(parent_fd) / db.name)
    # linkat follows the proc fd link and fails atomically if another seed won.
    try:
        os.link(fd_path(staged_fd), db.name, dst_dir_fd=parent_fd, follow_symlinks=True)
    except FileExistsError:
        raise Refused("database_or_sidecar_exists") from None
    try:
        clean_stage(stage, stage_fd, parent_fd)
        os.fsync(parent_fd)
    except OSError:
        try:
            current = os.stat(db.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None and os.path.samestat(current, os.fstat(staged_fd)):
            try:
                os.unlink(db.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except OSError:
                raise Refused("publication_rollback_unconfirmed") from None
        raise Refused("publication_sync_failed") from None


def check_window(tenants: Path, *, lead_seconds: int = 0) -> None:
    from postiz_backup_checks import guard

    start = int(datetime.now(timezone.utc).timestamp())
    try:
        verdict = guard(tenants, start, start + lead_seconds)
    except Exception:
        raise Refused("shabbat_unknown") from None
    if verdict != 0:
        raise Refused("shabbat_closed" if verdict == 10 else "shabbat_unknown")


def plan_and_deliveries(store):
    for slot in store.slots(TENANT):
        yield slot, store.deliveries(TENANT, slot.id)


def verify_import(store, report):
    from content_factory.importers.common import IMPORT_RUN_EVENT, has_public_receipt
    from content_factory.models import State

    owners = dict(store.db.execute(
        "SELECT id, active_publisher FROM channel WHERE tenant_slug=?", (TENANT,)).fetchall())
    if owners != dict.fromkeys(CHANNELS, "legacy_yourhelp"):
        raise Refused("unexpected_imported_owners")
    publishers = dict(store.db.execute(
        "SELECT id, json_extract(config, '$.publisher') FROM channel WHERE tenant_slug=?", (TENANT,)).fetchall())
    if publishers != dict.fromkeys(CHANNELS, "dry"):
        raise Refused("unexpected_imported_publishers")

    plan = history = slots = 0
    for _, deliveries in plan_and_deliveries(store):
        slots += 1
        plan += not deliveries
        history += sum(delivery.state == State.PUBLISHED
                       and has_public_receipt(delivery.external_ids, CHANNELS[delivery.channel_id])
                       for delivery in deliveries)
    runs = store.db.execute("SELECT details FROM event_log WHERE tenant_slug=? AND event=?",
                            (TENANT, IMPORT_RUN_EVENT)).fetchall()
    if len(runs) != 1 or json.loads(runs[0][0]) != {
            "importer": TENANT, "total": report.total, "published": report.published,
            "planned": report.planned, "skipped": sum(report.skipped.values()),
            "added": report.added, "existing": 0}:
        raise Refused("invalid_import_journal")
    if not plan or not history or plan != report.planned or slots != report.added or report.existing:
        raise Refused("incomplete_import")
    if ([row[0] for row in store.db.execute("PRAGMA integrity_check")] != ["ok"]
            or store.db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise Refused("sqlite_integrity_failed")
    return plan, history


def seed(db: Path, tenants: Path, mount_id: str) -> tuple[int, int, int]:
    from content_factory.config import load_tenant
    from content_factory.importers.common import process_report
    from content_factory.importers.yourhelp import read_yourhelp
    from content_factory.shadow_evidence import (CAPTURE_SECONDS, EXPECTED_SKIPS, LEGACY_DIRECTORY,
                                                 SNAPSHOT_NAMES, capture_yourhelp)
    from content_factory.storage import Store

    require_fresh(db)
    tenant = load_tenant(tenants / TENANT / "tenant.yaml")
    if (tenant.slug != TENANT or len(tenant.channels) != len(CHANNELS)
            or {ch.id: ch.type for ch in tenant.channels} != CHANNELS
            or any(ch.publisher != "dry" or ch.active_publisher != "legacy_yourhelp" for ch in tenant.channels)):
        raise Refused("unexpected_tenant_channels")
    if metadata("stat", "-f", "-c", "%T", "--", str(TMPFS)) != "tmpfs":
        raise Refused("capture_tmpfs_unavailable")
    check_window(tenants, lead_seconds=CAPTURE_SECONDS)

    with ExitStack() as stack:
        parent_fd = os.open(db.parent, DIR_FLAGS)
        stack.callback(os.close, parent_fd)
        if secure_mount(db.parent) != mount_id:
            raise Refused("secure_mount_changed")
        require_directory(db.parent, parent_fd, "database_directory_changed")
        staged_dir = mkdtemp(prefix=".yourhelp-seed-", dir=fd_path(parent_fd))
        stage = db.parent / Path(staged_dir).name
        stage_fd = os.open(stage.name, DIR_FLAGS, dir_fd=parent_fd)
        stack.callback(os.close, stage_fd)
        stack.callback(clean_stage, stage, stage_fd, parent_fd)
        if secure_mount(stage) != mount_id:
            raise Refused("secure_mount_changed")
        require_directory(stage, stage_fd, "stage_directory_changed")
        staged = fd_path(stage_fd) / "working.sqlite3"

        with TemporaryDirectory(prefix="yourhelp-capture-", dir=TMPFS) as scratch:
            directory = Path(scratch)
            capture = capture_yourhelp(directory)
            require_directory(stage, stage_fd, "stage_directory_changed")
            source = directory / SNAPSHOT_NAMES[0]
            if Path(capture.media_root) != directory:
                raise Refused("unexpected_capture_source")
            capture.verify(source)
            report = read_yourhelp(source, media_root=LEGACY_DIRECTORY)
            check_window(tenants)
            require_directory(db.parent, parent_fd, "database_directory_changed")
            require_directory(stage, stage_fd, "stage_directory_changed")
            staged_fd = os.open(staged.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                0o600, dir_fd=stage_fd)
            stack.callback(os.close, staged_fd)
            os.fchmod(staged_fd, 0o600)
            with Store(fd_path(staged_fd)) as store:
                store.migrate()
                store.register(tenant)
                process_report(tenant, TENANT, report, store=store)
                if report.warnings or report.skipped.keys() - EXPECTED_SKIPS:
                    raise Refused("unsupported_capture_records")
                capture.verify(source)
                plan, history = verify_import(store, report)
                if store.db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise Refused("sqlite_finalize_failed")

        check_window(tenants)
        require_directory(db.parent, parent_fd, "database_directory_changed")
        require_directory(stage, stage_fd, "stage_directory_changed")
        if not os.path.samestat(staged.lstat(), os.fstat(staged_fd)):
            raise Refused("staged_database_changed")
        if any(file_exists(staged.with_name(staged.name + suffix)) for suffix in SIDECARS):
            raise Refused("staged_sidecars_exist")
        publish(staged_fd, db, parent_fd, stage, stage_fd, mount_id)
    return plan, history, report.added


def status(db: Path, tenants: Path, mount_id: str) -> None:
    from content_factory.config import load_tenant
    from content_factory.importers.common import has_public_receipt
    from content_factory.models import Kind, State

    if load_tenant(tenants / TENANT / "tenant.yaml").slug != TENANT:
        raise Refused("unexpected_tenant_slug")
    sidecars = [db.with_name(db.name + suffix) for suffix in SIDECARS]
    info = db.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise Refused("invalid_database")
    if secure_mount(db) != mount_id:
        raise Refused("secure_mount_changed")
    if any(map(file_exists, sidecars)):
        raise Refused("database_sidecars_exist")

    lines = []
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        reader.execute("PRAGMA temp_store=MEMORY")
        slots = reader.execute(
            "SELECT id, at, kind, cancelled, missed FROM slot WHERE tenant_slug=? ORDER BY at,id", (TENANT,))
        for slot_id, at, kind, cancelled, missed in slots:
            slot_state = "cancelled" if cancelled else "missed" if missed else "active"
            lines.append(f"{slot_id} {datetime.fromisoformat(at).isoformat()} {Kind(kind)} {slot_state}")
            channels = reader.execute(
                """SELECT sc.channel_id, d.state, d.external_ids FROM slot_channel AS sc
                   LEFT JOIN delivery AS d USING (tenant_slug, slot_id, channel_id)
                   WHERE sc.tenant_slug=? AND sc.slot_id=? ORDER BY sc.channel_id""", (TENANT, slot_id))
            for channel, state, fields in channels:
                provider = CHANNELS[channel]
                state = State(state) if state is not None else "pending"
                confirmed = state == State.PUBLISHED and has_public_receipt(json.loads(fields), provider)
                lines.append(f"  {channel} {state} public_receipt={int(confirmed)}")
    if any(map(file_exists, sidecars)):
        raise Refused("database_sidecars_exist")
    if not os.path.samestat(info, db.lstat()):
        raise Refused("database_changed")
    for line in lines:
        print(line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("seed", "status"))
    command = parser.parse_args(argv).command
    # Python imports must not create bytecode before the seed's guards run.
    sys.dont_write_bytecode = True
    try:
        db, tenants, mount_id = operator_paths(existing=command == "status")
        if command == "seed":
            plan, history, imported = seed(db, tenants, mount_id)
            print(f"channels={len(CHANNELS)} plan={plan} history={history} imported={imported}")
        else:
            status(db, tenants, mount_id)
    except Refused as exc:
        print(f"{exc}=1", file=sys.stderr)
        return 1
    except Exception:
        # Exceptions from parsers, import and SQLite can include legacy content.
        print(f"{command}_failed=1", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
