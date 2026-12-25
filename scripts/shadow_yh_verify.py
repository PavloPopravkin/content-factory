#!/usr/bin/env python3
"""Prove that the YourHelp shadow database has sent nothing (Shadow YourHelp B4).

Read-only on the database (it reads a temporary copy of the database and its WAL, see `snapshot_connection`).
One line per check. Exit 0 only if every check passes, 1 if any check fails, 2 if nothing failed but a check was
skipped. Output holds counts only: no ids, names, captions, URLs, channel config or personal data.

    PYTHONPATH=src .venv/bin/python scripts/shadow_yh_verify.py --db shadow.sqlite3 \
        --postiz-counts "1|0|0" [--max-age-hours 30] [--tenant yourhelp]

`--postiz-counts` is "<organizations>|<integrations>|<posts>" from psql in the shadow Postiz. It is mandatory:
the proof that Postiz holds nothing never comes from this database. `--skip-postiz` replaces it for tests and for
the database-only evidence check of the refresh script; it prints SKIP and can never produce exit 0.
"""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import Iterator

from content_factory.importers.common import IMPORT_RUN_EVENT
from content_factory.models import ActivePublisher, State, imported_delivery_key
from content_factory.storage import Via

EXPECTED_POSTIZ_COUNTS = "1|0|0"
POSTIZ_COUNTS_SHAPE = re.compile(r"[0-9]{1,6}\|[0-9]{1,6}\|[0-9]{1,6}")  # a longer digit run could be a phone number
# Tables only the factory scheduler, the guard or the Postiz adapter write. The importer never touches them.
# A missing table counts as empty (an older schema); `postiz_draft` is listed in case a later migration adds it.
FACTORY_TABLES = ("attempt", "attempt_op", "guard_attempt", "guard_step", "guard_event", "postiz_post",
                  "postiz_post_media", "postiz_draft", "publisher_bucket")
# Events the scheduler or the approval flow write. Import and admin login write none of them. Every `guard_*`
# event belongs to the guard as well (guard_attempt_expired, guard_report, ...), with or without a delivery.
FACTORY_EVENTS = ("submitting", "retry_submitting", "deferred", "slot_missed", "slot_approved", "approval_reset",
                  "postiz_post_linked", "delivery_guard_late_effect", "publish_blocked")
EVENTS_SQL = ("SELECT count(*) FROM event_log WHERE event IN ({marks}) OR delivery_id IS NOT NULL "
              "OR event LIKE 'guard\\_%' ESCAPE '\\'")
# Delivery states an import can produce. Everything else was written by the scheduler or a publisher.
IMPORT_STATES = (State.PUBLISHED.value, State.UNKNOWN.value)
STAGES = ("draft", "verified", "promoting", "promoted")


@dataclass
class Result:
    number: int
    name: str
    ok: bool | None  # None = skipped
    detail: str

    def line(self) -> str:
        return f"{'SKIP' if self.ok is None else 'PASS' if self.ok else 'FAIL'} {self.number} {self.name}: {self.detail}"


@contextmanager
def snapshot_connection(path: Path) -> Iterator[sqlite3.Connection]:
    """Read-only connection to a private copy of the database and its sidecars.

    The file read is the real one: symlinks are resolved first, so the WAL that sits beside the target is the one
    copied (beside a symlink there is none). Reading a WAL database in place, even with mode=ro, makes SQLite create
    `<db>-shm` next to it, and the refresh script treats any sidecar as a live writer and refuses to swap. Copying
    db, -wal and -journal into a temporary directory leaves the shadow directory byte for byte as it was: the -shm
    SQLite needs is created in the copy and deleted with it. A shadow database has no live writer while it is
    verified (refresh and verify run with the factory stopped), so the copy is consistent.
    """
    real = path.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="shadow-verify-") as scratch:
        target = Path(scratch) / "db.sqlite3"
        shutil.copyfile(real, target)
        for suffix in ("-wal", "-journal"):
            sidecar = real.with_name(real.name + suffix)
            if sidecar.exists():
                shutil.copyfile(sidecar, target.with_name(target.name + suffix))
        db = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
        try:
            db.execute("PRAGMA query_only=ON")
            yield db
        finally:
            db.close()


def counted(label: str, found: list) -> str:
    return f"{label}={len(found)}"


def parse_time(value: object) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def last_import(db: sqlite3.Connection, tenant: str) -> tuple[datetime | None, int]:
    """Newest legacy_import_run time of the tenant (None if absent or unreadable) and how many runs exist."""
    rows = db.execute("SELECT at FROM event_log WHERE tenant_slug=? AND event=?", (tenant, IMPORT_RUN_EVENT)).fetchall()
    times = [at for at in (parse_time(row[0]) for row in rows) if at is not None]
    return (max(times) if times else None), len(rows)


