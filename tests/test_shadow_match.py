from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
from typer.testing import CliRunner
import yaml

from content_factory.cli import app
from content_factory.config import load_tenant
from content_factory.importers.common import process_report
from content_factory.importers.yourhelp import KYIV, read_yourhelp
from content_factory.models import Slot
from content_factory import shabbat, shadow_evidence, shadow_match
from content_factory.importers import yourhelp
from content_factory.shadow_evidence import CAPTURE_EVENT, Capture, snapshot_digests
from content_factory.storage import Store, utc_text
from test_importers import make_tenant, write_journal, write_json


DAY = date(2026, 12, 10)
SECRET = "SYNTHETIC-CAPTION"
RUNNER = CliRunner()


def at(value):
    return datetime.fromisoformat(value)


def planned(legacy_id, *, when="2026-12-10T12:00", channels=("fb",), caption=SECRET):
    return {"id": legacy_id, "at": when, "kind": "photos", "channels": list(channels), "caption": caption,
            "urls": [f"https://media.example.test/{legacy_id}.jpg"]}


@pytest.fixture
def shadow(tmp_path):
    tenants = tmp_path / "tenants"
    make_tenant(tenants, "yourhelp", "yourhelp")
    config = tenants / "yourhelp/tenant.yaml"
    data = yaml.safe_load(config.read_text())
    data.update(timezone="Europe/Kyiv", approval={"mode": "auto"},
                shabbat_locations=[{"name": "kyiv", "lat": 50.4501, "lon": 30.5234, "tz": "Europe/Kyiv"}])
    data["schedule"].update(min_gap_minutes=0, hours=["00:00", "24:00"],
                            daily_caps={"post": 10, "reel": 10, "story": 10})
    config.write_text(yaml.safe_dump(data))
    return config, tmp_path / "shadow.sqlite3", tmp_path / "slots.json"


def snapshot(shadow, rows=(), *, state=None, journal=()):
    _, _, plan = shadow
    write_json(plan, list(rows))
    write_json(plan.with_name("slots-state.json"), state or {})
    write_journal(plan.with_name("posted.jsonl"), journal)
    if not journal:
        plan.with_name("posted.jsonl").write_text("\n")


def bind_capture(shadow, started_at="2026-12-11T04:00:00Z"):
    _, db, plan = shadow
    with Store(db) as store:
        with store.db:
            store.db.execute("DELETE FROM event_log WHERE event=?", (CAPTURE_EVENT,))
        Capture(started_at, str(plan.parent), snapshot_digests(plan)).bind(store.db)


def build_factory(shadow, *, now="2026-12-09T12:00+00:00", captured_at="2026-12-11T04:00:00Z"):
    config, db, plan = shadow
    tenant = load_tenant(config)
    with Store(db) as store:
        store.migrate()
        store.register(tenant)
        process_report(tenant, "yourhelp", read_yourhelp(plan, now=at(now), for_match=captured_at is not None),
                       store=store)
        slots = store.slots("yourhelp")
    if captured_at is not None:
        bind_capture(shadow, captured_at)
    return slots


def invoke(shadow, day=DAY, *options):
    config, db, _ = shadow
    return RUNNER.invoke(app, ["--db", str(db), "--tenants-root", str(config.parents[1]),
                               "shadow", "match", "--tenant", "yourhelp", "--day", str(day), *options])


def run(shadow, day=DAY, *, state=None, source=None):
    options = []
    if state is not None:
        options += ["--state", str(state)]
    if source is not None:
        options += ["--source", str(source)]
    result = invoke(shadow, day, *options)
    assert result.exit_code == 0, (result.output, result.exception)
    rows = json.loads((state or shadow[1].with_suffix(".match.json")).read_text())
    report = next(row for row in rows if row["day"] == str(day))
    assert result.output == (f"match day={day} matched={str(report['matched']).lower()} "
                             f"streak={report['streak']} mismatches={len(report['mismatches'])}\n")
    assert SECRET not in json.dumps(rows)
    assert "media.example.test" not in json.dumps(rows)
    return report


def test_matches_state_and_journal_receipts_per_channel_and_pending_plan(shadow):
    row = planned("published", channels=("fb", "ig"))
    snapshot(shadow, [row, planned("pending", when="2026-12-10T14:00")],
             state={"published": {"status": "posted", "ts": "2026-12-10T12:01+02:00",
                                  "result": {"fb": {"post_id": "from-state"}}}},
             journal=[{"id": "published", "ts": "2026-12-10T12:06+02:00",
                       "result": {"ig": {"media_id": "from-journal"}}}])
    db = shadow[1]
    build_factory(shadow)
    before = db.read_bytes()
    report = run(shadow)
    assert [(c["channel_id"], c["legacy_id"]) for c in report.pop("compared")] == [
        ("yourhelp-fb", "published"), ("yourhelp-fb", "pending"), ("yourhelp-ig", "published")]
    assert report == {"day": str(DAY), "matched": True, "streak": 1, "mismatches": [],
                      "captured_at": "2026-12-11T04:00:00Z", "evidence_version": 3,
                      "baseline_sha256": shabbat.fingerprint(shabbat.baseline())}
    assert db.read_bytes() == before
    assert not db.with_name(db.name + "-wal").exists()
    assert not db.with_name(db.name + "-shm").exists()


