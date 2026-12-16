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
ATTEMPT = "INSERT INTO attempt VALUES('yourhelp','s','c','a1','pp1','send','sent','t','t')"
COUNTS = ("--postiz-counts", "1|0|0")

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
    with verify_module.snapshot_connection(db) as conn:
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


def cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60,
                          env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})


def snapshot_of(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


def test_clean_import_passes_every_check(db):
    results = run(db, postiz_counts="1|0|0")
    assert [r.ok for r in results] == [True] * 5, [r.line() for r in results]
    assert results[0].detail == "deliveries=2 slots=3"
    assert results[1].detail == "channels=3"
    assert results[2].detail == "import_audit_rows=0"


def test_the_library_skips_check_4_without_counts_and_the_exit_code_is_never_0(db):
    results = run(db)
    assert [r.ok for r in results] == [True, True, True, None, True]
    assert results[3].line().startswith("SKIP 4 ")
    assert verify_module.exit_code(results) == 2
    assert verify_module.exit_code(run(db, postiz_counts="1|0|0")) == 0


def test_verify_never_writes_the_database(db):
    before = snapshot_of(db.parent)
    run(db, postiz_counts="1|0|0")
    assert snapshot_of(db.parent) == before  # no byte changed, no WAL, shm or journal sidecar appeared


def unflushed_wal(db: Path, directory: Path, *statements: str) -> Path:
    """A database as a stopped writer leaves it: the statements live in `<db>-wal`, there is no `-shm`."""
    live = directory / "live.sqlite3"
    shutil.copyfile(db, live)
    writer = sqlite3.connect(live)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        for statement in statements:
            writer.execute(statement)
        writer.commit()
        real = directory / "real"
        real.mkdir()
        shutil.copyfile(live, real / "shadow.sqlite3")
        shutil.copyfile(live.with_name(live.name + "-wal"), real / "shadow.sqlite3-wal")
    finally:
        writer.close()
    return real / "shadow.sqlite3"


# M3: reading a WAL database in place created `<db>-shm` beside it, even with mode=ro. Verify now reads a copy.
def test_m3_a_database_with_a_wal_is_verified_without_a_new_file_or_a_changed_byte(db, tmp_path):
    real = unflushed_wal(db, tmp_path, ATTEMPT)
    assert sorted(snapshot_of(real.parent)) == ["shadow.sqlite3", "shadow.sqlite3-wal"]
    before = snapshot_of(real.parent)
    results = run(real, postiz_counts="1|0|0")
    assert "attempt_rows=1" in failed(results)[1]  # the WAL content is part of what is verified
    assert snapshot_of(real.parent) == before


# H1: through a symlink the WAL beside the target was ignored and the database read as clean.
def test_h1_a_symlink_to_a_database_with_a_wal_reads_the_wal_of_the_target(db, tmp_path):
    real = unflushed_wal(db, tmp_path, ATTEMPT)
    alias_dir = tmp_path / "alias"
    alias_dir.mkdir()
    alias = alias_dir / "shadow.sqlite3"
    alias.symlink_to(real)
    assert "attempt_rows=1" in failed(run(real, postiz_counts="1|0|0"))[1]
    assert "attempt_rows=1" in failed(run(alias, postiz_counts="1|0|0"))[1]
    done = cli("--db", alias, *COUNTS, "--max-age-hours", "100000")
    assert done.returncode == 1 and "FAIL 1 " in done.stdout
    assert list(alias_dir.iterdir()) == [alias]


FACTORY_SEND_TRACES = {
    "delivery made by the factory": "UPDATE delivery SET delivery_key='yourhelp:' || id",
    "delivery in a factory state": "UPDATE delivery SET state='accepted' WHERE rowid=1",
    "delivery with a Postiz stage": "UPDATE delivery SET external_ids=json_set(external_ids,'$.stage','promoting')",
    "delivery created after the import": "UPDATE delivery SET created_at='2099-01-01T00:00:00+00:00' WHERE rowid=1",
    "delivery whose slot was never imported": "DELETE FROM event_log WHERE event='legacy_slot_imported' AND slot_id="
                                              "(SELECT slot_id FROM delivery WHERE rowid=1)",
    "attempt row": ATTEMPT,
    "guard event": ("INSERT INTO guard_event(id,ts,tenant_slug,postiz_org_id,postiz_post_id,path,step,attempt_id,"
                    "verdict,reasons) VALUES('g1','t',NULL,'org','pp','ui','send','a1','deny','[]')"),
    "postiz_post row": "INSERT INTO postiz_post VALUES('pp1','yourhelp','s','c','t')",
    "publisher bucket": "INSERT INTO publisher_bucket VALUES('yourhelp:fb','yourhelp',1.0,'t')",
    "scheduler event": "INSERT INTO event_log VALUES('e1','yourhelp',NULL,NULL,'t','submitting','{}')",
    "event with a delivery": ("INSERT INTO event_log VALUES('e2','yourhelp',NULL,"
                              "(SELECT id FROM delivery WHERE rowid=1),'t','custom','{}')"),
    "missed slot": "UPDATE slot SET missed=1 WHERE rowid=1",
    "delivery of another tenant": "UPDATE delivery SET tenant_slug='other' WHERE rowid=1",
    # M2: the import prefix alone is no proof of origin
    "state unknown with a made-up import key": ("UPDATE delivery SET state='unknown', "
                                                "delivery_key='!legacy:not-an-import-key' WHERE rowid=1"),
    "key of another channel": ("UPDATE delivery SET delivery_key='!legacy:yourhelp:' || slot_id || ':yourhelp-ig' "
                               "WHERE rowid=1"),
    "key of another tenant": ("UPDATE delivery SET delivery_key='!legacy:other:' || slot_id || ':' || channel_id "
                              "WHERE rowid=1"),
    "key of another slot": "UPDATE delivery SET delivery_key='!legacy:yourhelp:x:' || channel_id WHERE rowid=1",
    "channel that does not exist": ("UPDATE delivery SET channel_id='ghost', "
                                    "delivery_key='!legacy:yourhelp:' || slot_id || ':ghost' WHERE rowid=1"),
    "accepted with a made-up import key": ("UPDATE delivery SET state='accepted', "
                                           "delivery_key='!legacy:not-an-import-key' WHERE rowid=1"),
    "submitting with a made-up import key": ("UPDATE delivery SET state='submitting', "
                                             "delivery_key='!legacy:not-an-import-key' WHERE rowid=1"),
    # L1: any guard_* event, with or without a delivery, of any tenant
    "guard event row without a delivery": ("INSERT INTO event_log VALUES('g0','yourhelp',NULL,NULL,'t',"
                                           "'guard_attempt_expired','{}')"),
    "guard event row of another tenant": "INSERT INTO event_log VALUES('g2','other',NULL,NULL,'t','guard_anything','{}')",
}


@pytest.mark.parametrize("trace", sorted(FACTORY_SEND_TRACES))
def test_check_1_fails_on_any_trace_of_the_factory_scheduler(db, trace):
    mutate(db, FACTORY_SEND_TRACES[trace])
    results = run(db, postiz_counts="1|0|0")
    assert 1 in failed(results), (trace, [r.line() for r in results])
    assert all(r.ok for r in results if r.number != 1), [r.line() for r in results]


@pytest.mark.parametrize("state", ["accepted", "failed", "deferred", "submitting"])
def test_m2_a_state_the_importer_never_writes_fails_even_with_the_exact_import_key(db, state):
    due = ", next_attempt_at='2099-01-01T00:00:00+00:00'" if state == "deferred" else ""
    mutate(db, f"UPDATE delivery SET state='{state}'{due} WHERE rowid=1")
    assert "state_not_from_import=1" in failed(run(db, postiz_counts="1|0|0"))[1]


def test_m2_unknown_is_a_state_the_importer_writes_for_a_container_only_receipt_and_passes(db):
    mutate(db, "UPDATE delivery SET state='unknown' WHERE rowid=1")
    assert all(r.ok for r in run(db, postiz_counts="1|0|0"))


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


def test_check_2_counts_the_channels_and_neither_names_them_nor_shows_their_config(db):
    mutate(db, "UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-fb'")
    detail = failed(run(db))[2]
    assert detail == "not_legacy_owner=1" and "yourhelp-fb" not in detail and "dry-yourhelp" not in detail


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


# L3: the raw value is never echoed; only well-formed small counts are.
def test_l3_check_4_prints_counts_for_a_well_formed_value_and_malformed_for_anything_else(db):
    assert failed(run(db, postiz_counts="1|3|2"))[4] == "orgs|integrations|posts=1|3|2 expected=1|0|0"
    for counts in ("1|secret|0", "1|2025550142|0", "", "1|0", "1|0|0|0", "1|-1|0", "1|0|0;DROP", "+1|0|0"):
        detail = failed(run(db, postiz_counts=counts))[4]
        assert detail == "orgs|integrations|posts=malformed expected=1|0|0", counts


def test_l3_a_malformed_postiz_counts_value_is_not_echoed_by_the_cli(db):
    for counts, fragment in (("1|2025550142|0", "2025550142"), ("1|secret-name|0", "secret-name"),
                             ("a@b.test", "a@b.test")):
        out = cli("--db", db, "--postiz-counts", counts, "--max-age-hours", "100000")
        assert out.returncode == 1 and "FAIL 4 Postiz holds nothing: orgs|integrations|posts=malformed" in out.stdout
        assert fragment not in out.stdout + out.stderr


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
    assert failed(verify_module.verify(tmp_path / "absent.sqlite3"))[0] == "FileNotFoundError"
    junk = tmp_path / "junk.sqlite3"
    junk.write_bytes(b"not a database" * 100)
    unreadable = failed(verify_module.verify(junk))
    assert unreadable == {1: "DatabaseError", 2: "DatabaseError", 3: "DatabaseError", 5: "DatabaseError"}


def test_cli_exit_codes_and_one_line_per_check(db):
    ok = cli("--db", db, *COUNTS, "--max-age-hours", "100000")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert [line.split()[0] for line in ok.stdout.splitlines()] == ["PASS"] * 5
    bad = cli("--db", db, "--postiz-counts", "1|0|2", "--max-age-hours", "100000")
    assert bad.returncode == 1
    assert [line.split()[:2] for line in bad.stdout.splitlines() if line.startswith("FAIL")] == [["FAIL", "4"]]
    stale = cli("--db", db, *COUNTS, "--max-age-hours", "0.0001")
    assert stale.returncode == 1 and "FAIL 5 " in stale.stdout
    assert cli("--db", db.with_name("absent.sqlite3"), *COUNTS).returncode == 1


# H2: no Postiz counts, no success.
def test_h2_without_postiz_counts_the_cli_exits_non_zero_and_prints_no_pass(db):
    missing = cli("--db", db, "--max-age-hours", "100000")
    assert missing.returncode != 0 and "PASS" not in missing.stdout
    assert "--postiz-counts" in missing.stderr and "--skip-postiz" in missing.stderr
    both = cli("--db", db, *COUNTS, "--skip-postiz")
    assert both.returncode != 0 and "PASS" not in both.stdout


def test_h2_skip_postiz_prints_skip_and_exits_2_never_0(db):
    skipped = cli("--db", db, "--skip-postiz", "--max-age-hours", "100000")
    assert skipped.returncode == 2, skipped.stdout + skipped.stderr
    assert [line.split()[:2] for line in skipped.stdout.splitlines()] == [
        ["PASS", "1"], ["PASS", "2"], ["PASS", "3"], ["SKIP", "4"], ["PASS", "5"]]
    mutate(db, ATTEMPT)
    assert cli("--db", db, "--skip-postiz", "--max-age-hours", "100000").returncode == 1  # a failure outranks a skip


def all_ids(db: Path) -> set[str]:
    with verify_module.snapshot_connection(db) as conn:
        return {str(row[0]) for table in ("delivery", "slot", "channel", "event_log")
                for row in conn.execute(f"SELECT id FROM {table}")}  # noqa: S608 - fixed names


# L2: counts only, never an id or a name.
def test_l2_output_holds_counts_only_no_ids_names_urls_captions_or_config(db):
    mutate(db, "UPDATE delivery SET state='accepted' WHERE rowid=1",
           "UPDATE channel SET id='https://example.test/private', active_publisher='factory' WHERE id='yourhelp-fb'",
           "UPDATE channel SET config=json_set(config,'$.publisher','postiz') WHERE id='yourhelp-ig'",
           "INSERT INTO approval VALUES('a-secret-id','yourhelp',(SELECT id FROM slot LIMIT 1),1,'h','x','bot','n','t')",
           "UPDATE slot SET missed=1 WHERE rowid=1")
    out = cli("--db", db, "--postiz-counts", "1|9|9", "--max-age-hours", "100000")
    assert out.returncode == 1
    assert all(f"FAIL {number} " in out.stdout for number in (1, 2, 3, 4)), out.stdout
    text = out.stdout + out.stderr
    for secret in (CAPTION, "secret-host", "post-p1", "dry-yourhelp", "https://", "example.test", "a-secret-id", "["):
        assert secret not in text
    for identifier in all_ids(db):
        assert identifier not in text, identifier
    assert "not_legacy_owner=1" in text and "missed_slots=1" in text and "approval_not_import=1" in text


# M1: a refresh must not wipe the evidence of earlier sends.
def test_m1_the_refresh_keeps_a_shadow_db_that_shows_sends_and_swaps_a_clean_one(tmp_path):
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    snapshot = write_snapshot(tmp_path / "snapshot")
    first = run_refresh(tmp_path, snapshot, out_db)
    assert first.returncode == 0, first.stderr

    clean = run_refresh(tmp_path, snapshot, out_db)  # a clean old DB passes the pre-swap check
    assert clean.returncode == 0, clean.stderr

    mutate(out_db, ATTEMPT)
    evidence = out_db.read_bytes()
    refused = run_refresh(tmp_path, snapshot, out_db)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "attempt_rows=1" in refused.stderr and "keeping it as evidence" in refused.stderr
    assert "applied importer" not in refused.stdout  # it stopped before importing
    assert out_db.read_bytes() == evidence
    assert sorted(path.name for path in out_db.parent.iterdir()) == ["shadow.sqlite3", "shadow.sqlite3.refresh.lock"]  # no scratch left; the refresh lock stays

    out_db.write_bytes(b"not a database" * 100)  # a DB that cannot be verified is not replaced either
    junk = out_db.read_bytes()
    unreadable = run_refresh(tmp_path, snapshot, out_db)
    assert unreadable.returncode == 1 and "keeping it as evidence" in unreadable.stderr
    assert out_db.read_bytes() == junk


def test_m1_a_stalled_refresh_stays_repairable_the_old_db_may_be_arbitrarily_old(tmp_path):
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    snapshot = write_snapshot(tmp_path / "snapshot")
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0
    # The import ran days ago (after the receipts, which are from 2026-12-10T10:03Z): check 5 would fail at 30 hours.
    mutate(out_db, "UPDATE event_log SET at='2026-12-10T12:00:00+00:00' WHERE event='legacy_import_run'")
    assert 5 in failed(verify_module.verify(out_db, postiz_counts="1|0|0"))
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0


def test_r2_the_refresh_verifies_the_new_db_before_the_swap(tmp_path):
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    snapshot = write_snapshot(tmp_path / "snapshot")
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0  # builds tmp_path/"repo" with copies of the scripts
    working = out_db.read_bytes()
    # The copy of the verify in the throwaway repo fails only on the fresh scratch DB (any path but the shadow path).
    copy = tmp_path / "repo/scripts/shadow_yh_verify.py"
    copy.write_text('import sys as _s\n'
                    f'if "--sends-only" in _s.argv and _s.argv[_s.argv.index("--db") + 1] != {str(out_db)!r}:\n'
                    '    print("FAIL 1 deliveries come from the import only: attempt_rows=1"); _s.exit(1)\n'
                    + copy.read_text())
    refused = run_refresh(tmp_path, snapshot, out_db)
    assert refused.returncode == 1 and "freshly imported shadow DB fails" in refused.stderr, refused.stderr
    assert out_db.read_bytes() == working


def test_r2_a_clean_db_without_a_run_record_or_with_a_future_receipt_does_not_lock_the_refresh_out(tmp_path):
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    snapshot = write_snapshot(tmp_path / "snapshot")
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0
    # Built by the importer before it recorded its run (7c38707), and a receipt dated a day after the import.
    mutate(out_db, "DELETE FROM event_log WHERE event='legacy_import_run'",
           "UPDATE delivery SET created_at='2099-01-01T00:00:00+00:00' WHERE rowid=(SELECT min(rowid) FROM delivery)")
    assert cli("--db", str(out_db), "--sends-only").returncode == 0
    full = cli("--db", str(out_db), "--postiz-counts", "1|0|0")
    assert full.returncode == 1 and "import_time_unknown" in full.stdout  # the full check still reports it
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0
    assert run_refresh(tmp_path, snapshot, out_db).returncode == 0

