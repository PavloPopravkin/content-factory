"""`cf shadow match --factory-db`: posts of a channel handed to the factory, proven by the working database."""
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
import json
import sqlite3

import pytest
import yaml

from content_factory import shadow_match
from content_factory.config import load_tenant
from content_factory.importers.common import process_report
from content_factory.importers.yourhelp import read_yourhelp
from content_factory.models import Delivery
from content_factory.shadow_evidence import LEGACY_DIRECTORY
from content_factory.storage import Store, utc_text
from content_factory.yourhelp_handoff import _slot_id
from test_shadow_match import DAY, SECRET, at, build_factory, invoke, planned, run, shadow, snapshot  # noqa: F401

TG = "yourhelp-tgcamp"
CHAT = "-1001234567890"
NOON, EVENING = "2026-12-10T12:00", "2026-12-10T18:00"


def camp(legacy_id, when=NOON, **fields):
    return planned(legacy_id, when=when, channels=("tgcamp",)) | fields


def receipt(when, **channels):
    return {"status": "posted", "ts": f"{when}+02:00", "result": channels or {"tgcamp": {"message_id": 5}}}


@pytest.fixture
def handed(shadow):  # noqa: F811
    config = yaml.safe_load(shadow[0].read_text())
    for channel in config["channels"]:
        channel["capabilities"].append("carousel")
        if channel["id"] == TG:
            channel.update(publisher="telegram", external_id=CHAT)
    shadow[0].write_text(yaml.safe_dump(config))
    return shadow


def prepare(handed, rows, *, state=None):
    """The working database as imported from the live plan, then the captured files and the shadow database."""
    config, _, plan = handed
    tenant = load_tenant(config)
    snapshot(handed, rows)
    db = plan.parent / "factory/factory.sqlite3"
    with Store(db) as store:
        store.migrate()
        store.register(tenant)
        process_report(tenant, "yourhelp", read_yourhelp(plan, now=at("2026-12-09T12:00+00:00"),
                                                         media_root=LEGACY_DIRECTORY, for_match=True), store=store)
    snapshot(handed, rows, state=state)
    build_factory(handed)
    return db


def hand_over(db, legacy_id, *, to="factory", held=()):
    """The records `Store.set_active_publisher` leaves; the command itself needs the live legacy tree."""
    with Store(db) as store, store.db:
        slot, owner = store.get_slot("yourhelp", _slot_id(legacy_id)), store.active_publisher("yourhelp", TG)
        starts_at, held = utc_text(slot.at), [_slot_id(item) for item in held]
        store.db.execute("UPDATE channel SET active_publisher=? WHERE id=?", (to, TG))
        store.db.execute("INSERT OR REPLACE INTO publisher_handoff VALUES('yourhelp',?,?,?)", (TG, slot.id, starts_at))
        store.db.executemany("INSERT OR IGNORE INTO publisher_handoff_excluded VALUES('yourhelp',?,?)",
                             [(item, TG) for item in held])
        store._event("yourhelp", "active_publisher_changed", slot_id=slot.id, details={
            "channel_id": TG, "from": owner, "to": to, "next_slot_id": slot.id, "starts_at": starts_at,
            "held_slots": [{"slot_id": item, "source": "factory", "at": starts_at, "reason": "terminal"} for item in held],
            "unmatched_slots": [], "expected": owner})


def deliver(db, slot_id, *, state="published", late=timedelta(minutes=1), chat=CHAT, messages=None):
    with Store(db) as store, store.db:
        slot = store.get_slot("yourhelp", slot_id)
        if messages is None:  # Telegram never gives two posts of a chat the same ID
            messages = [str(100 + store.db.execute("SELECT COUNT(*) FROM delivery").fetchone()[0])]
        ids = {"chat_id": chat, "message_ids": messages} if state == "published" else {}
        store._insert_delivery(Delivery(
            tenant_slug="yourhelp", slot_id=slot.id, channel_id=TG, external_ids=ids, created_at=slot.at + late,
            delivery_key=f"yourhelp:{slot.id}:v{slot.version}:{TG}"))
        store.db.execute("UPDATE delivery SET state=?, next_attempt_at=? WHERE slot_id=?",
                         (state, utc_text(slot.at) if state == "deferred" else None, slot.id))


def change(db, sql):
    with Store(db) as store, store.db:
        store.db.execute(sql)


