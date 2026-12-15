#!/usr/bin/env python3
"""Prove that the YourHelp shadow database has sent nothing (Shadow YourHelp B4).

Read-only on the database. One line per check, exit 0 only if every check passes. Output holds counts and ids
only: no captions, URLs, channel config or personal data.

    PYTHONPATH=src .venv/bin/python scripts/shadow_yh_verify.py --db shadow.sqlite3 \
        [--postiz-counts "1|0|0"] [--max-age-hours 30] [--tenant yourhelp]

`--postiz-counts` is "<organizations>|<integrations>|<posts>" from psql in the shadow Postiz.
"""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

from content_factory.importers.common import IMPORT_RUN_EVENT
from content_factory.models import ActivePublisher, State, is_imported_delivery_key
from content_factory.storage import Via

EXPECTED_POSTIZ_COUNTS = "1|0|0"
SHOWN_IDS = 5
# Tables only the factory scheduler, the guard or the Postiz adapter write. The importer never touches them.
# A missing table counts as empty (an older schema); `postiz_draft` is listed in case a later migration adds it.
FACTORY_TABLES = ("attempt", "attempt_op", "guard_attempt", "guard_step", "guard_event", "postiz_post",
                  "postiz_post_media", "postiz_draft", "publisher_bucket")
# Events the scheduler, guard or approval flow write. Import and admin login write none of them.
FACTORY_EVENTS = ("submitting", "retry_submitting", "deferred", "slot_missed", "slot_approved", "approval_reset",
                  "postiz_post_linked", "guard_report", "guard_late_effect", "delivery_guard_late_effect")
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


def open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    # A checkpointed database has no WAL sidecars and needs no write access to be read; a live writer keeps them.
    if not path.with_name(path.name + "-wal").exists():
        uri += "&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def ids(rows: list) -> str:
    shown = ",".join(str(row) for row in rows[:SHOWN_IDS])
    return f"[{shown}{',...' if len(rows) > SHOWN_IDS else ''}]"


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


def check_no_factory_sends(db: sqlite3.Connection, tenant: str) -> Result:
    name = "deliveries come from the import only"
    problems: list[str] = []
    rows = db.execute("SELECT id,tenant_slug,slot_id,state,delivery_key,created_at,external_ids FROM delivery").fetchall()
    own = [row for row in rows if row[1] == tenant]
    foreign = [row[0] for row in rows if row[1] != tenant]
    if foreign:
        problems.append(f"deliveries_of_other_tenants={len(foreign)}{ids(foreign)}")
    imported_slots = {row[0] for row in db.execute(
        "SELECT slot_id FROM event_log WHERE tenant_slug=? AND event='legacy_slot_imported'", (tenant,))}
    imported_at, _ = last_import(db, tenant)

    def flag(label: str, found: list) -> None:
        if found:
            problems.append(f"{label}={len(found)}{ids(found)}")

    flag("not_import_key", [row[0] for row in own if not is_imported_delivery_key(row[4])])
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
    placeholders = ",".join("?" * len(FACTORY_EVENTS))
    events = db.execute(f"SELECT count(*) FROM event_log WHERE event IN ({placeholders}) OR delivery_id IS NOT NULL",
                        FACTORY_EVENTS).fetchone()[0]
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
        problems.append(f"not_legacy_owner={len(owner_bad)}{ids(owner_bad)}")
    if publisher_bad:
        problems.append(f"not_dry={len(publisher_bad)}{ids(publisher_bad)}")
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
        problems.append(f"approval_not_import={len(bad)}{ids(bad)}")
    approved = [row[0] for row in db.execute(
        "SELECT id FROM slot WHERE tenant_slug=? AND (approved_version IS NOT NULL OR approved_hash IS NOT NULL)",
        (tenant,))]
    if approved:
        problems.append(f"slots_with_live_approval={len(approved)}{ids(approved)}")
    return Result(3, name, not problems, "; ".join(problems) or f"import_audit_rows={len(rows)}")


def check_postiz(counts: str | None) -> Result:
    name = "Postiz holds nothing"
    if counts is None:
        return Result(4, name, None, "--postiz-counts not given")
    parts = counts.strip().split("|")
    shape = "|".join(part if part.isdigit() else "?" for part in parts)
    if counts.strip() == EXPECTED_POSTIZ_COUNTS:
        return Result(4, name, True, f"orgs|integrations|posts={shape}")
    return Result(4, name, False, f"orgs|integrations|posts={shape} expected={EXPECTED_POSTIZ_COUNTS}")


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
           now: datetime | None = None) -> list[Result]:
    now = now or datetime.now(timezone.utc)
    try:
        with closing(open_readonly(db_path)) as db:
            checks = (lambda: check_no_factory_sends(db, tenant), lambda: check_channels(db, tenant),
                      lambda: check_approvals(db, tenant), lambda: check_postiz(postiz_counts),
                      lambda: check_fresh(db, tenant, max_age_hours, now))
            results = []
            for number, check in enumerate(checks, 1):
                try:
                    results.append(check())
                except sqlite3.Error as exc:  # an unreadable table must read as a failure, never as a pass
                    results.append(Result(number, "check could not run", False, type(exc).__name__))
            return results
    except sqlite3.Error as exc:
        return [Result(0, "database opens read-only", False, type(exc).__name__)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="shadow database (opened read-only)")
    parser.add_argument("--tenant", default="yourhelp")
    parser.add_argument("--postiz-counts", help='"<orgs>|<integrations>|<posts>" from psql in the shadow Postiz')
    parser.add_argument("--max-age-hours", type=float, default=30, help="newest import must be younger (default 30)")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print("FAIL 0 database opens read-only: no such file")
        return 1
    results = verify(args.db, tenant=args.tenant, postiz_counts=args.postiz_counts, max_age_hours=args.max_age_hours)
    for result in results:
        print(result.line())
    return 0 if all(result.ok is not False for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