def check_no_factory_sends(db: sqlite3.Connection, tenant: str, *, need_import_time: bool = True) -> Result:
    name = "deliveries come from the import only"
    problems: list[str] = []
    rows = db.execute("SELECT id,tenant_slug,slot_id,state,delivery_key,created_at,external_ids,channel_id "
                      "FROM delivery").fetchall()
    own = [row for row in rows if row[1] == tenant]
    foreign = [row for row in rows if row[1] != tenant]
    if foreign:
        problems.append(counted("deliveries_of_other_tenants", foreign))
    slots = {row[0] for row in db.execute("SELECT id FROM slot WHERE tenant_slug=?", (tenant,))}
    channels = {row[0] for row in db.execute("SELECT id FROM channel WHERE tenant_slug=?", (tenant,))}
    imported_slots = {row[0] for row in db.execute(
        "SELECT slot_id FROM event_log WHERE tenant_slug=? AND event='legacy_slot_imported'", (tenant,))} & slots
    imported_at, _ = last_import(db, tenant)

    def flag(label: str, found: list) -> None:
        if found:
            problems.append(counted(label, found))

    # Origin of one delivery: the importer's exact key for an imported slot and an existing channel of the tenant.
    # A key that merely starts with the import prefix proves nothing.
    flag("not_import_key", [row[0] for row in own
                            if row[7] not in channels or row[4] != imported_delivery_key(tenant, row[2], row[7])])
    flag("slot_without_import_event", [row[0] for row in own if row[2] not in imported_slots])
    flag("state_not_from_import", [row[0] for row in own if row[3] not in IMPORT_STATES])
    stages = []
    for row in own:
        try:
            external = json.loads(row[6])
        except ValueError:
            external = {}
        if isinstance(external, dict) and external.get("stage") in STAGES:
            stages.append(row[0])
    flag("postiz_stage_marker", stages)
    # An imported delivery carries the legacy receipt time as created_at, so a time after the import run is a hint
    # (clock skew in the legacy journal gives the same), not proof of a send. The refresh guard (sends-only mode)
    # relies on hard evidence only: exact keys, import events, states, factory tables and events. Otherwise a clean
    # shadow with a future-dated receipt, or one built by an importer that did not record its run, would lock every
    # later refresh out (review B4 round 2).
    if need_import_time:
        if imported_at is None:
            problems.append("import_time_unknown")
        else:
            flag("created_after_import", [row[0] for row in own
                                          if (at := parse_time(row[5])) is None or at > imported_at])
    for table in FACTORY_TABLES:
        if table_exists(db, table):
            count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608 - fixed names above
            if count:
                problems.append(f"{table}_rows={count}")
    events = db.execute(EVENTS_SQL.format(marks=",".join("?" * len(FACTORY_EVENTS))), FACTORY_EVENTS).fetchone()[0]
    if events:
        problems.append(f"factory_events={events}")
    missed = [row[0] for row in db.execute("SELECT id FROM slot WHERE missed=1 AND tenant_slug=?", (tenant,))]
    flag("missed_slots", missed)
    return Result(1, name, not problems, "; ".join(problems) or f"deliveries={len(own)} slots={len(imported_slots)}")


def check_channels(db: sqlite3.Connection, tenant: str) -> Result:
    name = "channels are legacy-owned and dry"
    rows = db.execute("SELECT id,active_publisher,config FROM channel WHERE tenant_slug=?", (tenant,)).fetchall()
    if not rows:
        return Result(2, name, False, "no channels")
    owner_bad = [row[0] for row in rows if not str(row[1]).startswith("legacy_")
                 or row[1] not in {owner.value for owner in ActivePublisher}]
    publisher_bad = []
    for row in rows:
        try:
            config = json.loads(row[2])
        except ValueError:
            config = None
        if not isinstance(config, dict) or config.get("publisher") != "dry":
            publisher_bad.append(row[0])
    problems = []
    if owner_bad:
        problems.append(counted("not_legacy_owner", owner_bad))
    if publisher_bad:
        problems.append(counted("not_dry", publisher_bad))
    flips = db.execute("SELECT count(*) FROM event_log WHERE tenant_slug=? AND event='active_publisher_changed'",
                       (tenant,)).fetchone()[0]
    if flips:
        problems.append(f"owner_changes={flips}")
    return Result(2, name, not problems, "; ".join(problems) or f"channels={len(rows)}")