def compare(handed, db, day=DAY):
    result = invoke(handed, day, "--factory-db", str(db))
    assert result.exit_code == 0, (result.output, result.exception)
    assert not list(handed[2].parent.glob("factory-*"))
    rows = json.loads(handed[1].with_suffix(".match.json").read_text())
    return next(row for row in rows if row["day"] == str(day))


def reasons(report):
    return [(row.get("legacy_id"), row["reason"]) for row in report["mismatches"]]


def files(folder):
    return {path.name: sha256(path.read_bytes()).hexdigest() for path in folder.iterdir() if path.is_file()}


def test_published_factory_posts_match_and_extend_the_streak(handed):
    db = prepare(handed, [camp("p0", "2026-12-09T18:00"), camp("p1", kind="reel", file="reels/r1.mp4")])
    hand_over(db, "p0")
    deliver(db, _slot_id("p0"))
    deliver(db, _slot_id("p1"))
    assert compare(handed, db, DAY - timedelta(days=1))["streak"] == 1
    report = compare(handed, db)
    assert report["matched"] and report["streak"] == 2 and report["evidence_version"] == 3
    assert len(report["ownership_sha256"]) == 64
    pair, = report["compared"]
    assert len(pair.pop("media_sha256")) == 64
    assert pair == {"channel_id": TG, "legacy_id": "p1", "factory_id": _slot_id("p1"),
                    "text_sha256": sha256(SECRET.encode()).hexdigest(), "evidence": "factory_delivery"}


def test_a_row_shared_with_legacy_channels_is_proven_from_both_sides(handed):
    state = receipt(NOON, fb={"post_id": "1_2"}) | {"delivery": {"channels": {
        "fb": {"status": "confirmed", "attempts": 1}, "tgcamp": {"status": "exhausted", "attempts": 0}}}}
    db = prepare(handed, [camp("p1", channels=["fb", "tgcamp"])], state={"p1": state})
    hand_over(db, "p1")
    assert reasons(compare(handed, db)) == [("p1", "missing_factory_delivery")]
    deliver(db, _slot_id("p1"))
    report = compare(handed, db)
    assert report["matched"], report
    assert [(row["channel_id"], row.get("evidence")) for row in report["compared"]] == [
        ("yourhelp-fb", None), (TG, "factory_delivery")]


@pytest.mark.parametrize(("sql", "reason"), [
    ("UPDATE slot SET caption='changed'", "text_mismatch"),
    ("UPDATE slot_asset SET position=position+5 WHERE position=0", "media_mismatch"),
    ("UPDATE slot SET kind='reel'", "kind_mismatch"),
    ("UPDATE slot SET version=version+1", "factory_version_mismatch"),
    ("UPDATE slot SET at='2026-12-10T10:00:30+00:00'", "time_mismatch"),
], ids=["text", "media order", "kind", "version", "slot time"])
def test_a_delivery_does_not_excuse_other_content(handed, sql, reason):
    db = prepare(handed, [camp("p1", urls=[f"https://media.example.test/{name}.jpg" for name in "ab"])])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    assert compare(handed, db)["matched"]
    change(db, sql)
    report = compare(handed, db)
    assert not report["matched"] and reasons(report) == [("p1", reason)]


@pytest.mark.parametrize(("late", "matched"), [
    (timedelta(minutes=180), True), (timedelta(minutes=180, seconds=1), False), (timedelta(seconds=-1), False)])
def test_a_delivery_counts_only_within_the_lateness_of_the_tick(handed, late, matched):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"), late=late)
    report = compare(handed, db)
    assert report["matched"] is matched
    assert reasons(report) == ([] if matched else [("p1", "time_mismatch")])


@pytest.mark.parametrize("delivered", [False, True])
def test_a_legacy_receipt_on_a_factory_slot_is_a_mismatch(handed, delivered):
    db = prepare(handed, [camp("p1")], state={"p1": receipt(NOON)})
    hand_over(db, "p1")
    if delivered:
        deliver(db, _slot_id("p1"))
    assert reasons(compare(handed, db)) == [("p1", "unexpected_legacy_receipt")] + (
        [] if delivered else [("p1", "missing_factory_delivery")])


@pytest.mark.parametrize("sent", ["2026-12-10T00:01", "2026-12-08T23:00"])
def test_a_legacy_receipt_of_another_day_reddens_the_plan_day_of_the_slot(handed, sent):
    db = prepare(handed, [camp("p1", "2026-12-09T18:00")], state={"p1": receipt(sent)})
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    assert reasons(compare(handed, db, DAY - timedelta(days=1))) == [("p1", "unexpected_legacy_receipt")]
    assert compare(handed, db, date.fromisoformat(sent[:10]))["matched"]


