"""Bind the authoritative daily capture to the database built by shadow refresh."""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from select import select
import sqlite3
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from .config import Tenant, load_tenant
from .importers.common import has_public_receipt, legacy_channel_id
from .importers.yourhelp import KYIV, read_yourhelp
from .storage import Store

CAPTURE_VERSION = 2
CAPTURE_EVENT = f"shadow_yourhelp_capture_v{CAPTURE_VERSION}"
SNAPSHOT_NAMES = ("slots.json", "slots-state.json", "posted.jsonl")
LOOKBACK_DAYS = 3
LEGACY_DIRECTORY = Path("/root/compute/yourhelp-autopost")
MAX_BYTES = 32 * 1024 * 1024
CAPTURE_SECONDS = 120
EXPECTED_SKIPS = {"legacy state without a publication receipt", "past plan entry without a publication receipt",
                  "held for manual approval"}


class RetentionError(ValueError):
    """Fixed diagnostic safe to report from the retention command."""


def snapshot_paths(source: Path) -> list[Path]:
    return [source, *(source.with_name(name) for name in SNAPSHOT_NAMES[1:])]


def snapshot_digests(source: Path) -> tuple[str, ...]:
    digests = []
    try:
        for path in snapshot_paths(source):
            if not path.is_file():
                raise ValueError("missing or unreadable YourHelp snapshot file")
            with path.open("rb") as file:
                if not file.read(1):
                    raise ValueError("YourHelp snapshot file is empty")
                file.seek(0)
                digests.append(file_digest(file, "sha256").hexdigest())
    except OSError as exc:
        raise ValueError("missing or unreadable YourHelp snapshot file") from exc
    return tuple(digests)


def covered_days(captured_at: datetime) -> list[date]:
    capture_day = captured_at.astimezone(KYIV).date()
    return [capture_day - timedelta(days=offset) for offset in range(LOOKBACK_DAYS, 0, -1)]


@dataclass(frozen=True)
class Capture:
    started_at: str
    media_root: str
    digests: tuple[str, ...]
    orphans: tuple[tuple[str, str, str], ...] = ()  # legacy ID, channel ID, Kyiv day

    @classmethod
    def load(cls, data: str) -> "Capture":
        try:
            row = json.loads(data)
            orphans = row.get("orphans", [])
            if not isinstance(orphans, list):
                raise ValueError
            for entry in orphans:
                if (not isinstance(entry, list) or len(entry) != 3
                        or any(not isinstance(value, str) or not value.strip() for value in entry)
                        or date.fromisoformat(entry[2]).isoformat() != entry[2]):
                    raise ValueError
            capture = cls(row["started_at"], row["media_root"], tuple(row["digests"]), tuple(map(tuple, orphans)))
            if not Path(capture.media_root).is_absolute():
                raise ValueError
            covered_days(capture.time())
            return capture
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid YourHelp capture evidence") from exc

    def time(self) -> datetime:
        at = datetime.fromisoformat(self.started_at)
        if at.tzinfo is None or at > datetime.now(timezone.utc):
            raise ValueError("invalid YourHelp capture time")
        return at

    def verify(self, source: Path) -> None:
        if self.digests != snapshot_digests(source):
            raise ValueError("YourHelp snapshot does not match the captured inputs")

    def bind(self, db: sqlite3.Connection) -> None:
        # Written only into the staged DB before the atomic swap, with the imported rows.
        with db:
            db.execute("INSERT INTO event_log (id,tenant_slug,at,event,details) VALUES (?,?,?,?,?)",
                       (str(uuid4()), "yourhelp", datetime.now(timezone.utc).isoformat(),
                        CAPTURE_EVENT, json.dumps(asdict(self))))

    @classmethod
    def from_db(cls, db: sqlite3.Connection) -> "Capture":
        rows = db.execute("SELECT details FROM event_log WHERE tenant_slug='yourhelp' AND event=?",
                          (CAPTURE_EVENT,)).fetchall()
        if len(rows) != 1:
            raise ValueError("shadow database has no unique YourHelp daily capture evidence")
        return cls.load(rows[0][0])