@pytest.mark.parametrize(("change", "reasons"), [
    ("missing", {"missing_factory_slot"}),
    ("extra", {"extra_factory_slot"}),
    ("channel", {"missing_factory_slot", "extra_factory_slot"}),
    ("time", {"time_mismatch"}),
    ("caption", {"text_mismatch"}),
    ("media", {"media_mismatch"}),
    ("time_and_caption", {"time_mismatch", "text_mismatch"}),
])
def test_mismatches_have_only_ids_and_reasons(shadow, change, reasons):
    snapshot(shadow, [planned("p1")])
    slot, = build_factory(shadow)
    with Store(shadow[1]) as store, store.db:
        if change == "missing":
            store.cancel("yourhelp", slot.id)
        if change == "extra":
            store.add_slot(slot.model_copy(update={"id": "extra"}))
        if change == "channel":
            store.db.execute("UPDATE slot_channel SET channel_id='yourhelp-ig' WHERE slot_id=?", (slot.id,))
        if change in {"time", "time_and_caption"}:
            store.db.execute("UPDATE slot SET at=? WHERE id=?",
                             (utc_text(slot.at + timedelta(minutes=5, seconds=1)), slot.id))
        if change in {"caption", "time_and_caption"}:
            store.db.execute("UPDATE slot SET caption='changed' WHERE id=?", (slot.id,))
        if change == "media":
            asset, = store.media(slot)
            store.update_asset(asset.model_copy(update={"source": "https://different.example.test/photo.jpg"}))
    result = run(shadow)
    assert not result["matched"] and result["streak"] == 0
    assert {row["reason"] for row in result["mismatches"]} == reasons
    for row in result["mismatches"]:
        assert row.keys() <= {"reason", "channel_id", "legacy_id", "factory_id"}
        assert row.get("legacy_id") in {"p1", None}
        assert row.get("factory_id") in {slot.id, "extra", None}


@pytest.mark.parametrize(("change", "reason"), [
    ("UPDATE slot_channel_content SET caption='changed'", "text_mismatch"),
    ("UPDATE slot_channel_asset SET position=position+5 WHERE position=0", "media_mismatch")],
    ids=["text", "media order"])
def test_a_channels_own_content_is_compared_on_that_channel_only(shadow, change, reason):
    urls = [f"https://media.example.test/{name}.jpg" for name in "ab"]
    config = yaml.safe_load(shadow[0].read_text())
    for channel in config["channels"]:
        channel["capabilities"].append("carousel")
    shadow[0].write_text(yaml.safe_dump(config))
    snapshot(shadow, [{**planned("p1", channels=("fb", "tgcamp")), "urls": urls, "tg_urls": urls[::-1],
                       "tg_caption": "Telegram words"}])
    slot, = build_factory(shadow)
    assert set(slot.channel_content) == {"yourhelp-tgcamp"} and run(shadow)["matched"]
    with Store(shadow[1]) as store, store.db:
        store.db.execute(change)
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-tgcamp", "reason": reason,
                                            "legacy_id": "p1", "factory_id": slot.id}]


@pytest.mark.parametrize("outcome", ["missed", "failed", "mixed"])
def test_a_telegram_slot_sent_by_the_factory_reads_as_a_missing_legacy_receipt(shadow, outcome):
    """After the handoff patched legacy leaves tgcamp to the factory, so its files never get that receipt."""
    ts, mixed = "2026-12-10T12:00+02:00", outcome == "mixed"
    state = {"status": "missed", "ts": "2026-12-10T15:01+02:00"}
    if outcome == "failed":  # another row of the same cron pass put the held one on disk
        state = {"status": "failed", "ts": ts, "result": {}, "errors": [], "delivery": {
            "channels": {"tgcamp": {"status": "exhausted", "attempts": 0}}}}
    if mixed:
        state = {"status": "posted", "ts": ts, "result": {"fb": {"post_id": "1_2"}}, "errors": [], "delivery": {
            "channels": {"fb": {"status": "confirmed", "attempts": 1}, "tgcamp": {"status": "exhausted", "attempts": 0}}}}
    snapshot(shadow, [planned("p1", channels=("fb", "tgcamp") if mixed else ("tgcamp",))], state={"p1": state},
             journal=[{"id": "p1", "ts": ts, "ch": "fb", "event": "confirmed", "result": {"fb": {"post_id": "1_2"}}}]
             if mixed else ())
    build_factory(shadow)
    report = run(shadow)
    assert not report["matched"] and report["streak"] == 0
    assert report["mismatches"] == [
        {"channel_id": "yourhelp-tgcamp", "reason": "missing_legacy_receipt", "legacy_id": "p1"}]
    assert [row["channel_id"] for row in report["compared"]] == (["yourhelp-fb"] if mixed else [])


def test_archived_channels_compare_their_own_receipt_times(shadow):
    row = planned("p1", channels=("fb", "ig"))
    snapshot(shadow, [row], journal=[
        {"id": "p1", "ts": "2026-12-10T12:00+02:00", "result": {"fb": {"post_id": "fb1"}}},
        {"id": "p1", "ts": "2026-12-10T12:06+02:00", "result": {"ig": {"media_id": "ig1"}}},
    ])
    slot, = build_factory(shadow)
    assert run(shadow)["matched"]
    with Store(shadow[1]) as store, store.db:
        store.db.execute("UPDATE delivery SET created_at=? WHERE channel_id='yourhelp-ig'",
                         (utc_text(slot.at),))
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-ig", "reason": "time_mismatch",
                                            "legacy_id": "p1", "factory_id": slot.id}]


def test_archive_receipts_use_their_own_kyiv_day(shadow):
    row = planned("p1", channels=("fb", "ig"))
    snapshot(shadow, [row], journal=[
        {"id": "p1", "ts": "2026-12-09T23:59+02:00", "result": {"fb": {"post_id": "fb1"}}},
        {"id": "p1", "ts": "2026-12-10T00:01+02:00", "result": {"ig": {"media_id": "ig1"}}},
    ])
    slot, = build_factory(shadow)
    assert run(shadow, DAY - timedelta(days=1))["matched"]
    assert run(shadow)["matched"]
    with Store(shadow[1]) as store, store.db:
        store.db.execute("UPDATE delivery SET created_at=? WHERE channel_id='yourhelp-ig'", (utc_text(slot.at),))
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-ig", "reason": "missing_factory_slot",
                                            "legacy_id": "p1"}]