def test_one_message_cannot_prove_two_factory_slots(handed):
    db = prepare(handed, [camp("p1", "2026-12-09T18:00"), camp("p2")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"), messages=["7", "8"])
    deliver(db, _slot_id("p2"), messages=["8"])
    for legacy_id, day in (("p1", DAY - timedelta(days=1)), ("p2", DAY)):
        assert reasons(compare(handed, db, day)) == [(legacy_id, "factory_message_reused")]


@pytest.mark.parametrize("in_plan", [True, False])
def test_a_message_of_legacy_cannot_prove_a_factory_slot(handed, in_plan):
    sent = "2026-12-09T18:00"
    db = prepare(handed, [camp("p1", sent)] * in_plan + [camp("p2")], state={"p1": receipt(sent)})
    hand_over(db, "p2")
    deliver(db, _slot_id("p2"), messages=["5"])
    assert reasons(compare(handed, db)) == [("p2", "factory_message_reused")]


@pytest.mark.parametrize("sent_by_legacy", [False, True])
def test_a_factory_delivery_outside_its_window_is_a_mismatch(handed, sent_by_legacy):
    db = prepare(handed, [camp("p1"), camp("p2", EVENING)], state={"p1": receipt(NOON)} if sent_by_legacy else None)
    hand_over(db, "p2")
    deliver(db, _slot_id("p1"))
    deliver(db, _slot_id("p2"))
    assert reasons(compare(handed, db)) == [("p1", "unexpected_factory_delivery")]


@pytest.mark.parametrize("state", ["published", "unknown", "failed"])
def test_a_factory_delivery_without_a_plan_row_is_a_mismatch(handed, state):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    with Store(db) as store:
        slot = store.get_slot("yourhelp", _slot_id("p1"))
        store.add_slot(slot.model_copy(update={"id": "extra", "at": slot.at + timedelta(hours=1)}))
    assert compare(handed, db)["matched"]
    deliver(db, "extra", state=state)
    assert compare(handed, db)["mismatches"] == [
        {"channel_id": TG, "reason": "factory_delivery_without_legacy_slot", "factory_id": "extra"}]


@pytest.mark.parametrize(("state", "reason"), [
    ("unknown", "unconfirmed_factory_receipt"), ("submitting", "unconfirmed_factory_receipt"),
    ("accepted", "unconfirmed_factory_receipt"), ("deferred", "unconfirmed_factory_receipt"),
    ("failed", "failed_factory_delivery"), ("missed", "missed_factory_slot"), ("cancelled", "cancelled_factory_slot"),
    (None, "missing_factory_delivery")])
def test_an_unproven_factory_slot_is_a_mismatch(handed, state, reason):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    if state in ("missed", "cancelled"):
        change(db, f"UPDATE slot SET {state}=1")
    elif state:
        deliver(db, _slot_id("p1"), state=state)
    report = compare(handed, db)
    assert not report["matched"] and report["compared"] == [] and report["mismatches"] == [
        {"channel_id": TG, "reason": reason, "legacy_id": "p1", "factory_id": _slot_id("p1")}]


def test_a_plan_row_the_factory_never_imported_is_a_mismatch(handed):
    db = prepare(handed, [camp("p1"), camp("p2", EVENING)])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    with Store(db) as store, store.db:
        for table in ("event_log", "slot_asset", "slot_channel"):
            store.db.execute(f"DELETE FROM {table} WHERE slot_id=?", (_slot_id("p2"),))
        store.db.execute("DELETE FROM slot WHERE id=?", (_slot_id("p2"),))
    assert compare(handed, db)["mismatches"] == [
        {"channel_id": TG, "reason": "missing_factory_delivery", "legacy_id": "p2"}]


def test_a_delivery_closed_by_the_operator_matches_after_an_explicit_day(handed):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"), state="unknown")
    assert not compare(handed, db)["matched"]
    with Store(db) as store:
        store.resolve_unknown("yourhelp", _slot_id("p1"), TG, published=True, message_ids=[7], reason="seen in the channel")
    report = compare(handed, db)
    assert report["matched"] and report["compared"][0]["evidence"] == "operator"


def test_the_handoff_day_has_an_owner_per_slot(handed):
    rows = [camp("p1"), camp("p2", EVENING)]
    db = prepare(handed, rows, state={"p1": receipt(NOON)})
    hand_over(db, "p2")
    deliver(db, _slot_id("p2"))
    report = compare(handed, db)
    assert report["matched"], report
    assert [(row["legacy_id"], row.get("evidence")) for row in report["compared"]] == [
        ("p1", None), ("p2", "factory_delivery")]


def test_swapped_senders_on_the_handoff_day_are_red_on_both_slots(handed):
    db = prepare(handed, [camp("p1"), camp("p2", EVENING)], state={"p2": receipt(EVENING)})
    hand_over(db, "p2")
    deliver(db, _slot_id("p1"))
    report = compare(handed, db)
    assert not report["matched"]
    assert reasons(report) == [("p2", "unexpected_legacy_receipt"), ("p2", "missing_factory_delivery"),
                               ("p1", "unexpected_factory_delivery")]


@pytest.mark.parametrize("sent_by_legacy", [True, False])
def test_after_a_rollback_only_the_slots_between_the_boundaries_stay_with_the_factory(handed, sent_by_legacy):
    last = receipt(EVENING) if sent_by_legacy else {"status": "missed", "ts": "2026-12-10T21:01+02:00"}
    db = prepare(handed, [camp("p1"), camp("p2", "2026-12-10T14:00"), camp("p3", EVENING)], state={"p3": last})
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    deliver(db, _slot_id("p2"))
    hand_over(db, "p3", to="legacy_yourhelp", held=("p1", "p2"))
    report = compare(handed, db)
    assert reasons(report) == ([] if sent_by_legacy else [("p3", "missing_legacy_receipt")])
    assert [row["legacy_id"] for row in report["compared"] if row.get("evidence")] == ["p1", "p2"]


def test_a_slot_held_at_the_handoff_still_needs_a_legacy_receipt(handed):
    db = prepare(handed, [camp("p1"), camp("p2", EVENING)],
                 state={"p2": {"status": "missed", "ts": "2026-12-10T21:01+02:00"}})
    hand_over(db, "p1", held=("p2",))
    deliver(db, _slot_id("p1"))
    assert reasons(compare(handed, db)) == [("p2", "missing_legacy_receipt")]


def test_a_row_waiting_for_manual_approval_expects_no_post_and_allows_none(handed):
    db = prepare(handed, [camp("p1"), camp("asked", EVENING, ask=True)])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    assert compare(handed, db)["matched"]
    with Store(db) as store:
        slot = store.get_slot("yourhelp", _slot_id("p1"))
        store.add_slot(slot.model_copy(update={"id": _slot_id("asked"), "at": at(f"{EVENING}+02:00")}))
    deliver(db, _slot_id("asked"))
    assert reasons(compare(handed, db)) == [("asked", "factory_delivery_for_held_slot")]


def test_a_receipt_of_another_chat_is_a_mismatch(handed):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"), chat="-1009999999999")
    assert reasons(compare(handed, db)) == [("p1", "factory_chat_mismatch")]


@pytest.mark.parametrize("fault", [
    "absent", "not sqlite", "no tenant", "shadow itself", "boundary", "owner", "exclusion", "lost event", "bare event"])
def test_an_unusable_working_database_refuses_without_a_write(handed, fault):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    compare(handed, db)
    state = handed[1].with_suffix(".match.json")
    before = state.read_bytes()
    if fault == "absent":
        db = db.with_name("absent.sqlite3")
    elif fault == "not sqlite":
        db = db.with_name("text.sqlite3")
        db.write_text("not a database" * 100)
    elif fault == "no tenant":
        db = db.with_name("empty.sqlite3")
        with Store(db) as store:
            store.migrate()
    elif fault == "shadow itself":
        db = handed[1]
    else:
        change(db, {
            "boundary": "UPDATE publisher_handoff SET starts_at='2026-12-10T09:00:00+00:00'",
            "owner": f"UPDATE channel SET active_publisher='legacy_yourhelp' WHERE id='{TG}'",
            "exclusion": f"INSERT INTO publisher_handoff_excluded VALUES('yourhelp','other','{TG}')",
            "lost event": "DELETE FROM event_log WHERE event='active_publisher_changed'",
            "bare event": "UPDATE event_log SET details=json_remove(details,'$.starts_at') "
                          "WHERE event='active_publisher_changed'"}[fault])
    beside = files(db.parent)
    result = invoke(handed, DAY, "--factory-db", str(db))
    assert result.exit_code == 1 and "Error: " in result.output, (result.output, result.exception)
    assert state.read_bytes() == before and files(db.parent) == beside
    assert not list(handed[2].parent.glob("factory-*"))


@pytest.mark.parametrize("channel", [TG, "yourhelp-fb"])
def test_a_factory_owner_without_a_recorded_handoff_is_refused(handed, channel):
    db = prepare(handed, [camp("p1")])
    change(db, f"UPDATE channel SET active_publisher='factory' WHERE id='{channel}'")
    deliver(db, _slot_id("p1"))
    result = invoke(handed, DAY, "--factory-db", str(db))
    assert result.exit_code == 1 and f"channel {channel} has no recorded handoff from legacy" in result.output
    assert not handed[1].with_suffix(".match.json").exists()


def test_a_journal_that_lost_its_first_handoff_is_refused(handed):
    db = prepare(handed, [camp("p1"), camp("p2", EVENING)], state={"p2": receipt(EVENING)})
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    hand_over(db, "p2", to="legacy_yourhelp")
    assert compare(handed, db)["matched"]
    change(db, "DELETE FROM event_log WHERE event='active_publisher_changed' AND json_extract(details,'$.to')='factory'")
    result = invoke(handed, DAY, "--factory-db", str(db))
    assert result.exit_code == 1 and f"channel {TG} has no recorded handoff from legacy" in result.output


def test_a_working_database_without_a_handoff_keeps_the_report_bytes(handed):
    db = prepare(handed, [camp("p1"), planned("p2", when=EVENING)], state={"p1": receipt(NOON)})
    assert run(handed)["matched"]
    state = handed[1].with_suffix(".match.json")
    before = state.read_bytes()
    assert b"ownership" not in before and b"evidence\"" not in before
    assert compare(handed, db)["matched"]
    assert state.read_bytes() == before


def test_the_working_database_is_only_read_while_a_writer_is_active(handed):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("UPDATE slot SET caption=caption")  # committed pages that are only in the WAL
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE slot SET caption='not committed'")
        wal = db.with_name(db.name + "-wal")
        before = {path.name: sha256(path.read_bytes()).hexdigest() for path in (db, wal)}
        names = sorted(path.name for path in db.parent.iterdir())
        assert compare(handed, db)["matched"]
        assert {path.name: sha256(path.read_bytes()).hexdigest() for path in (db, wal)} == before
        assert sorted(path.name for path in db.parent.iterdir()) == names
        writer.rollback()


def test_the_read_leaves_no_new_files_beside_an_idle_working_database(handed):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    before = files(db.parent)
    assert compare(handed, db)["matched"]
    assert files(db.parent) == before


def test_a_writer_that_connects_during_the_read_keeps_its_files(handed, monkeypatch):
    db = prepare(handed, [camp("p1")])
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    sidecars, writers = shadow_match._sidecars, []

    def list_then_connect(path):
        found = sidecars(path)
        if not writers:
            writers.append(sqlite3.connect(db))
            writers[0].execute("UPDATE slot SET caption=caption")
            writers[0].commit()
        return found

    monkeypatch.setattr(shadow_match, "_sidecars", list_then_connect)
    assert compare(handed, db)["matched"]
    with closing(writers[0]) as writer:
        assert sidecars(db) == ["-wal", "-shm"]
        writer.execute("UPDATE slot SET caption='written after the read'")
        writer.commit()
    with Store(db) as store:
        assert store.get_slot("yourhelp", _slot_id("p1")).caption == "written after the read"


@pytest.mark.parametrize(("name", "message"), [
    ("factory.sqlite3", "overlaps"), ("factory.sqlite3-wal", "overlaps"), ("report.json", "is in the directory")])
def test_a_report_beside_the_working_database_is_refused_before_it_is_opened(handed, name, message):
    db = prepare(handed, [camp("p1")])
    before = files(db.parent)
    result = invoke(handed, DAY, "--factory-db", str(db), "--state", str(db.with_name(name)))
    assert result.exit_code == 1 and message in result.output
    assert files(db.parent) == before


def test_a_factory_post_is_judged_by_the_platform_shabbat(handed):
    day = date(2026, 12, 12)
    db = prepare(handed, [camp("p1", "2026-12-12T12:00")])
    build_factory(handed, captured_at="2026-12-13T04:00:00Z")
    hand_over(db, "p1")
    deliver(db, _slot_id("p1"))
    assert compare(handed, db, day)["mismatches"] == [
        {"channel_id": TG, "reason": "policy:shabbat_window", "legacy_id": "p1", "factory_id": _slot_id("p1")}]
