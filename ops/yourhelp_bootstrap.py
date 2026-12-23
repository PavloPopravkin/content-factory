#!/usr/bin/env python3
r"""Prepare the working YourHelp SQLite once from a finished import, or check the prepared file.

    CF_DB=/secure/.../yourhelp.sqlite3 CF_TENANTS_ROOT=/secure/.../tenants PYTHONPATH=src \
        "$PROJECT_PYTHON" ops/yourhelp_bootstrap.py prepare /secure/.../import/yourhelp.sqlite3
    CF_DB=/secure/.../yourhelp.sqlite3 PYTHONPATH=src "$PROJECT_PYTHON" ops/yourhelp_bootstrap.py check

SOURCE is a fresh database written by `cf import yourhelp --media-root <legacy directory> --apply`. It lives in its own
0700 directory on the same LUKS volume as CF_DB. A writer may still hold it open: the online backup includes every
commit in its WAL.

The snapshot is checked in memory and written to an unnamed file (O_TMPFILE) next to CF_DB, so there is no staging
name to replace, to reopen or to clean up. Linking the checked descriptor publishes it and never replaces a name.
CF_DB.receipt.json appears last. Name CF_DB in the consumers' configuration only after `check` returns 0.
CF_DB.lock is the factory tick lock. It is held during `prepare` and stays in place.

Exit codes:
  0  prepared: the file, its directory entry and its receipt are confirmed
  1  refused: this run published nothing, and CF_DB does not exist
  3  unconfirmed: CF_DB exists and this run did not confirm it, whatever the reason. It is never deleted or replaced.
     Repeat `prepare` with the same source: it verifies the existing file and only adds the missing receipt,
     also when a planned slot has come due since the first run.
     After reason=OSError remount the volume before `check` or a repeat: until then reads may come from the page cache
  4  absent: `check` found no database
After any other exit (a signal, power loss) run `check`. It compares the exact bytes, so it applies before first use.
"""

import argparse
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys

SECURE = Path("/secure")
SYS_DEV_BLOCK = Path("/sys/dev/block")
TENANT = "yourhelp"
CHANNELS = {"yourhelp-fb": "fb_page", "yourhelp-ig": "ig", "yourhelp-tgcamp": "tg_channel"}
HANDOFF_MIGRATIONS = {18, 19, 20}
SIDECARS = ("-wal", "-shm", "-journal")
RECEIPT = ".receipt.json"
RECEIPT_VERSION = 1

# Each query must return no rows: the source holds one fresh import and nothing that a publisher did.
UNEXPECTED = {
    "unexpected_tenant": "SELECT 1 FROM tenant WHERE tenant_slug<>'yourhelp'",
    "shadow_import": "SELECT 1 FROM event_log WHERE event LIKE 'shadow_yourhelp_capture%'",
    "publisher_activity": """SELECT 1 FROM attempt UNION ALL SELECT 1 FROM guard_attempt
        UNION ALL SELECT 1 FROM publisher_handoff UNION ALL SELECT 1 FROM publisher_handoff_excluded""",
    "slot_changed_after_import": """SELECT 1 FROM slot
        WHERE cancelled OR missed OR version<>1 OR approved_version IS NOT NULL""",
    "slot_without_import_record": """SELECT 1 FROM slot s WHERE 1<>(SELECT count(*) FROM event_log e
        WHERE e.tenant_slug=s.tenant_slug AND e.slot_id=s.id AND e.event='legacy_slot_imported')""",
    "unexpected_delivery_state": "SELECT 1 FROM delivery WHERE state NOT IN ('published','unknown')",
    # A sparse history slot keeps only the channels that have a receipt, so nothing in it can be sent again.
    "history_has_pending_channel": """SELECT 1 FROM slot_channel sc
        WHERE EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=sc.tenant_slug AND d.slot_id=sc.slot_id)
          AND NOT EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=sc.tenant_slug AND d.slot_id=sc.slot_id
                          AND d.channel_id=sc.channel_id)""",
}


class Refused(Exception):
    """This run published nothing. The message is a fixed code, safe to show to the operator."""
    state, code = "refused", 1


class Unconfirmed(Refused):
    """The database name exists, but its completion is not confirmed."""
    state, code = "unconfirmed", 3


class Absent(Refused):
    state, code = "absent", 4


@contextmanager
def unconfirmed():
    """The database name exists from here on, so no failure may be reported as a clean refusal."""
    try:
        yield
    except Refused as exc:
        raise Unconfirmed(str(exc)) from None
    except BaseException as exc:
        raise Unconfirmed(type(exc).__name__) from None