def test_common_slot_time_cannot_hide_a_missing_archive_receipt(shadow):
    row = planned("p1", channels=("fb", "ig"))
    snapshot(shadow, [row], journal=[{"id": "p1", "ts": row["at"],
                                     "result": {"fb": {"post_id": "fb1"}, "ig": {"media_id": "ig1"}}}])
    slot, = build_factory(shadow)
    with Store(shadow[1]) as store, store.db:
        store.db.execute("DELETE FROM part WHERE delivery_id IN (SELECT id FROM delivery "
                         "WHERE channel_id='yourhelp-ig')")
        store.db.execute("DELETE FROM delivery WHERE channel_id='yourhelp-ig'")
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-ig", "reason": "missing_factory_receipt",
                                            "legacy_id": "p1", "factory_id": slot.id}]


def test_exact_matching_is_one_to_one_without_requiring_equal_ids(shadow):
    first = planned("expected-1", when="2026-12-10T12:00")
    snapshot(shadow, [first, first | {"id": "expected-2", "at": "2026-12-10T12:06"}])
    slots = build_factory(shadow)
    with Store(shadow[1]) as store:
        for slot in slots:
            store.cancel("yourhelp", slot.id)
        store.add_slot(slots[0].model_copy(update={"id": "a", "at": at("2026-12-10T11:55+02:00")}))
        store.add_slot(slots[0].model_copy(update={"id": "b", "at": at("2026-12-10T12:01+02:00")}))
    assert run(shadow)["matched"]
    with Store(shadow[1]) as store:
        store.cancel("yourhelp", "a")
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-fb", "legacy_id": "expected-2",
                                            "reason": "missing_factory_slot"}]


def test_policy_rejects_an_identical_post_during_shabbat(shadow):
    row = planned("p1", when="2026-12-12T12:00")
    snapshot(shadow, [row], journal=[{"id": "p1", "ts": row["at"], "result": {"fb": {"post_id": "fb1"}}}])
    build_factory(shadow, captured_at="2026-12-13T04:00:00Z")
    assert run(shadow, date(2026, 12, 12))["mismatches"] == [
        {"channel_id": "yourhelp-fb", "legacy_id": "p1", "reason": "policy:shabbat_window"}]


def test_a_saturday_evening_post_is_judged_by_the_places_of_the_platform_file(shadow):
    """2026-12-26: Shabbat ended in Kyiv at 15:09 UTC. Legacy posted at 15:08 and at 19:00."""
    inside, after = planned("inside", when="2026-12-26T17:08"), planned("after", when="2026-12-26T21:00")
    snapshot(shadow, [inside, after], journal=[
        {"id": row["id"], "ts": row["at"], "result": {"fb": {"post_id": row["id"]}}} for row in (inside, after)])
    build_factory(shadow, captured_at="2026-12-26T23:00:00Z")
    report = run(shadow, date(2026, 12, 26))
    assert report["mismatches"] == [
        {"channel_id": "yourhelp-fb", "legacy_id": "inside", "reason": "policy:shabbat_window"}]
    assert report["baseline_sha256"] == shabbat.fingerprint([shabbat.KYIV])


def test_a_baseline_replaced_during_the_comparison_records_nothing(shadow, places_file, monkeypatch):
    snapshot(shadow, [planned("p1")])
    build_factory(shadow)
    compare = shadow_match._compare_day

    def compare_and_move(*args):
        result = compare(*args)
        places_file.write(("madrid", 40.4168, -3.7038, "Europe/Madrid"))
        return result

    monkeypatch.setattr(shadow_match, "_compare_day", compare_and_move)
    result = invoke(shadow)
    assert result.exit_code == 1 and "baseline changed during the comparison" in result.output
    assert not shadow[1].with_suffix(".match.json").exists()


@pytest.mark.parametrize("cap", ["kind", "channel"])
def test_policy_checks_caps_in_legacy_publication_order(shadow, cap):
    config = shadow[0]
    data = yaml.safe_load(config.read_text())
    if cap == "kind":
        data["schedule"]["daily_caps"]["post"] = 1
    else:
        data["schedule"]["per_channel_caps"] = {"yourhelp-fb": 1}
    config.write_text(yaml.safe_dump(data))
    snapshot(shadow, [planned("later", when="2026-12-10T13:00"), planned("earlier")])
    build_factory(shadow)
    reason = "post" if cap == "kind" else "channel yourhelp-fb"
    assert run(shadow)["mismatches"] == [
        {"channel_id": "yourhelp-fb", "legacy_id": "later", "reason": f"policy:daily cap: {reason}"}]


def test_matches_only_the_kyiv_day_on_a_dst_transition(shadow):
    day = date(2026, 3, 29)
    snapshot(shadow, [planned("start", when="2026-03-29T00:00Z"),
                      planned("last", when="2026-03-29T23:59Z"),
                      planned("next", when="2026-03-30T00:00Z")])
    slots = build_factory(shadow, now="2026-03-28T00:00Z", captured_at="2026-03-30T04:00:00Z")
    with Store(shadow[1]) as store:
        for slot in slots[1:]:
            store.cancel("yourhelp", slot.id)
    assert run(shadow, day)["mismatches"] == [{"channel_id": "yourhelp-fb", "legacy_id": "last",
                                               "reason": "missing_factory_slot"}]


def test_streak_breaks_at_gaps_and_reruns_update_later_days(shadow, tmp_path):
    state = tmp_path / "custom.json"
    snapshot(shadow)
    build_factory(shadow)
    one, two, three, four = [DAY + timedelta(days=i) for i in range(4)]
    assert run(shadow, one, state=state)["streak"] == 1
    bind_capture(shadow, "2026-12-13T04:00:00Z")
    assert run(shadow, three, state=state)["streak"] == 1
    bind_capture(shadow, "2026-12-14T04:00:00Z")
    assert run(shadow, four, state=state)["streak"] == 2
    bind_capture(shadow, "2026-12-13T04:00:00Z")
    assert run(shadow, two, state=state)["streak"] == 2
    assert [row["streak"] for row in json.loads(state.read_text())] == [1, 2, 3, 4]
    with Store(shadow[1]) as store:
        store.add_slot(Slot(id="extra", tenant_slug="yourhelp", kind="post", channel_ids=["yourhelp-fb"],
                            at=datetime(2026, 12, 11, 12, tzinfo=timezone.utc)))
    assert run(shadow, two, state=state)["streak"] == 0
    assert [row["streak"] for row in json.loads(state.read_text())] == [1, 0, 1, 2]
    with Store(shadow[1]) as store:
        store.cancel("yourhelp", "extra")
    assert run(shadow, two, state=state)["streak"] == 2
    assert [row["streak"] for row in json.loads(state.read_text())] == [1, 2, 3, 4]
    assert not shadow[1].with_suffix(".match.json").exists()


