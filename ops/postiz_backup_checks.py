"""Offline and local checks for postiz_prod_backup.sh. Run through its deadline wrapper."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time


COMPONENTS = {
    "postiz_sql": (
        "Postiz PostgreSQL application database",
        "postiz.dump",
        "pg_restore_nonempty_schema_and_post_count",
    ),
    "temporal_history": (
        "Temporal History PostgreSQL database",
        "temporal-temporal.dump",
        "pg_restore_nonempty_schema",
    ),
    "postiz_uploads": (
        "Postiz /uploads live filesystem archive",
        "uploads.tar",
        "tar_structure_and_safe_extraction_with_byte_check",
    ),
    "factory_sqlite": (
        "Explicitly selected durable factory SQLite database",
        "factory.sqlite3",
        "standalone_sqlite_restore_integrity_check",
    ),
    "temporal_visibility": (
        "Temporal Visibility Elasticsearch 7.17.27",
        None,
        None,
    ),
}
MAX_AGE = timedelta(hours=72)  # "fresh" for a change in front of prod Postiz


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def guard(root, start, end):
    from content_factory.config import load_tenant
    from content_factory.shabbat import Code, PRESETS, check

    places = list(PRESETS.values())
    root = Path(root)
    if not root.is_dir():
        raise ValueError("tenant root unavailable")
    configs = sorted(root.glob("*/tenant.yaml"))
    if not configs:
        raise ValueError("tenant locations unavailable")
    seen = set()
    for config in configs:
        info = config.stat()
        identity = (info.st_dev, info.st_ino)
        if not stat.S_ISREG(info.st_mode) or identity in seen:
            raise ValueError("ambiguous tenant configuration")
        seen.add(identity)
        tenant = load_tenant(config)
        if tenant.slug != config.parent.name:
            raise ValueError("tenant slug does not match configuration directory")
        places.extend(tenant.shabbat_locations)

    first, last = (datetime.fromtimestamp(int(value), timezone.utc) for value in (start, end))
    if last < first:
        raise ValueError("clock advanced past cutoff")
    for at in (first, last):
        verdict = check(at, places)
        if verdict.code in (Code.IN_WINDOW, Code.SEND_DEADLINE):
            return 10
        if not verdict.allowed:
            return 1
        if at == first and last >= verdict.send_deadline:
            return 10
    return 0


# Both images provide a shell with read -t (Bash or BusyBox ash). The Docker
# exec shell becomes the supervisor and owns both children until it reaps them.
PG_EXEC = r'''
    job=$1
    session=$2
    shift 2
    shell=sh
    if command -v bash >/dev/null 2>&1; then shell=bash; fi
    exec "$shell" -ec "$session" "$job" "$@"
'''

PG_SESSION = r'''
    umask 077
    ulimit -c 0
    set -f
    read_clock() {
        IFS=' .' read -r seconds centis idle < /proc/uptime || return 1
        # /proc/uptime uses two decimal digits. The prefix avoids octal.
        now=$((seconds * 100 + 1$centis - 100))
    }
    read_lease() {
        read_clock || return 1
        limit=$deadline
        if [ "$expires" -lt "$limit" ]; then limit=$expires; fi
        remaining=$((limit - now))
        [ "$remaining" -gt 0 ] || return 1
        read_timeout="$((remaining / 100)).$((remaining % 100 / 10))$((remaining % 10))"
        IFS= read -r -t "$read_timeout" pulse || return 1
        case "$pulse" in ""|0*|*[!0-9]*) return 1 ;; esac
        expires=$((pulse * 100))
        read_clock && [ "$now" -lt "$limit" ] && [ "$now" -lt "$expires" ]
    }
    dump_running() {
        { IFS= read -r entry < "/proc/$dump/stat"; } 2>/dev/null || return 1
        set -- ${entry##*) }
        [ "${2:-}" = "$$" ] && [ "$1" != Z ] && [ "$1" != X ]
    }
    stop_dump() {
        # The watchdog can only wake the owner. The owner checks parentage
        # immediately before signalling its dump, and never signals a group.
        if [ -n "$watchdog" ] && [ "$dump" != "$watchdog" ] && dump_running; then
            kill -s KILL "$dump" || :
        fi
    }
    reap() {
        # A trapped signal can interrupt wait before it collects the child.
        while :; do
            interrupted=0
            child_status=0
            wait "$1" || child_status=$?
            if [ "$interrupted" = 0 ] || [ "$child_status" -le 128 ]; then
                [ "$child_status" != 127 ]
                return
            fi
        done
    }

    cancelled=0 watchdog=
    trap 'cancelled=1; interrupted=1; stop_dump' TERM HUP INT USR1
    export PGOPTIONS="-c default_transaction_read_only=on" PGCONNECT_TIMEOUT=5
    export PGPASSWORD="${POSTGRES_PASSWORD:-}"
    unset PGHOSTADDR PGDATABASE PGSERVICE PGSERVICEFILE
    user=${POSTGRES_USER:-postgres}
    db=${2:-${POSTGRES_DB:-$user}}
    case "$db" in ""|*[!A-Za-z0-9_.-]*) cancelled=1 ;; esac

    read_clock
    deadline=$((now + $1 * 100))
    expires=$((now + 400))
    if read_lease && [ "$cancelled" = 0 ]; then
        exec 3<&0
        (exec pg_dump -w -h /var/run/postgresql -U "$user" -d "$db" -Fc --lock-wait-timeout=5s) </dev/null 3<&- &
        dump=$!
        (
            while dump_running && read_lease; do :; done
            if dump_running; then kill -s USR1 "$$"; fi
        ) <&3 3<&- &
        watchdog=$!
        exec 3<&-
        if [ "$cancelled" = 1 ]; then stop_dump; fi

        reaped=1
        reap "$dump" || reaped=0
        dump_status=$child_status
        reap "$watchdog" || reaped=0
        [ "$reaped" = 1 ] && [ "$watchdog" != "$dump" ] || exit 1
        if [ "$dump_status" = 0 ] && [ "$child_status" = 0 ] && [ "$cancelled" = 0 ]; then
            printf '\n%s dumped\n' "$0" >&2
        fi
    fi
    printf '\n%s stopped\n' "$0" >&2
'''


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pg_dump(marker, container, job, runtime, *database):
    """Keep the CLI attached during cancellation so it can return stop proof."""
    stopped = False

    def cancel(_signum, _frame):
        nonlocal cancelled
        cancelled = True

    cancelled = False
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, cancel)
    deadline = time.monotonic() + int(runtime)
    marker = Path(marker)
    with private_output(marker) as warning:
        warning.write(f"WARNING: pg_dump stop unconfirmed for container {container}, job {job}\n".encode())
        warning.flush()
        os.fsync(warning.fileno())
    sync_directory(marker.parent)
    sync_directory(marker.parent.parent)

    dumped = stopped_seen = reply_eof = False
    dumped_line = f"{job} dumped".encode()
    stopped_line = f"{job} stopped".encode()
    pending = b""
    process = None
    try:
        if cancelled:
            stopped = True
            return 1
        process = subprocess.Popen(
            ["docker", "exec", "-i", container, "sh", "-ec", PG_EXEC, "sh", job,
             PG_SESSION, runtime, *database],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        with process.stdin as lease, process.stderr as reply, selectors.DefaultSelector() as selector:
            selector.register(reply, selectors.EVENT_READ)
            os.set_blocking(lease.fileno(), False)
            next_pulse = 0
            while time.monotonic() < deadline + 7:
                now = time.monotonic()
                if cancelled or now >= deadline:
                    deadline = min(deadline, now)
                    lease.close()
                elif process.poll() is not None:
                    lease.close()
                elif not lease.closed and now >= next_pulse:
                    expires = int(time.clock_gettime(time.CLOCK_BOOTTIME)) + 4
                    try:
                        os.write(lease.fileno(), f"{expires}\n".encode())
                    except BrokenPipeError:
                        lease.close()
                    except BlockingIOError:
                        pass
                    next_pulse = now + 0.5
                if not selector.select(0.1):
                    continue
                data = os.read(reply.fileno(), 4096)
                if not data:
                    reply_eof = True
                    break
                *lines, pending = (pending + data).split(b"\n")
                dumped |= dumped_line in lines
                stopped_seen |= stopped_line in lines
                pending = pending[-128:]
        try:
            status = process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            return 1
        stopped = status == 0 and reply_eof and stopped_seen
        return 0 if stopped and dumped and not cancelled and time.monotonic() < deadline else 1
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        if stopped:
            marker.unlink()
            sync_directory(marker.parent)


def sqlite_readonly(path):
    conn = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


def snapshot_sqlite(source, destination):
    info = Path(source).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid factory SQLite file")
    with open(source, "rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError("invalid SQLite header")
    # Keep a read transaction open across the online backup so it reads one
    # committed snapshot, including pages still in the live WAL.
    with closing(sqlite_readonly(source)) as live, closing(sqlite3.connect(destination)) as copy:
        live.execute("BEGIN")
        live.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        live.backup(copy, pages=128, sleep=0.1)
        if copy.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("SQLite snapshot must be standalone")


def verify_sqlite(artifact, scratch):
    from content_factory.health import Status, check_db
    from content_factory.storage import Store

    restored = Path(scratch) / "factory-restored.sqlite3"
    restored.touch(mode=0o600, exist_ok=False)
    shutil.copyfile(artifact, restored)
    with closing(sqlite_readonly(restored)) as db:
        if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError("SQLite artifact is not standalone")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        health = check_db(db, None)
        if health.status != Status.OK:
            raise ValueError(health.detail)
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite foreign key check failed")

        # Build the reference from the same migrations as a new factory DB.
        # Include indexes, triggers and table definitions as well as the ledger.
        with TemporaryDirectory(dir=scratch) as reference, Store(Path(reference) / "schema.sqlite3") as factory:
            factory.migrate()
            schema = "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
            if not set(map(tuple, factory.db.execute(schema))) <= set(db.execute(schema)):
                raise ValueError("factory schema differs from its migrations")
            ledger = "SELECT version, tenant_slug, name, checksum FROM schema_migrations"
            if set(map(tuple, factory.db.execute(ledger))) != set(db.execute(ledger)):
                raise ValueError("factory migration ledger differs from shipped migrations")


def verify_uploads(artifact, scratch):
    root = Path(scratch) / "uploads"
    root.mkdir(mode=0o700)
    seen = set()
    with open(artifact, "rb") as stream, tarfile.open(fileobj=stream, mode="r:") as archive:
        for member in archive:
            parts = member.name.split("/")
            if member.name.startswith("/") or ".." in parts:
                raise ValueError("unsafe archive path")
            parts = tuple(part for part in parts if part not in ("", "."))
            if parts in seen or not (member.isdir() or member.isreg()) or member.issparse():
                raise ValueError("unsafe archive member")
            seen.add(parts)
            if member.isdir():
                if member.size:
                    raise ValueError("directory with payload")
            elif not parts:
                raise ValueError("invalid archive file path")

            parent = root
            for part in parts if member.isdir() else parts[:-1]:
                parent = parent / part
                parent.mkdir(mode=0o700, exist_ok=True)
            if member.isdir():
                continue
            destination = parent / parts[-1]
            with archive.extractfile(member) as source, private_output(destination) as restored:
                checksum = hashlib.sha256()
                while data := source.read(1024 * 1024):
                    checksum.update(data)
                    restored.write(data)
                if restored.tell() != member.size:
                    raise ValueError("short archive member")
            with destination.open("rb") as restored:
                if hashlib.file_digest(restored, "sha256").digest() != checksum.digest():
                    raise ValueError("restored file differs")

        # tarfile can stop at EOF or the first zero header. Require both end
        # blocks and reject malformed headers or trailing data hidden after them.
        stream.seek(archive.offset)
        padding = 0
        while data := stream.read(1024 * 1024):
            if data.strip(b"\0"):
                raise ValueError("invalid archive trailer")
            padding += len(data)
        if padding < 1024 or padding % 512:
            raise ValueError("incomplete archive trailer")


def private_output(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb")


def checksum_entries(path):
    return {name: digest for digest, name in (line.split("  ", 1) for line in Path(path).read_text().splitlines())}


def write_receipt(events, checksums, generation, checked_at):
    times = {}
    for line in Path(events).read_text().splitlines():
        component, step, start, end = line.split()
        times.setdefault(component, {})[step] = {"started_at": start, "finished_at": end}
    digests = checksum_entries(checksums)
    components = {}
    for name, (scope, artifact, check) in COMPONENTS.items():
        if artifact in digests:
            components[name] = {
                "scope": scope,
                "capture": {"status": "captured", **times[name]["capture"]},
                "verification": {"status": "verified", "check": check, **times[name]["verification"]},
                "artifacts": [{"path": artifact, "sha256": digests[artifact]}],
            }
        else:
            reason = (
                "no Elasticsearch snapshot repository or linked restore in this run"
                if name == "temporal_visibility"
                else "no durable factory SQLite source selected"
            )
            components[name] = {
                "scope": scope,
                "capture": {"status": "absent", "checked_at": checked_at, "reason": reason},
                "verification": {"status": "absent", "checked_at": checked_at},
                "artifacts": [],
            }
    print(json.dumps({
        "version": 1,
        "generation": generation,
        "status": "verified_partial",
        "complete_restore": False,
        "capture_consistency": "independent_capture_intervals",
        "components": components,
    }, indent=2))


def check_receipt(directory, generation, *artifacts):
    directory = Path(directory)
    expected_names = {*artifacts, "SHA256SUMS", "receipt.json"}
    if {entry.name for entry in directory.iterdir()} != expected_names:
        raise ValueError("unexpected generation contents")
    for name in expected_names:
        info = (directory / name).lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_size == 0):
            raise ValueError("invalid generation file")
    receipt = json.loads((directory / "receipt.json").read_text())
    if (receipt["version"] != 1 or receipt["generation"] != generation
            or receipt["status"] != "verified_partial" or receipt["complete_restore"] is not False
            or receipt["capture_consistency"] != "independent_capture_intervals"
            or set(receipt["components"]) != set(COMPONENTS)):
        raise ValueError("invalid partial receipt")
    digests = checksum_entries(directory / "SHA256SUMS")
    for name, (scope, artifact, check) in COMPONENTS.items():
        component = receipt["components"][name]
        capture = component["capture"]
        verification = component["verification"]
        if scope != component["scope"]:
            raise ValueError("wrong receipt scope")
        if artifact in artifacts:
            if (capture["status"] != "captured" or verification["status"] != "verified"
                    or verification["check"] != check
                    or component["artifacts"] != [{"path": artifact, "sha256": digests[artifact]}]):
                raise ValueError("invalid artifact receipt")
            order = [timestamp(step[edge]) for step in (capture, verification)
                     for edge in ("started_at", "finished_at")]
            if any(value.utcoffset() != timezone.utc.utcoffset(None) for value in order) or order != sorted(order):
                raise ValueError("invalid capture or verification time")
        elif (name not in {"factory_sqlite", "temporal_visibility"}
              or capture["status"] != "absent" or verification["status"] != "absent"
              or not capture["reason"] or component["artifacts"]
              or timestamp(capture["checked_at"]) != timestamp(verification["checked_at"])):
            raise ValueError("invalid absent component")


def check_order(what, now, *moments):
    moments = [timestamp(moment) for moment in moments]
    if moments != sorted(moments) or moments[-1] > now:
        raise ValueError(f"invalid times of {what}")
    if now - moments[0] > MAX_AGE:
        raise ValueError(f"{what} is older than {MAX_AGE}")


def check_linked_restore(linked_receipt):
    """Refuse unless all that Postiz needs is captured, restored and fresh, Visibility together with SQL History.

    The receipt of postiz_linked_restore.sh names the other two: the generation of postiz_prod_backup.sh and the
    Visibility receipt of server-root. The factory SQLite may be absent: the Shabbat gate in front of Postiz does not
    wait for it (DECISIONS.md, 2026-12-28).
    """
    now = datetime.now(timezone.utc)
    linked = json.loads(Path(linked_receipt).read_text())
    if linked["status"] != "verified_linked_temporal":
        raise ValueError(f"not a linked restore: status {linked['status']}")
    counts = [linked[key] for key in ("visibility_docs", "listed", "described")]
    if any(type(count) is not int or count <= 0 for count in counts):
        raise ValueError(f"the linked restore proves nothing: counts {counts}")
    directory, visibility_receipt = Path(linked["history_generation"]), Path(linked["visibility_receipt"])
    if not directory.is_absolute() or not visibility_receipt.is_absolute():
        raise ValueError("the linked restore names a relative path")

    witness = visibility_receipt.read_bytes()
    if hashlib.sha256(witness).hexdigest() != linked["visibility_receipt_sha256"]:
        raise ValueError("the Visibility receipt is not the one that was restored")
    visibility = json.loads(witness)
    snapshot, shards, compare = visibility["snapshot"], visibility["snapshot"]["shards"], visibility["restore"]["compare"]
    if visibility["component"] != "temporal_visibility" or visibility["status"] != "restored":
        raise ValueError("Visibility is not restored")
    if shards["failed"] != 0 or not 0 < shards["total"] == shards["successful"]:
        raise ValueError(f"incomplete Visibility snapshot: shards {shards}")
    if not compare["pre"] == compare["post"] == compare["restored"] == linked["visibility_docs"]:
        raise ValueError(f"Visibility counts differ: {compare}, linked restore {linked['visibility_docs']}")

    receipt = json.loads((directory / "receipt.json").read_text())
    if (receipt["version"] != 1 or receipt["generation"] != directory.name
            or receipt["status"] not in ("verified_partial", "verified")
            or set(receipt["components"]) != set(COMPONENTS)):
        raise ValueError("invalid receipt")
    digests = checksum_entries(directory / "SHA256SUMS")
    if "receipt.json" not in digests:
        raise ValueError("SHA256SUMS does not cover the receipt")
    for name, digest in digests.items():
        with (directory / name).open("rb") as stream:
            if Path(name).name != name or hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA256SUMS mismatch: {name}")
    if digests.get(COMPONENTS["temporal_history"][1]) != linked["history_sha256"]:
        raise ValueError("SQL History is not the one that was restored")
    for name in ("postiz_sql", "temporal_history", "postiz_uploads"):
        scope, artifact, check = COMPONENTS[name]
        component = receipt["components"][name]
        capture, verification = component["capture"], component["verification"]
        if capture["status"] != "captured" or verification["status"] != "verified":
            raise ValueError(f"{name} is not captured and verified")
        if (scope != component["scope"] or verification["check"] != check or artifact not in digests
                or component["artifacts"] != [{"path": artifact, "sha256": digests[artifact]}]):
            raise ValueError(f"invalid receipt of {name}")
        check_order(name, now, *(step[edge] for step in (capture, verification) for edge in ("started_at", "finished_at")))
    # One chain: the snapshot, then SQL History of the same window, then the restore of both.
    history = receipt["components"]["temporal_history"]["capture"]
    check_order("the linked restore", now, snapshot["start"], snapshot["end"], history["started_at"],
                history["finished_at"], linked["confirmed_at"])


if __name__ == "__main__":
    commands = {
        "guard": guard,
        "pg_dump": pg_dump,
        "snapshot-sqlite": snapshot_sqlite,
        "verify-sqlite": verify_sqlite,
        "verify-uploads": verify_uploads,
        "write-receipt": write_receipt,
        "check-receipt": check_receipt,
        "check-linked-restore": check_linked_restore,
    }
    sys.exit(commands[sys.argv[1]](*sys.argv[2:]))