@contextmanager
def existing_is_unconfirmed(db: Path):
    """No refusal is clean while the database name exists, even when it comes before the first look at the file."""
    existed = os.path.lexists(db)
    try:
        yield
    except Unconfirmed:
        raise
    except Exception as exc:
        if existed or os.path.lexists(db):
            raise Unconfirmed(str(exc) if isinstance(exc, Refused) else type(exc).__name__) from None
        raise


# --- the private volume ---------------------------------------------------------------------------------------


def canonical(value: str) -> Path:
    path = Path(value)
    if (not path.is_absolute() or any(ord(char) < 32 for char in value) or str(path.resolve()) != value
            or SECURE not in path.parent.parents or path.name.endswith((*SIDECARS, ".lock", RECEIPT))):
        raise Refused("invalid_path")
    return path


def working_path() -> Path:
    db = canonical(os.environ.get("CF_DB", ""))
    if any(word in str(db).casefold() for word in ("shadow", "backup", "legacy", "yourhelp-autopost")):
        raise Refused("invalid_working_path")
    return db


def metadata(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def require_luks(directory: int) -> None:
    """The descriptor itself must be on the LUKS device mounted at SECURE."""
    mount = metadata("findmnt", "-rn", "-o", "MAJ:MIN,FSTYPE,FSROOT,TARGET", "--mountpoint", str(SECURE)).split()
    if (len(mount) != 4 or not re.fullmatch(r"[0-9]+:[0-9]+", mount[0]) or mount[1] not in {"ext4", "xfs"}
            or mount[2:] != ["/", str(SECURE)]
            or metadata("lsblk", "-dnro", "TYPE", "--", f"/dev/block/{mount[0]}") != "crypt"):
        raise Refused("secure_mount_mismatch")
    try:
        luks = (SYS_DEV_BLOCK / mount[0] / "dm" / "uuid").read_bytes()
    except OSError:
        raise Refused("secure_mount_mismatch") from None
    device = os.fstat(directory).st_dev
    if (not luks.startswith((b"CRYPT-LUKS1-", b"CRYPT-LUKS2-"))
            or f"{os.major(device)}:{os.minor(device)}" != mount[0]):
        raise Refused("secure_mount_mismatch")


def check_window(tenants: str) -> None:
    from postiz_backup_checks import guard

    now = int(datetime.now(timezone.utc).timestamp())
    try:
        verdict = guard(tenants, now, now)
    except Exception:
        verdict = 1
    if verdict != 0:
        raise Refused("shabbat_closed" if verdict == 10 else "shabbat_unknown")


# --- files, always through a held directory descriptor --------------------------------------------------------


def named(directory: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def require_name(directory: int, name: str, fd: int, reason: str) -> None:
    current = named(directory, name)
    if current is None or not os.path.samestat(current, os.fstat(fd)):
        raise Refused(reason)


def require_directory(path: Path, fd: int) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        current = None
    if current is None or not os.path.samestat(current, os.fstat(fd)):
        raise Refused("directory_changed")


def require_no_sidecars(directory: int, name: str) -> None:
    if any(named(directory, name + suffix) for suffix in SIDECARS):
        raise Refused("database_sidecars_exist")


def private_directory(stack: ExitStack, path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("nonprivate_directory")
    require_directory(path, fd)
    return fd


def open_file(stack: ExitStack, directory: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise Refused("unsafe_file")
    require_name(directory, name, fd, "file_changed")
    return fd


def open_private(stack: ExitStack, directory: int, name: str) -> int:
    fd = open_file(stack, directory, name)
    if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
        raise Refused("nonprivate_file")
    return fd


def read_all(fd: int) -> bytes:
    with open(fd, "rb", closefd=False) as file:
        file.seek(0)
        return file.read()


def open_descriptors(inode: tuple[int, int]) -> set[str]:
    """This process's descriptors of one (st_dev, st_ino). SQLite opens paths, so this shows what it reached."""
    found = set()
    for entry in os.listdir("/proc/self/fd"):
        try:
            info = os.stat(f"/proc/self/fd/{entry}")
        except FileNotFoundError:  # the descriptor of this listing
            continue
        if (info.st_dev, info.st_ino) == inode:
            found.add(entry)
    return found


def hold_lock(stack: ExitStack, directory: int, name: str) -> int:
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise Refused("unsafe_lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("lock_busy") from None
    require_name(directory, name, fd, "lock_changed")
    return fd


def staged(stack: ExitStack, directory: int, data: bytes) -> int:
    """A durable private file on the target volume that has no name yet."""
    fd = os.open(".", os.O_RDWR | os.O_TMPFILE, 0o600, dir_fd=directory)
    stack.callback(os.close, fd)
    os.fchmod(fd, 0o600)
    with open(fd, "wb", closefd=False) as file:
        file.write(data)
    os.fsync(fd)
    if read_all(fd) != data:
        raise Refused("staged_file_differs")
    return fd


def link_new(directory: int, fd: int, name: str) -> None:
    """Give the held inode its name. linkat fails if the name exists and cannot pick up another inode."""
    try:
        os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory, follow_symlinks=True)
    except FileExistsError:
        raise Refused("name_already_exists") from None
    except BaseException as exc:
        # The link count belongs to our inode, so another process cannot confuse the answer.
        if os.fstat(fd).st_nlink:
            raise Unconfirmed("link_result_unclear") from None
        raise Refused(f"link_failed_{type(exc).__name__}") from None


# --- the SQLite content ---------------------------------------------------------------------------------------


def content_digest(db: sqlite3.Connection) -> str:
    digest = sha256()
    for line in db.iterdump():
        digest.update(line.encode() + b"\n")
    return digest.hexdigest()


def snapshot(source: Path, directory: int, fd: int) -> tuple[bytes, str]:
    """One committed state of the source, taken by the online backup API, and the digest of its rows."""
    def sidecars():
        found = {suffix: named(directory, source.name + suffix) for suffix in SIDECARS}
        return {suffix: (info.st_dev, info.st_ino) for suffix, info in found.items() if info}

    def identity():
        info = os.fstat(fd)
        return info.st_size, info.st_mtime_ns, info.st_ctime_ns

    before, main = sidecars(), identity()
    if before and before.keys() != {"-wal", "-shm"}:
        raise Refused("source_sidecars_incomplete")
    # Without a WAL there is no writer. Immutable mode then keeps SQLite from creating sidecars next to the source.
    uri = source.as_uri() + ("?mode=ro" if before else "?mode=ro&immutable=1")
    info = os.fstat(fd)
    inode = info.st_dev, info.st_ino
    known = {item: open_descriptors(item) for item in (inode, *before.values())}
    with (closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as reader,
          closing(sqlite3.connect(":memory:")) as copy):
        # SQLite opens a path. Prove that it reached the inode checked above.
        if not open_descriptors(inode) - known[inode]:
            raise Refused("source_changed")
        reader.execute("PRAGMA temp_store=MEMORY")
        reader.execute("BEGIN")
        digest = content_digest(reader)
        reader.backup(copy)
        image = copy.serialize()
        # The same proof for the WAL and SHM, which SQLite opens by name at the first read.
        if (sidecars() != before or (not before and identity() != main)
                or not all(open_descriptors(item) - known[item] for item in before.values())):
            raise Refused("source_changed")
    require_name(directory, source.name, fd, "source_changed")
    if os.fstat(fd).st_nlink != 1:
        raise Refused("source_changed")
    if image[:16] != b"SQLite format 3\0" or image[18:20] not in (b"\1\1", b"\2\2"):
        raise Refused("invalid_sqlite_header")
    # The copied header still asks for the source's WAL mode. sqlite3_deserialize documents this reset.
    return image[:18] + b"\1\1" + image[20:], digest


def check_schema(db: sqlite3.Connection) -> int:
    from content_factory.storage import migration_files

    migrations = migration_files()
    ledger = set(db.execute("SELECT version, tenant_slug, name, checksum FROM schema_migrations"))
    if (ledger != {(version, "__schema__", name, checksum) for version, name, checksum, _ in migrations}
            or not HANDOFF_MIGRATIONS <= {row[0] for row in ledger}):
        raise Refused("migrations_differ")
    query = "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.execute("PRAGMA foreign_keys=ON")
        for *_, sql in migrations:
            reference.executescript("BEGIN IMMEDIATE;\n" + sql)
            reference.commit()
        if {row for row in db.execute(query) if row[1] != "schema_migrations"} != set(reference.execute(query)):
            raise Refused("schema_differs")
    return max(row[0] for row in ledger)


def inspect(image: bytes, *, fresh: bool = True) -> dict:
    """Check the exact bytes to publish and return counters without any post content.

    `fresh=False` is for a repeat: the file was published while its import was fresh, and time went on since."""
    from content_factory.importers.common import IMPORT_RUN_EVENT, has_public_receipt
    from content_factory.models import imported_delivery_key
    from content_factory.shadow_evidence import LEGACY_DIRECTORY
    from content_factory.storage import utc_text

    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(image)
        db.execute("PRAGMA temp_store=MEMORY")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise Refused("integrity_check_failed")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise Refused("foreign_key_check_failed")
        migration = check_schema(db)

        channels = {row[0]: row[1:] for row in db.execute("""SELECT id, json_extract(config,'$.type'),
            json_extract(config,'$.publisher'), active_publisher FROM channel""")}
        if channels != {name: (kind, "dry", "legacy_yourhelp") for name, kind in CHANNELS.items()}:
            raise Refused("unexpected_channels")
        for reason, query in UNEXPECTED.items():
            if db.execute(query).fetchone():
                raise Refused(reason)

        states = {"published": 0, "unknown": 0}
        public = 0
        for slot, channel, key, state, fields in db.execute(
                "SELECT slot_id, channel_id, delivery_key, state, external_ids FROM delivery"):
            if key != imported_delivery_key(TENANT, slot, channel):
                raise Refused("delivery_outside_import")
            states[state] += 1
            public += state == "published" and has_public_receipt(json.loads(fields), CHANNELS[channel])
        slots, = db.execute("SELECT count(*) FROM slot").fetchone()
        history, = db.execute("SELECT count(DISTINCT slot_id) FROM delivery").fetchone()

        runs = db.execute("SELECT at, details FROM event_log WHERE event=?", (IMPORT_RUN_EVENT,)).fetchall()
        run = json.loads(runs[0][1]) if len(runs) == 1 else {}
        expected = {"importer": TENANT, "added": slots, "existing": 0, "published": history, "planned": slots - history}
        if {key: run.get(key) for key in expected} != expected:
            raise Refused("not_one_fresh_import")
        if not 0 < history < slots:
            raise Refused("no_plan_or_no_history")

        # The importer skips overdue slots. One that came due since its first event may already be sent by legacy.
        if fresh and db.execute("""SELECT 1 FROM slot s WHERE s.at > (SELECT min(at) FROM event_log) AND s.at <= ?
                AND NOT EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=s.tenant_slug AND d.slot_id=s.id)""",
                      (utc_text(datetime.now(timezone.utc)),)).fetchone():
            raise Refused("planned_slot_due_since_import")

        # Without --media-root an import from a copied plan resolves relative files against that copy.
        media = db.execute("""SELECT json_extract(a.data,'$.source') FROM
                (SELECT tenant_slug, slot_id, asset_id FROM slot_asset
                 UNION SELECT tenant_slug, slot_id, asset_id FROM slot_channel_asset) sa
            JOIN asset a ON a.tenant_slug=sa.tenant_slug AND a.id=sa.asset_id
            WHERE NOT EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=sa.tenant_slug AND d.slot_id=sa.slot_id)""")
        if not all(source.startswith(("http://", "https://", f"{LEGACY_DIRECTORY}/")) for source, in media):
            raise Refused("planned_media_outside_legacy")
        return {"imported_at": runs[0][0], "migration": migration, "slots": slots, "planned": slots - history,
                "history": history, "skipped": run["skipped"], "receipts_public": public,
                "receipts_sparse": states["published"] - public, "receipts_unknown": states["unknown"],
                "content_sha256": content_digest(db)}


# --- commands -------------------------------------------------------------------------------------------------


def confirm_receipt(stack: ExitStack, home: int, name: str, fd: int) -> dict:
    """The receipt names this inode and these bytes, and the directory that holds both is durable."""
    receipt = json.loads(read_all(open_private(stack, home, name + RECEIPT)))
    if receipt["version"] != RECEIPT_VERSION or receipt["inode"] != os.fstat(fd).st_ino:
        raise Refused("receipt_for_another_database")
    require_no_sidecars(home, name)
    if receipt["sha256"] != sha256(read_all(fd)).hexdigest():
        raise Refused("database_changed_since_receipt")
    with unconfirmed():
        os.fsync(home)
    require_name(home, name, fd, "file_changed")
    return receipt


def load_source(stack: ExitStack, home: int, source: Path, *, fresh: bool) -> tuple[bytes, dict]:
    directory = private_directory(stack, source.parent)
    place, target = os.fstat(directory), os.fstat(home)
    if place.st_dev != target.st_dev or place.st_ino == target.st_ino:
        raise Refused("source_needs_its_own_directory_on_the_volume")
    image, digest = snapshot(source, directory, open_file(stack, directory, source.name))
    facts = inspect(image, fresh=fresh)
    if facts["content_sha256"] != digest:
        raise Refused("snapshot_differs_from_source")
    return image, facts


def prepare(db: Path, source: Path) -> dict:
    from content_factory.storage import lock_file

    lock_name = lock_file(db).name
    with ExitStack() as stack:
        home = private_directory(stack, db.parent)
        require_luks(home)
        lock = hold_lock(stack, home, lock_name)

        def require_place() -> None:
            require_directory(db.parent, home)
            require_name(home, lock_name, lock, "lock_changed")

        repeated = named(home, db.name) is not None
        if named(home, db.name + RECEIPT):
            if not repeated:
                raise Refused("receipt_without_database")
            return confirm_receipt(stack, home, db.name, open_private(stack, home, db.name))

        if repeated:
            # An earlier run stopped after publication, or the file is someone else's. Only read and sync it.
            with unconfirmed():
                _, facts = load_source(stack, home, source, fresh=False)
                fd = open_private(stack, home, db.name)
                require_no_sidecars(home, db.name)
                image = read_all(fd)
                if inspect(image, fresh=False) != facts:
                    raise Refused("existing_database_differs")
                os.fsync(fd)
        else:
            image, facts = load_source(stack, home, source, fresh=True)
            fd = staged(stack, home, image)
            os.fsync(home)
            require_luks(home)
            require_place()
            require_no_sidecars(home, db.name)
            link_new(home, fd, db.name)

        with unconfirmed():
            os.fsync(home)
            require_place()
            require_name(home, db.name, fd, "published_name_changed")
            require_no_sidecars(home, db.name)
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or read_all(fd) != image:
                raise Refused("published_file_changed")
            receipt = {"version": RECEIPT_VERSION, "database": str(db), "inode": info.st_ino, "size": info.st_size,
                       "sha256": sha256(image).hexdigest(), "prepared_at": datetime.now(timezone.utc).isoformat(),
                       "completed_on_repeat": repeated, "publisher": "dry", "owner": "legacy_yourhelp", **facts}
            link_new(home, staged(stack, home, json.dumps(receipt, indent=2).encode() + b"\n"), db.name + RECEIPT)
            return confirm_receipt(stack, home, db.name, fd)


def check(db: Path) -> dict:
    """Confirm the receipt first, then read the database through Store as the factory does."""
    from content_factory.storage import Store

    with ExitStack() as stack:
        home = private_directory(stack, db.parent)
        require_luks(home)
        receipt_exists = named(home, db.name + RECEIPT) is not None
        if named(home, db.name) is None:
            raise Refused("receipt_without_database") if receipt_exists else Absent("no_database")
        if not receipt_exists:
            raise Unconfirmed("no_receipt")
        fd = open_private(stack, home, db.name)
        receipt = confirm_receipt(stack, home, db.name, fd)
        info = os.fstat(fd)
        inode = info.st_dev, info.st_ino
        known = open_descriptors(inode)
        with Store(db, read_only=True) as store:
            if not open_descriptors(inode) - known:
                raise Refused("file_changed")
            owners = {store.active_publisher(TENANT, channel).value for channel in CHANNELS}
            slots = store.slots(TENANT)
            history = {delivery.slot_id for delivery in store.deliveries(TENANT)}
        if owners != {"legacy_yourhelp"} or (len(slots), len(history)) != (receipt["slots"], receipt["history"]):
            raise Refused("consumer_reads_another_state")
        require_directory(db.parent, home)
        require_name(home, db.name, fd, "file_changed")
        require_no_sidecars(home, db.name)
        return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("source")
    commands.add_parser("check")
    args = parser.parse_args(argv)
    sys.dont_write_bytecode = True
    try:
        db = working_path()
        with existing_is_unconfirmed(db):
            if args.command == "prepare":
                check_window(os.environ.get("CF_TENANTS_ROOT", ""))
                receipt = prepare(db, canonical(args.source))
            else:
                receipt = check(db)
    except Refused as exc:
        print(f"state={exc.state} reason={exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:
        # Everything after publication raises Unconfirmed. Exception texts can contain imported content.
        print(f"state=refused reason={type(exc).__name__}", file=sys.stderr)
        return Refused.code
    print("state=prepared", *(f"{key}={receipt[key]}" for key in (
        "slots", "planned", "history", "receipts_public", "receipts_sparse", "receipts_unknown", "skipped",
        "migration", "imported_at", "sha256")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