def test_invalid_snapshot_or_missing_database_does_not_record_evidence(shadow):
    snapshot(shadow, [planned("p1")])
    db = shadow[1]
    result = invoke(shadow)
    assert result.exit_code == 1 and "cannot read the shadow database" in result.output
    assert not db.exists()
    build_factory(shadow)
    run(shadow)
    state = db.with_suffix(".match.json")
    before = state.read_bytes()
    write_journal(shadow[2].with_name("posted.jsonl"), ["malformed"])
    assert invoke(shadow).exit_code == 1
    assert state.read_bytes() == before
    bind_capture(shadow)
    result = invoke(shadow)
    assert result.exit_code == 1 and "unreadable or unsupported records" in result.output
    assert state.read_bytes() == before


def test_state_cannot_replace_the_snapshot(shadow):
    snapshot(shadow)
    build_factory(shadow)
    source = shadow[2]
    result = invoke(shadow, DAY, "--state", str(source))
    assert result.exit_code == 1 and "overlaps" in result.output
    assert json.loads(source.read_text()) == []


@pytest.mark.parametrize("filename", ["slots.json", "slots-state.json", "posted.jsonl"])
@pytest.mark.parametrize("change", ["missing", "empty", "different"])
def test_each_exact_input_is_required(shadow, filename, change):
    snapshot(shadow)
    build_factory(shadow)
    path = shadow[2].with_name(filename)
    if change == "missing":
        path.unlink()
    else:
        path.write_bytes(b"" if change == "empty" else path.read_bytes() + b"\n")
    assert invoke(shadow).exit_code == 1
    assert not shadow[1].with_suffix(".match.json").exists()


def test_copied_or_retouched_inputs_without_daily_capture_do_not_count(shadow):
    snapshot(shadow)
    build_factory(shadow, captured_at=None)
    for path in shadow[2].parent.glob("*.json*"):
        os.utime(path, None)
    result = invoke(shadow)
    assert result.exit_code == 1 and "no unique YourHelp daily capture evidence" in result.output
    assert not shadow[1].with_suffix(".match.json").exists()


def test_copied_snapshot_cannot_be_promoted_with_a_supplied_capture_time(shadow):
    config, db, source = shadow
    snapshot(shadow, [planned("p1")])
    record = subprocess.run([sys.executable, "-m", "content_factory.shadow_evidence", str(source.parent),
                             "2026-12-11T04:00:00Z"], capture_output=True, text=True)
    assert record.returncode != 0 and not record.stdout
    evidence_path = source.with_name("capture.json")
    evidence_path.write_text(json.dumps({"started_at": "2026-12-11T04:00:00Z", "media_root": str(source.parent),
                                         "digests": snapshot_digests(source)}))
    result = RUNNER.invoke(app, ["--db", str(db), "--tenants-root", str(config.parents[1]),
                                 "import", "yourhelp", "--tenant", "yourhelp", "--source", str(source),
                                 "--apply", "--shadow-capture", str(evidence_path)])
    assert result.exit_code == 2 and not db.exists()


def test_capture_does_not_issue_evidence_after_the_whole_read_budget(tmp_path, monkeypatch):
    readings = iter([0.0] * 7 + [shadow_evidence.CAPTURE_SECONDS + 1])
    monkeypatch.setattr(shadow_evidence, "monotonic", lambda: next(readings))
    with pytest.raises(TimeoutError, match="capture timed out"):
        shadow_evidence.capture_yourhelp(tmp_path, read_file=lambda name: b"synthetic",
                                       now=lambda: at("2026-12-11T04:00:00Z"))


def test_unstable_candidate_capture_version_cannot_support_a_day(shadow):
    snapshot(shadow)
    build_factory(shadow)
    with Store(shadow[1]) as store, store.db:
        store.db.execute("UPDATE event_log SET event='shadow_yourhelp_capture_v1' WHERE event=?", (CAPTURE_EVENT,))
    result = invoke(shadow)
    assert result.exit_code == 1 and "no unique YourHelp daily capture evidence" in result.output


def test_capture_must_follow_kyiv_midnight_and_cover_the_requested_day(shadow):
    snapshot(shadow)
    build_factory(shadow, captured_at="2026-12-10T21:59:59Z")
    today = datetime.now(KYIV).date()
    for day, error in ((DAY, "had not closed when"), (DAY - timedelta(days=4), "does not cover"),
                       (today, "has not closed"), (today + timedelta(days=2), "has not closed")):
        result = invoke(shadow, day)
        assert result.exit_code == 1 and error in result.output
    assert not shadow[1].with_suffix(".match.json").exists()
    bind_capture(shadow, "2026-12-10T22:00:00Z")
    assert run(shadow)["matched"]


def test_old_successes_cannot_lengthen_a_completed_empty_day_streak(shadow):
    snapshot(shadow, [planned("old", when="2026-12-01T12:00")], journal=[
        {"id": "old", "ts": "2026-12-01T12:00", "result": {"fb": {"post_id": "old"}}},
    ])
    build_factory(shadow)
    history = shadow[1].with_suffix(".match.json")
    history.write_text(json.dumps([{"day": "2026-12-09", "matched": True, "streak": 6, "mismatches": [],
                                    "captured_at": "2026-12-10T04:00:00Z"}]))
    assert run(shadow)["streak"] == 1
    assert json.loads(history.read_text())[0]["matched"] is False
    before = history.read_bytes()
    assert run(shadow)["matched"]
    assert history.read_bytes() == before


