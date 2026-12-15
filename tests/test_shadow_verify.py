"""scripts/shadow_yh_verify.py on a database built by the real refresh script from synthetic snapshots (B4)."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from test_importers import run_refresh, write_json, write_journal

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/shadow_yh_verify.py"
CAPTION = "SECRET-CAPTION-text"
URL = "https://secret-host.test/photo"

spec = importlib.util.spec_from_file_location("shadow_yh_verify", SCRIPT)
verify_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify_module)


def write_snapshot(directory: Path) -> Path:
    """Two published posts and one planned post far in the future (YourHelp is approval auto: no audit row)."""
    directory.mkdir(parents=True)
    rows = [{"id": legacy_id, "kind": "photos", "channels": ["fb"], "at": "2026-12-10T12:00",
             "urls": [f"{URL}/{legacy_id}.jpg"], "caption": CAPTION} for legacy_id in ("p1", "p2")]
    rows.append({"id": "plan1", "kind": "photos", "channels": ["fb", "ig"], "at": "2099-01-01T12:00",
                 "urls": [f"{URL}/plan1.jpg"], "caption": CAPTION})
    write_json(directory / "slots.json", rows)
    receipts = {legacy_id: {"fb": {"post_id": f"post-{legacy_id}", "url": f"{URL}/{legacy_id}"}}
                for legacy_id in ("p1", "p2")}
    write_json(directory / "slots-state.json", {
        legacy_id: {"status": "posted", "ts": "2026-12-10T12:03:00+02:00", "result": result}
        for legacy_id, result in receipts.items()})
    write_journal(directory / "posted.jsonl", [
        {"id": legacy_id, "ts": "2026-12-10T12:03+02:00", "result": result} for legacy_id, result in receipts.items()])
    return directory


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("shadow")
    out_db = root / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    done = run_refresh(root, write_snapshot(root / "snapshot"), out_db)
    assert done.returncode == 0, done.stderr
    return out_db


@pytest.fixture
def db(built, tmp_path):
    copy = tmp_path / "shadow.sqlite3"
    shutil.copy2(built, copy)
    return copy


def import_time(db: Path) -> datetime:
    with closing(verify_module.open_readonly(db)) as conn:
        return datetime.fromisoformat(conn.execute(
            "SELECT at FROM event_log WHERE event='legacy_import_run'").fetchone()[0])


def run(db: Path, **kwargs):
    if "now" not in kwargs:
        kwargs["now"] = import_time(db) + timedelta(hours=1)
    return verify_module.verify(db, **kwargs)


def mutate(db: Path, *statements: str) -> None:
    with closing(sqlite3.connect(db)) as conn:  # raw connection: foreign keys off, so a test can plant any row
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def failed(results) -> dict[int, str]:
    return {result.number: result.detail for result in results if result.ok is False}


def test_clean_import_passes_every_check(db):
    results = run(db, postiz_counts="1|0|0")
    assert [r.ok for r in results] == [True] * 5, [r.line() for r in results]
    assert results[0].detail == "deliveries=2 slots=3"
    assert results[1].detail == "channels=3"
    assert results[2].detail == "import_audit_rows=0"


def test_postiz_counts_are_optional_and_skipped_when_absent(db):
    results = run(db)
    assert [r.ok for r in results] == [True, True, True, None, True]
    assert results[3].line().startswith("SKIP 4 ")


def test_verify_never_writes_the_database(db):
    before, names = db.read_bytes(), sorted(path.name for path in db.parent.iterdir())
    run(db, postiz_counts="1|0|0")
    assert db.read_bytes() == before
    assert sorted(path.name for path in db.parent.iterdir()) == names  # no WAL or journal sidecar appears


FACTORY_SEND_TRACES = {
    "delivery made by the factory": "UPDATE delivery SET delivery_key='yourhelp:' || id",
    "delivery in a factory state": "UPDATE delivery SET state='accepted' WHERE rowid=1",
    "delivery with a Postiz stage": "UPDATE delivery SET external_ids=json_set(external_ids,'$.stage','promoting')",
    "delivery created after the import": "UPDATE delivery SET created_at='2099-01-01T00:00:00+00:00' WHERE rowid=1",
    "delivery whose slot was never imported": "DELETE FROM event_log WHERE event='legacy_slot_imported' AND slot_id="
                                              "(SELECT slot_id FROM delivery WHERE rowid=1)",
    "attempt row": "INSERT INTO attempt VALUES('yourhelp','s','c','a1','pp1','send','sent','t','t')",
    "guard event": ("INSERT INTO guard_event(id,ts,tenant_slug,postiz_org_id,postiz_post_id,path,step,attempt_id,"
                    "verdict,reasons) VALUES('g1','t',NULL,'org','pp','ui','send','a1','deny','[]')"),
    "postiz_post row": "INSERT INTO postiz_post VALUES('pp1','yourhelp','s','c','t')",
    "publisher bucket": "INSERT INTO publisher_bucket VALUES('yourhelp:fb','yourhelp',1.0,'t')",
    "scheduler event": "INSERT INTO event_log VALUES('e1','yourhelp',NULL,NULL,'t','submitting','{}')",
    "event with a delivery": ("INSERT INTO event_log VALUES('e2','yourhelp',NULL,"
                              "(SELECT id FROM delivery WHERE rowid=1),'t','custom','{}')"),
    "missed slot": "UPDATE slot SET missed=1 WHERE rowid=1",
    "delivery of another tenant": "UPDATE delivery SET tenant_slug='other' WHERE rowid=1",
}


@pytest.mark.parametrize("trace", sorted(FACTORY_SEND_TRACES))
def test_check_1_fails_on_any_trace_of_the_factory_scheduler(db, trace):
    mutate(db, FACTORY_SEND_TRACES[trace])
    results = run(db, postiz_counts="1|0|0")
    assert 1 in failed(results), (trace, [r.line() for r in results])
    assert all(r.ok for r in results if r.number != 1), [r.line() for r in results]


def test_check_1_needs_a_recorded_import_time(db):
    now = import_time(db) + timedelta(hours=1)
    mutate(db, "DELETE FROM event_log WHERE event='legacy_import_run'")
    assert "import_time_unknown" in failed(run(db, now=now))[1]


def test_check_1_survives_a_missing_optional_table(db):
    mutate(db, "DROP TABLE publisher_bucket")
    assert all(r.ok for r in run(db, postiz_counts="1|0|0"))


@pytest.mark.parametrize("statement", [
    "UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-fb'",
    "UPDATE channel SET config=json_set(config,'$.publisher','postiz') WHERE id='yourhelp-ig'",
    "UPDATE channel SET config=json_remove(config,'$.publisher') WHERE id='yourhelp-ig'",
    "INSERT INTO event_log VALUES('e1','yourhelp',NULL,NULL,'t','active_publisher_changed','{}')",
    "DELETE FROM channel",
])
def test_check_2_fails_on_a_factory_owned_or_live_channel(db, statement):
    mutate(db, "PRAGMA foreign_keys=OFF", statement)
    results = run(db, postiz_counts="1|0|0")
    assert 2 in failed(results), [r.line() for r in results]


def test_check_2_names_the_channel_and_not_its_config(db):
    mutate(db, "UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-fb'")
    detail = failed(run(db))[2]
    assert "not_legacy_owner=1[yourhelp-fb]" in detail and "dry-yourhelp" not in detail


@pytest.mark.parametrize("statement", [
    "INSERT INTO approval VALUES('a1','yourhelp',(SELECT id FROM slot LIMIT 1),1,'h','tg:1','admin','n1','t')",
    "INSERT INTO approval VALUES('a1','yourhelp',(SELECT id FROM slot LIMIT 1),1,'h','x','bot','n1','t')",
    "UPDATE slot SET approved_version=1, approved_hash='h' WHERE rowid=1",
])
def test_check_3_fails_on_an_approval_that_is_not_import_audit(db, statement):
    mutate(db, statement)
    results = run(db, postiz_counts="1|0|0")
    assert 3 in failed(results), [r.line() for r in results]


def test_check_3_allows_import_audit_rows(db):
    mutate(db, "INSERT INTO approval VALUES('a1','yourhelp',(SELECT id FROM slot LIMIT 1),1,'h','import:yourhelp',"
               "'import',NULL,'t')")
    assert run(db)[2].ok and run(db)[2].detail == "import_audit_rows=1"


@pytest.mark.parametrize("counts", ["1|1|0", "1|0|1", "0|0|0", "2|0|0", "1|0", "1|0|0|0", "", "1|0|x", "10|0|0"])
def test_check_4_fails_unless_postiz_counts_are_exactly_one_org_and_nothing_else(db, counts):
    assert 4 in failed(run(db, postiz_counts=counts))


@pytest.mark.parametrize("counts", ["1|0|0", "1|0|0\n", " 1|0|0 "])
def test_check_4_accepts_the_psql_output_with_whitespace(db, counts):
    assert run(db, postiz_counts=counts)[3].ok is True


def test_check_4_prints_the_shape_of_a_bad_string_not_its_content(db):
    assert failed(run(db, postiz_counts="1|secret|0"))[4] == "orgs|integrations|posts=1|?|0 expected=1|0|0"


def test_check_5_fails_on_a_stalled_refresh_and_honours_the_bound(db):
    at = import_time(db)
    assert run(db, now=at + timedelta(hours=29))[4].ok is True
    stale = run(db, now=at + timedelta(hours=31))
    assert 5 in failed(stale) and "age_hours=31.0 max=30" in stale[4].detail
    assert run(db, now=at + timedelta(hours=31), max_age_hours=48)[4].ok is True
    assert 5 in failed(run(db, now=at + timedelta(hours=7), max_age_hours=6))


def test_check_5_fails_without_an_import_record_and_for_a_future_one(db):
    at = import_time(db)
    assert 5 in failed(run(db, now=at - timedelta(hours=2)))
    mutate(db, "DELETE FROM event_log WHERE event='legacy_import_run'")
    assert "no readable legacy_import_run event" in failed(run(db, now=at))[5]


def test_the_newest_of_several_import_records_counts(db):
    at = import_time(db)
    mutate(db, "UPDATE event_log SET at='2020-01-01T00:00:00+00:00' WHERE event='legacy_import_run'",
           f"INSERT INTO event_log VALUES('e9','yourhelp',NULL,NULL,'{at.isoformat()}','legacy_import_run','{{}}')")
    assert run(db, now=at + timedelta(hours=1))[4].ok is True


def test_a_missing_or_foreign_database_fails_closed(tmp_path):
    assert failed(verify_module.verify(tmp_path / "absent.sqlite3"))[0] == "OperationalError"
    junk = tmp_path / "junk.sqlite3"
    junk.write_bytes(b"not a database" * 100)
    unreadable = failed(verify_module.verify(junk))
    assert unreadable == {1: "DatabaseError", 2: "DatabaseError", 3: "DatabaseError", 5: "DatabaseError"}


def cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60,
                          env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})


def test_cli_exit_codes_and_one_line_per_check(db):
    ok = cli("--db", db, "--postiz-counts", "1|0|0", "--max-age-hours", "100000")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert [line.split()[0] for line in ok.stdout.splitlines()] == ["PASS"] * 5
    bad = cli("--db", db, "--postiz-counts", "1|0|2", "--max-age-hours", "100000")
    assert bad.returncode == 1
    assert [line.split()[:2] for line in bad.stdout.splitlines() if line.startswith("FAIL")] == [["FAIL", "4"]]
    stale = cli("--db", db, "--postiz-counts", "1|0|0", "--max-age-hours", "0.0001")
    assert stale.returncode == 1 and "FAIL 5 " in stale.stdout
    assert cli("--db", db.with_name("absent.sqlite3")).returncode == 1


def test_output_holds_no_captions_urls_or_channel_config(db):
    mutate(db, "UPDATE delivery SET state='accepted' WHERE rowid=1",
           "UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-fb'")
    out = cli("--db", db, "--postiz-counts", "1|9|9", "--max-age-hours", "100000")
    assert out.returncode == 1 and "FAIL 1 " in out.stdout and "FAIL 2 " in out.stdout
    for secret in (CAPTION, "secret-host", "post-p1", "dry-yourhelp", "https://"):
        assert secret not in out.stdout + out.stderr