def _read_canonical(name: str, deadline: float) -> bytes:
    if name not in SNAPSHOT_NAMES:
        raise ValueError("unsupported YourHelp snapshot file")
    with subprocess.Popen(["sudo", "-n", "cat", "--", str(LEGACY_DIRECTORY / name)],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) as reader:
        data = bytearray()
        try:
            while len(data) <= MAX_BYTES:
                left = deadline - monotonic()
                if left <= 0 or not select([reader.stdout], [], [], left)[0]:
                    raise TimeoutError("YourHelp capture timed out")
                chunk = os.read(reader.stdout.fileno(), min(65536, MAX_BYTES + 1 - len(data)))
                if not chunk:
                    if reader.wait(timeout=max(0, deadline - monotonic())) == 0:
                        return bytes(data)
                    break
                data.extend(chunk)
            raise ValueError(f"snapshot {name}")
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("YourHelp capture timed out") from exc
        finally:
            if reader.poll() is None:
                reader.terminate()
                try:
                    reader.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    reader.kill()


def capture_yourhelp(directory: Path, *, read_file: Callable[[str], bytes] | None = None,
                     now: Callable[[], datetime] | None = None) -> Capture:
    directory = directory.resolve(strict=True)
    if any(directory.iterdir()):
        raise ValueError("YourHelp capture requires an empty snapshot directory")
    if read_file is None:
        info = directory.stat()
        try:
            fs = subprocess.run(["stat", "-f", "-c", "%T", "--", str(directory)],
                                capture_output=True, timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("cannot verify the YourHelp snapshot directory") from exc
        if info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700 or fs.returncode or (
                fs.stdout.strip() not in (b"tmpfs", b"ramfs")):
            raise ValueError("YourHelp capture requires a private tmpfs snapshot directory")
    deadline = monotonic() + CAPTURE_SECONDS
    started_at = datetime.now(timezone.utc) if now is None else now()

    def read(name: str) -> bytes:
        if monotonic() >= deadline:
            raise TimeoutError("YourHelp capture timed out")
        data = _read_canonical(name, deadline) if read_file is None else read_file(name)
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError(f"snapshot {name}")
        return data

    digests = []
    for name in SNAPSHOT_NAMES:
        data = read(name)
        with (directory / name).open("xb") as file:
            file.write(data)
        digests.append(sha256(data).hexdigest())
    # Compare complete sets in the same order. Only the first set is written to tmpfs.
    repeated = tuple(sha256(read(name)).hexdigest() for name in SNAPSHOT_NAMES)
    if monotonic() >= deadline:
        raise TimeoutError("YourHelp capture timed out")
    if tuple(digests) != repeated:
        raise ValueError("unstable YourHelp snapshot")
    capture = Capture(started_at.isoformat(), str(directory), repeated)
    capture.time()
    return capture


def _confirmed_deliveries(db: sqlite3.Connection, tenant: Tenant) -> set[tuple[str, str, str]]:
    query = """
        SELECT d.channel_id, d.external_ids, json_extract(e.details, '$.legacy_id'), d.created_at
        FROM delivery d JOIN event_log e ON e.tenant_slug=d.tenant_slug AND e.slot_id=d.slot_id
        WHERE d.tenant_slug=? AND d.state='published' AND e.event='legacy_slot_imported'
    """
    types = {channel.id: channel.type for channel in tenant.channels}
    return {(legacy, channel, datetime.fromisoformat(at).astimezone(KYIV).date().isoformat())
            for channel, fields, legacy, at in db.execute(query, (tenant.slug,))
            if has_public_receipt(json.loads(fields), types.get(channel, ""))}


def verify_retained_history(previous: sqlite3.Connection | None, staged: sqlite3.Connection, tenant: Tenant,
                            source: Path, capture: Capture) -> Capture:
    capture.verify(source)
    report = read_yourhelp(source, media_root=Path(capture.media_root), for_match=True)
    if report.warnings or report.skipped.keys() - EXPECTED_SKIPS:
        raise RetentionError("unsupported snapshot records")

    orphans = set()
    for legacy, receipts in report.orphan_receipts.items():
        for token, receipt in receipts.items():
            if receipt.state == "published":
                try:
                    channel = legacy_channel_id(tenant, token)
                except ValueError:
                    channel = token
                orphans.add((legacy, channel, receipt.at.astimezone(KYIV).date().isoformat()))
    available = _confirmed_deliveries(staged, tenant)
    if not available and not orphans:
        raise RetentionError("no confirmed history")
    if previous is not None:
        prior_capture = _previous_capture(previous, tenant.slug)
        if prior_capture and capture.time() < prior_capture.time():
            raise RetentionError("stale capture")
        covered = {day.isoformat() for day in covered_days(capture.time())} if prior_capture else set()
        current = available | orphans
        current_channels = {(legacy, channel) for legacy, channel, _ in current}
        for legacy, channel, day in _confirmed_deliveries(previous, tenant):
            if (legacy, channel) not in current_channels or (day in covered and (legacy, channel, day) not in current):
                raise RetentionError("confirmed history missing")
        if prior_capture:
            # The report can fail after the swap. Retain the orphan independently of report success.
            orphans.update(prior_capture.orphans)
    capture.verify(source)
    return replace(capture, orphans=tuple(sorted(orphans - available)))


def _previous_capture(db: sqlite3.Connection, tenant: str) -> Capture | None:
    if db.execute("SELECT 1 FROM event_log WHERE tenant_slug=? AND event=?", (tenant, CAPTURE_EVENT)).fetchone():
        return Capture.from_db(db)
    return None


@contextmanager
def _read_previous(path: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        yield None
        if path.exists():
            raise RetentionError("current database changed")
        return
    target = path.resolve(strict=True)
    wal = target.with_name(target.name + "-wal")
    shm = target.with_name(target.name + "-shm")
    if target.with_name(target.name + "-journal").exists() or (wal.exists() and not shm.exists()):
        raise RetentionError("current SQLite sidecar")
    with Store(target, read_only=True) as old:
        old.db.execute("BEGIN")
        yield old.db
    latest = path.stat()
    if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != (
            latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns):
        raise RetentionError("current database changed")


def check_refresh(source: Path, old_path: Path, staged_path: Path, *, preflight: bool) -> None:
    tenant = load_tenant(Path("tenants/yourhelp/tenant.yaml"))
    if not staged_path.is_file() or (old_path.exists() and staged_path.samefile(old_path)):
        raise RetentionError("invalid staged database")
    if any(staged_path.with_name(staged_path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RetentionError("staged SQLite sidecar")
    mode = "mode=ro&immutable=1" if preflight else "mode=rw"
    with closing(sqlite3.connect(staged_path.resolve().as_uri() + f"?{mode}", uri=True)) as staged:
        capture = Capture.from_db(staged)
        with _read_previous(old_path) as old:
            retained = verify_retained_history(old, staged, tenant, source, capture)
        if not preflight and retained != capture:
            with staged:
                staged.execute("UPDATE event_log SET details=? WHERE tenant_slug=? AND event=?",
                               (json.dumps(asdict(retained)), tenant.slug, CAPTURE_EVENT))


if __name__ == "__main__":
    try:
        if len(sys.argv) == 5 and sys.argv[1] in {"--check", "--retain"}:
            check_refresh(*map(Path, sys.argv[2:]), preflight=sys.argv[1] == "--check")
        elif len(sys.argv) == 3 and sys.argv[1] == "--check-manual":
            with _read_previous(Path(sys.argv[2])) as old:
                if old is not None and _previous_capture(old, "yourhelp"):
                    raise RetentionError("manual refresh requires a separate diagnostic database")
        else:
            sys.exit("usage: shadow_evidence (--check|--retain) SOURCE OLD_DB STAGED_DB | --check-manual OLD_DB")
    except RetentionError as exc:
        sys.exit(f"retained history: {exc}")
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        reason = "SQLite busy" if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else "SQLite check failed"
        sys.exit(f"retained history: {reason}")
    except (OSError, ValueError):
        sys.exit("retained history: invalid capture or unreadable input")