def test_orphan_receipts_are_mismatches_on_their_own_kyiv_days(shadow):
    snapshot(shadow, state={"orphan": {"status": "posted", "ts": "2026-12-10T22:01Z",
                                      "result": {"fb": {"post_id": "private"}}}},
             journal=[{"id": "orphan", "ts": "2026-12-10T21:59Z",
                       "result": {"ig": {"media_id": "private"}}}])
    assert build_factory(shadow, captured_at="2026-12-12T04:00:00Z") == []
    for day, channel in ((DAY, "ig"), (DAY + timedelta(days=1), "fb")):
        assert run(shadow, day)["mismatches"] == [
            {"channel_id": f"yourhelp-{channel}", "reason": "receipt_without_legacy_slot", "legacy_id": "orphan"}]


def test_orphan_posted_state_without_a_known_channel_is_still_a_mismatch(shadow):
    snapshot(shadow, state={"orphan": {"status": "posted", "ts": "2026-12-10T12:00+02:00"}})
    assert build_factory(shadow) == []
    assert run(shadow)["mismatches"] == [
        {"channel_id": "unknown", "reason": "attempt_without_legacy_slot", "legacy_id": "orphan"}]


def test_relocated_snapshot_preserves_exact_relative_media_references(shadow, tmp_path):
    snapshot(shadow, [planned("p1") | {"urls": ["folder/photo.jpg"]}])
    slot, = build_factory(shadow)
    relocated = tmp_path / "moved"
    relocated.mkdir()
    for path in tmp_path.glob("*.json*"):
        shutil.copyfile(path, relocated / path.name)
    assert run(shadow, source=relocated / "slots.json")["matched"]
    with Store(shadow[1]) as store:
        asset, = store.media(slot)
        store.update_asset(asset.model_copy(update={"source": str(tmp_path / "other" / "photo.jpg")}))
    assert run(shadow, source=relocated / "slots.json")["mismatches"][0]["reason"] == "media_mismatch"


@pytest.mark.parametrize(("status", "result", "bad_channels"), [
    ("posted", {"fb": {"post_id": "fb1"}, "ig": {"container": "pending"}}, {"yourhelp-ig"}),
    ("posted", {"fb": {"post_id": True}, "ig": {"media_id": {"invalid": 1}}}, {"yourhelp-fb", "yourhelp-ig"}),
    ("sending", {"fb": {"post_id": "fb1"}}, {"yourhelp-ig"}),
    ("posted", {}, {"yourhelp-fb", "yourhelp-ig"}),
    ("sending", {}, {"yourhelp-fb", "yourhelp-ig"}),
])
def test_attempt_requires_receipts_for_every_channel(shadow, status, result, bad_channels):
    row = planned("p1", channels=("fb", "ig"))
    snapshot(shadow, [row], state={"p1": {"status": status, "ts": row["at"], "result": result}})
    build_factory(shadow)
    report = run(shadow)
    assert not report["matched"]
    assert {row["channel_id"] for row in report["mismatches"]} == bad_channels


@pytest.mark.parametrize("change", ["state='unknown'", "external_ids='{}'"])
def test_factory_needs_a_confirmed_public_receipt(shadow, change):
    row = planned("p1")
    snapshot(shadow, [row], journal=[{"id": "p1", "ts": row["at"], "result": {"fb": {"post_id": "fb1"}}}])
    slot, = build_factory(shadow)
    with Store(shadow[1]) as store, store.db:
        store.db.execute(f"UPDATE delivery SET {change}")
    assert run(shadow)["mismatches"] == [{"channel_id": "yourhelp-fb", "reason": "unconfirmed_factory_receipt",
                                            "legacy_id": "p1", "factory_id": slot.id}]


def test_confirmation_flags_without_receipts_do_not_pass(shadow):
    row = planned("p1", channels=("fb", "ig"))
    snapshot(shadow, [row], state={"p1": {"status": "posted", "ts": row["at"], "successful_channels": ["fb", "ig"]}},
             journal=[{"id": "p1", "ts": row["at"], "ch": "ig", "event": "confirmed"}])
    build_factory(shadow)
    report = run(shadow)
    assert not report["matched"]
    assert {row["channel_id"] for row in report["mismatches"]} == {"yourhelp-fb", "yourhelp-ig"}


@pytest.mark.parametrize("receipt, published", [
    ({"url": "not-a-url"}, False), ({}, False),
    ({"url": "https://www.instagram.com/accounts/login/"}, False),
    ({"url": "https://www.instagram.com.example.test/p/Abc_123/"}, False),
    ({"url": "https://user@www.instagram.com/p/Abc_123/"}, False),
    ({"url": "https://www.instagram.com/p/Abc_123/"}, True),
    ({"permalink": "https://www.instagram.com/reel/Abc_123/"}, True),
    ({"media_id": False, "url": "not-a-url"}, False),
    ({"media_id": "456", "url": "not-a-url"}, True),
])
def test_instagram_without_provider_id_needs_a_public_post_url(shadow, receipt, published):
    row = planned("p1", channels=("ig",))
    snapshot(shadow, [row], journal=[{"id": "p1", "ts": row["at"], "result": {"ig": receipt}}])
    build_factory(shadow)
    with Store(shadow[1]) as store:
        assert any(delivery.state == "published" for delivery in store.deliveries("yourhelp")) == published
    assert run(shadow)["matched"] == published