def check_approvals(db: sqlite3.Connection, tenant: str) -> Result:
    name = "approvals are import audit only"
    problems = []
    rows = db.execute("SELECT id,via FROM approval WHERE tenant_slug=?", (tenant,)).fetchall()
    bad = [row[0] for row in rows if row[1] != Via.IMPORT.value]
    if bad:
        problems.append(counted("approval_not_import", bad))
    approved = [row[0] for row in db.execute(
        "SELECT id FROM slot WHERE tenant_slug=? AND (approved_version IS NOT NULL OR approved_hash IS NOT NULL)",
        (tenant,))]
    if approved:
        problems.append(counted("slots_with_live_approval", approved))
    return Result(3, name, not problems, "; ".join(problems) or f"import_audit_rows={len(rows)}")


def check_postiz(counts: str | None) -> Result:
    name = "Postiz holds nothing"
    if counts is None:
        return Result(4, name, None, "--postiz-counts not given")
    counts = counts.strip()
    # Only digits of a plausible size are echoed; anything else is "malformed", whatever it contained.
    if not POSTIZ_COUNTS_SHAPE.fullmatch(counts):
        return Result(4, name, False, f"orgs|integrations|posts=malformed expected={EXPECTED_POSTIZ_COUNTS}")
    if counts == EXPECTED_POSTIZ_COUNTS:
        return Result(4, name, True, f"orgs|integrations|posts={counts}")
    return Result(4, name, False, f"orgs|integrations|posts={counts} expected={EXPECTED_POSTIZ_COUNTS}")


def check_fresh(db: sqlite3.Connection, tenant: str, max_age_hours: float, now: datetime) -> Result:
    name = "last import is recent"
    at, runs = last_import(db, tenant)
    if at is None:
        return Result(5, name, False, f"no readable {IMPORT_RUN_EVENT} event (runs={runs})")
    age = now - at
    detail = f"last_import={at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} age_hours={age.total_seconds() / 3600:.1f}"
    if age < -timedelta(minutes=5):
        return Result(5, name, False, f"{detail} (in the future)")
    if age > timedelta(hours=max_age_hours):
        return Result(5, name, False, f"{detail} max={max_age_hours:g}")
    return Result(5, name, True, detail)


def verify(db_path: Path, *, tenant: str = "yourhelp", postiz_counts: str | None = None, max_age_hours: float = 30,
           now: datetime | None = None, sends_only: bool = False) -> list[Result]:
    """Library entry point: `postiz_counts=None` gives a SKIP for check 4. Only `main` makes the counts mandatory.
    `sends_only` runs checks 1-3 (the refresh guard on the old and the new database)."""
    now = now or datetime.now(timezone.utc)
    try:
        with snapshot_connection(db_path) as db:
            checks = (lambda: check_no_factory_sends(db, tenant, need_import_time=not sends_only),
                      lambda: check_channels(db, tenant), lambda: check_approvals(db, tenant))
            if not sends_only:
                checks += (lambda: check_postiz(postiz_counts), lambda: check_fresh(db, tenant, max_age_hours, now))
            results = []
            for number, check in enumerate(checks, 1):
                try:
                    results.append(check())
                except sqlite3.Error as exc:  # an unreadable table must read as a failure, never as a pass
                    results.append(Result(number, "check could not run", False, type(exc).__name__))
            return results
    except (sqlite3.Error, OSError) as exc:
        return [Result(0, "database opens read-only", False, type(exc).__name__)]


def exit_code(results: list[Result]) -> int:
    if any(result.ok is False for result in results):
        return 1
    return 2 if any(result.ok is None for result in results) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="shadow database (a copy of it is read)")
    parser.add_argument("--tenant", default="yourhelp")
    postiz = parser.add_mutually_exclusive_group(required=True)
    postiz.add_argument("--postiz-counts", help='"<orgs>|<integrations>|<posts>" from psql in the shadow Postiz')
    postiz.add_argument("--skip-postiz", action="store_true",
                        help="tests only: check 4 prints SKIP and the exit code is 2")
    postiz.add_argument("--sends-only", action="store_true",
                        help="the refresh guard: checks 1-3 only, exit 0 when they pass (no Postiz, no age check)")
    parser.add_argument("--max-age-hours", type=float, default=30, help="newest import must be younger (default 30)")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print("FAIL 0 database opens read-only: no such file")
        return 1
    results = verify(args.db, tenant=args.tenant, postiz_counts=args.postiz_counts, max_age_hours=args.max_age_hours,
                     sends_only=args.sends_only)
    for result in results:
        print(result.line())
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