@pytest.mark.parametrize("orphan", [False, True])
@pytest.mark.parametrize("channel_time", [None, "2025-02-05T00:01"])
def test_anchor_is_not_confirmation_time(shadow, orphan, channel_time):
    day = date(2025, 2, 4)
    row = planned("p1", when="2025-02-04T23:59", channels=("ig",))
    result = {"media_id": "confirmed"}
    channel = {"status": "confirmed", "progress": result}
    if channel_time:
        channel["ts"] = channel_time
    snapshot(shadow, [] if orphan else [row], state={"p1": {"status": "posted", "result": {"ig": result},
             "delivery": {"anchor": row["at"], "channels": {"ig": channel}}}})
    build_factory(shadow, now="2025-02-04T00:00Z", captured_at="2025-02-06T04:00Z")
    with Store(shadow[1]) as store:
        published = [d for d in store.deliveries("yourhelp") if d.state == "published"]
        assert [d.created_at for d in published] == ([at("2025-02-05T00:01+02:00")]
                                                     if channel_time and not orphan else [])
    assert run(shadow, day)["matched"] == bool(channel_time)
    next_day = run(shadow, day + timedelta(days=1))
    assert next_day["matched"] == (not orphan or not channel_time)
    if orphan and channel_time:
        assert next_day["mismatches"][0]["reason"] == "receipt_without_legacy_slot"


@pytest.mark.parametrize("orphan", [False, True])
def test_confirmation_after_midnight_uses_confirmed_time(shadow, orphan):
    row = planned("p1", when="2026-12-10T23:59", channels=("ig",))
    snapshot(shadow, [] if orphan else [row], journal=[
        {"id": "p1", "ts": row["at"], "result": {"ig": {"container": "first"}}},
        {"id": "p1", "ts": "2026-12-11T00:01", "result": {"ig": {"media_id": "confirmed"}}},
    ])
    build_factory(shadow, captured_at="2026-12-12T04:00:00Z")
    assert run(shadow)["matched"]
    after_midnight = run(shadow, DAY + timedelta(days=1))
    if orphan:
        assert after_midnight["mismatches"] == [
            {"channel_id": "yourhelp-ig", "reason": "receipt_without_legacy_slot", "legacy_id": "p1"}]
    else:
        assert after_midnight["matched"]
        ordinary = read_yourhelp(shadow[2])
        assert ordinary.entries[0].receipts["ig"].at == at("2026-12-10T23:59+02:00")
        with Store(shadow[1]) as store:
            assert store.deliveries("yourhelp")[0].created_at == at("2026-12-11T00:01+02:00")


@pytest.mark.parametrize("typed", [False, True])
def test_duplicate_telegram_confirmations_are_reported_on_both_days(shadow, typed):
    row = planned("p1", channels=("tgcamp",))
    meta = {"ch": "tgcamp", "event": "confirmed"} if typed else {}
    snapshot(shadow, [row], journal=[
        {"id": "p1", "ts": "2026-12-10T12:00+02:00", "result": {"tgcamp": {"message_ids": [41]}}, **meta},
        {"id": "p1", "ts": "2026-12-11T12:00+02:00", "result": {"tgcamp": {"message_ids": [42]}}, **meta},
    ])
    build_factory(shadow, captured_at="2026-12-12T04:00:00Z")
    for day in (DAY, DAY + timedelta(days=1)):
        match = run(shadow, day)
        assert not match["matched"]
        assert {"channel_id": "yourhelp-tgcamp", "legacy_id": "p1",
                "reason": "duplicate_legacy_receipt"} in match["mismatches"]


@pytest.mark.parametrize("second", ["journal-progress", "state-progress", "state-result", "undated-state"])
def test_disjoint_telegram_progress_and_state_are_independent_evidence(shadow, second):
    row = planned("p1", channels=("tgcamp",))
    first_at, second_at = "2026-12-10T12:00+02:00", "2026-12-11T12:00+02:00"
    first = {"id": "p1", "ts": first_at, "ch": "tgcamp", "event": "confirmed",
             "result": {"tgcamp": {"message_ids": [41]}}}
    part = {"message_ids": [42, 0]}
    journal, state = [first], {}
    if second == "journal-progress":
        journal.append({"id": "p1", "ts": second_at, "ch": "tgcamp", "event": "progress", "progress": part})
    elif second == "state-result":
        state["p1"] = {"ts": second_at, "result": {"tgcamp": part}}
    else:
        progress = {"status": "inflight", "progress": part}
        if second == "state-progress":
            progress["ts"] = second_at
        state["p1"] = {"delivery": {"anchor": second_at, "channels": {"tgcamp": progress}}}
    snapshot(shadow, [row], journal=journal, state=state)
    build_factory(shadow, captured_at="2026-12-12T04:00:00Z")
    duplicate = {"channel_id": "yourhelp-tgcamp", "legacy_id": "p1", "reason": "duplicate_legacy_receipt"}
    assert duplicate in run(shadow)["mismatches"]
    assert (duplicate in run(shadow, DAY + timedelta(days=1))["mismatches"]) == (second != "undated-state")


def test_telegram_album_progress_and_cumulative_confirmations_are_one_send(shadow):
    row = planned("p1", channels=("tgcamp",))
    receipt = {"tgcamp": {"message_ids": [41, 42]}}
    confirmed = {"id": "p1", "ts": "2026-12-10T12:01+02:00", "ch": "tgcamp",
                 "event": "confirmed", "result": receipt}
    snapshot(shadow, [row], state={"p1": {"delivery": {"anchor": confirmed["ts"], "channels": {"tgcamp": {
        "status": "inflight", "ts": "2026-12-10T12:00:30+02:00", "progress": {"message_ids": [41, 0]}}}}}}, journal=[
        {"id": "p1", "ts": "2026-12-10T12:00+02:00", "ch": "tgcamp", "event": "progress",
         "progress": {"message_ids": [41]}},
        confirmed, confirmed | {"recovered": True},
        {"id": "p1", "ts": "2026-12-11T12:00+02:00", "ch": "fb", "event": "confirmed", "result": receipt},
    ])
    build_factory(shadow, captured_at="2026-12-12T04:00:00Z")
    assert run(shadow)["matched"]
    next_day = run(shadow, DAY + timedelta(days=1))
    # The cumulative Telegram result is unchanged. The Facebook event has no receipt of its own.
    assert [(item["channel_id"], item["reason"]) for item in next_day["mismatches"]] == [
        ("yourhelp-fb", "unconfirmed_legacy_receipt"),
    ]


def test_sending_orphan_without_receipts_is_unresolved(shadow):
    snapshot(shadow, state={"orphan": {"status": "sending", "ts": "2026-12-10T12:00+02:00"}})
    build_factory(shadow)
    assert not run(shadow)["matched"]


@pytest.mark.parametrize("source", ["journal", "state"])
def test_an_orphan_with_a_confirmed_channel_keeps_another_channels_attempt(shadow, source):
    journal = [{"id": "orphan", "ts": "2026-12-10T23:59", "result": {"fb": {"post_id": "done"}}}]
    state = {}
    if source == "journal":
        journal.append({"id": "orphan", "ts": "2026-12-11T00:01", "ch": "ig", "event": "sending"})
    else:
        state["orphan"] = {"status": "sending", "ts": "2026-12-11T00:01",
                           "result": {"ig": {"error": "failed"}}}
    snapshot(shadow, state=state, journal=journal)
    build_factory(shadow, captured_at="2026-12-12T04:00:00Z")
    assert run(shadow, DAY + timedelta(days=1))["mismatches"] == [
        {"channel_id": "yourhelp-ig", "reason": "attempt_without_legacy_slot", "legacy_id": "orphan"}]


def test_unknown_attempt_does_not_consume_publication_caps(shadow):
    config = shadow[0]
    data = yaml.safe_load(config.read_text())
    data["schedule"]["daily_caps"]["post"] = 1
    data["schedule"]["per_channel_caps"] = {"yourhelp-ig": 1}
    config.write_text(yaml.safe_dump(data))
    first = planned("unknown", channels=("ig",))
    second = planned("published", channels=("ig",), when="2026-12-10T13:00")
    snapshot(shadow, [first, second], journal=[
        {"id": first["id"], "ts": first["at"], "result": {"ig": {"container": "first"}}},
        {"id": second["id"], "ts": second["at"], "result": {"ig": {"media_id": "confirmed"}}},
    ])
    build_factory(shadow)
    assert {row["reason"] for row in run(shadow)["mismatches"]} == {"unconfirmed_legacy_receipt"}


def test_recent_recompares_previous_pass_and_keeps_mismatch_sticky(shadow):
    snapshot(shadow)
    build_factory(shadow)
    assert run(shadow)["matched"]
    config, db, _ = shadow
    args = ["--db", str(db), "--tenants-root", str(config.parents[1]),
            "shadow", "match", "--tenant", "yourhelp", "--recent"]
    with Store(db) as store:
        store.add_slot(Slot(id="late-extra", tenant_slug="yourhelp", kind="post", channel_ids=["yourhelp-fb"],
                            at=datetime(2026, 12, 10, 12, tzinfo=timezone.utc)))
    bind_capture(shadow, "2026-12-12T04:00:00Z")
    result = RUNNER.invoke(app, args)
    assert result.exit_code == 0
    assert "match day=2026-12-10 matched=false streak=0 mismatches=1" in result.output
    with Store(db) as store:
        store.cancel("yourhelp", "late-extra")
    bind_capture(shadow, "2026-12-13T04:00:00Z")
    result = RUNNER.invoke(app, args)
    assert result.exit_code == 0
    assert "match day=2026-12-10 matched=false streak=0 mismatches=1" in result.output
    assert "match day=2026-12-12 matched=true streak=2 mismatches=0" in result.output
    assert run(shadow)["matched"]


def test_report_rename_fsyncs_parent_and_failure_prints_no_success(shadow, monkeypatch):
    snapshot(shadow)
    build_factory(shadow)
    fsync = os.fsync
    observed = []

    def fail_directory(fd):
        observed.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        if observed[-1]:
            raise OSError("directory sync failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    result = invoke(shadow)
    assert result.exit_code == 1 and "directory sync failed" in result.output
    assert "match day=" not in result.output
    assert observed == [False, True]
    assert (shadow[1].with_suffix(".match.json").stat().st_mode & 0o777) == 0o600
    observed.clear()
    result = invoke(shadow)
    assert result.exit_code == 1 and "match day=" not in result.output
    assert observed == [True]


URL = "https://media.example.test/"
RECEIPTS = {"fb": {"post_id": "1_2"}, "ig": {"media_id": "3"}, "tgcamp": {"message_ids": [4]}}
REEL = {"kind": "reel", "file": "reels/r1.mp4", "urls": [URL + "r1.mp4"], "tg_caption": "Telegram words"}
PHOTOS = {"kind": "photos", "urls": [URL + "1.jpg", URL + "2.jpg"], "tg_urls": [URL + "tg.jpg"]}


def content_snapshot(shadow, row, *, published, channels=("fb", "ig", "tgcamp")):
    config = yaml.safe_load(shadow[0].read_text())
    for channel in config["channels"]:
        channel["capabilities"].append("carousel")
    shadow[0].write_text(yaml.safe_dump(config))
    row = planned("p1", channels=channels) | row
    journal = [{"id": "p1", "ts": row["at"], "result": {name: RECEIPTS[name] for name in channels}}]
    snapshot(shadow, [row], journal=journal if published else ())
    return row


@pytest.mark.parametrize("published", [False, True], ids=["pending", "published"])
@pytest.mark.parametrize(("row", "broken", "expected"), [
    (REEL, lambda row, token, text, media: (row["caption"] if token == "tgcamp" else text, media),
     {("yourhelp-tgcamp", "text_mismatch")}),
    (REEL, lambda row, token, text, media: (text, media if token == "ig" else [row["file"], *row["urls"]]),
     {("yourhelp-fb", "media_mismatch"), ("yourhelp-tgcamp", "media_mismatch")}),
    (PHOTOS, lambda row, token, text, media: (text, row["urls"]), {("yourhelp-tgcamp", "media_mismatch")}),
], ids=["tg_caption ignored", "reel sends file and urls", "tg_urls ignored"])
def test_a_broken_importer_is_a_mismatch(shadow, monkeypatch, published, row, broken, expected):
    content_snapshot(shadow, row, published=published)
    original = yourhelp._legacy_content
    with monkeypatch.context() as patch:  # the match reads through the same broken importer
        patch.setattr(yourhelp, "_legacy_content", lambda row, token: broken(row, token, *original(row, token)))
        build_factory(shadow)
        report = run(shadow)
    assert not report["matched"]
    assert {(m["channel_id"], m["reason"]) for m in report["mismatches"]} == expected
    shadow[1].unlink()
    build_factory(shadow)
    assert run(shadow)["matched"]


def test_a_published_row_without_channel_content_is_a_mismatch(shadow, monkeypatch):
    """The import before match version 3 kept only the shared text and all media of a published row."""
    content_snapshot(shadow, REEL, published=True)
    monkeypatch.setattr(yourhelp, "_contents", lambda *args: {})
    build_factory(shadow)
    assert {m["reason"] for m in run(shadow)["mismatches"]} == {"text_mismatch", "media_mismatch"}


@pytest.mark.parametrize(("row", "expected"), [
    (REEL, {"fb": (SECRET, [("video", "/plan/reels/r1.mp4")]), "ig": (SECRET, [("video", URL + "r1.mp4")]),
            "tgcamp": ("Telegram words", [("video", "/plan/reels/r1.mp4")])}),
    (PHOTOS | {"tg_caption": " Words\n"}, {
        "fb": (SECRET, [("photo", URL + "1.jpg"), ("photo", URL + "2.jpg")]),
        "ig": (SECRET, [("photo", URL + "1.jpg"), ("photo", URL + "2.jpg")]),
        "tgcamp": ("Words", [("photo", URL + "tg.jpg")])}),
    ({"kind": "photos", "urls": [f"{URL}{n}.jpg" for n in range(12)]}, {
        "fb": (SECRET, [("photo", f"{URL}{n}.jpg") for n in range(12)]),
        "tgcamp": (SECRET, [("photo", f"{URL}{n}.jpg") for n in range(10)])}),
    ({"kind": "story", "urls": [URL + "1.jpg", URL + "2.jpg"]}, {
        "fb": ("", [("photo", URL + "1.jpg")]), "ig": ("", [("photo", URL + "1.jpg")])}),
    ({"kind": "story", "file": "/abs/s.mp4", "urls": [URL + "s.mp4?v=1"]}, {
        "fb": ("", [("video", "/abs/s.mp4")]), "ig": ("", [("video", URL + "s.mp4?v=1")])}),
    ({"kind": "photos", "fb_feed_video": True, "urls": [URL + "v.mp4", URL + "2.mp4"]}, {
        "fb": (SECRET, [("video", URL + "v.mp4")]),
        "ig": (SECRET, [("video", URL + "v.mp4"), ("video", URL + "2.mp4")])}),
], ids=["reel", "photos", "ten items", "story", "video story", "feed video"])
@pytest.mark.parametrize("published", [False, True], ids=["pending", "published"])
def test_expected_content_by_kind_and_channel_matches_the_factory(shadow, row, expected, published):
    row = content_snapshot(shadow, row, published=published, channels=tuple(expected))
    for channel, content in expected.items():
        assert shadow_match.legacy_content(row, channel, Path("/plan"))[1:] == content
    slot, = build_factory(shadow)
    report = run(shadow)
    assert report["matched"], report
    assert [{**c, "text_sha256": len(c["text_sha256"]), "media_sha256": len(c["media_sha256"])}
            for c in report["compared"]] == [
        {"channel_id": f"yourhelp-{channel}", "legacy_id": "p1", "factory_id": slot.id, "text_sha256": 64,
         "media_sha256": 64} for channel in sorted(expected)]


@pytest.mark.parametrize("published", [False, True], ids=["pending", "published"])
def test_a_row_legacy_could_not_send_is_a_mismatch(shadow, published):
    content_snapshot(shadow, {"kind": "reel"}, published=published, channels=("fb",))  # a Facebook reel without a file
    build_factory(shadow)
    report = run(shadow)
    assert [m["reason"] for m in report["mismatches"]] == ["legacy_content_not_evaluated"]
    assert "text_sha256" not in report["compared"][0]


def test_a_day_of_an_old_match_version_counts_only_after_a_new_comparison(shadow):
    snapshot(shadow)
    build_factory(shadow, captured_at="2026-12-13T04:00:00Z")
    history = shadow[1].with_suffix(".match.json")
    days = [DAY + timedelta(days=offset) for offset in range(3)]
    bad = {"channel_id": "yourhelp-fb", "reason": "content_mismatch"}

    def record(first_mismatches):
        history.write_text(json.dumps([
            {"day": str(day), "matched": True, "streak": n, "captured_at": "2026-12-13T04:00:00Z",
             "evidence_version": shadow_evidence.CAPTURE_VERSION, "mismatches": first_mismatches if n == 1 else []}
            for n, day in enumerate(days, 1)]))

    def recent():
        config, db, _ = shadow
        result = RUNNER.invoke(app, ["--db", str(db), "--tenants-root", str(config.parents[1]),
                                     "shadow", "match", "--tenant", "yourhelp", "--recent"])
        assert result.exit_code == 0, result.output
        return [(row["matched"], row["streak"]) for row in json.loads(history.read_text())]

    record([])
    assert run(shadow, days[2])["streak"] == 1
    assert [row["matched"] for row in json.loads(history.read_text())] == [False, False, True]
    assert recent() == [(True, 1), (True, 2), (True, 3)]
    record([bad])
    assert recent() == [(False, 0), (True, 1), (True, 2)]
    assert json.loads(history.read_text())[0]["mismatches"] == [bad]
