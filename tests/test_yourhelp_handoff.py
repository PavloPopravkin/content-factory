"""Offline publisher handoff on a SQLite Backup API copy and the supplied legacy sources."""
import asyncio
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
import email
import fcntl
import hashlib
import importlib
from io import BytesIO
import json
import secrets
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import urllib.request
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
import pytest
from typer.testing import CliRunner

from content_factory import cli, guard_journal, storage, yourhelp_handoff
from content_factory.admission import ReserveRequest, StepRequest, decide, decide_step
from content_factory.api.policy import create_app, sign_request, sign_response
from content_factory.importers.common import process_report
from content_factory.importers.yourhelp import read_yourhelp
from content_factory.models import (ActivePublisher, Asset, Part, Result, Slot, State, TenantKind,
                                    imported_delivery_key)
from content_factory.publishers import PublishRejected, telegram
from content_factory.scheduler import tick
from content_factory.shadow_match import legacy_content
from content_factory.storage import Store, lock_file, utc_text
from guardkit import KEYS, ORG, ORG_KEY, SECRET, build_world
from postiz_fake import FakePostiz

ROOT = Path(__file__).resolve().parents[1]
TARGET = "yourhelp-tgcamp"
AT = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
KYIV = ZoneInfo("Europe/Kyiv")
FACTORY = ActivePublisher.FACTORY
LEGACY = ActivePublisher.LEGACY_YOURHELP
LEGACY_INPUT_SHA256 = {
    "autopost.py": "f3410eecc279192a8d09c5f94f4d8b368ae37471ac7720d66e4b095579d746c6",
    "delivery.py": "aa088aab4a64320d05b7f12a59a3f4ed9f5910c7ba3720ebe273fba5466ecac5",
    "post-adhoc.py": "38d330e8cf741929b126a4bb6bb85c3f7e928899697c78d18aaeed8da814348b",
    "slots.py": "a082b439999b23cf1654c3b9fe2b94c8c272ff2afc8685ffc3d244316712f4af",
    "intake/push-slots.sh": "afd113df6604f0a2e8dd1e640db740d600b37483ed8258eeb77f50dc45a067ce",
}
RUNTIME = "/root/compute/yourhelp-autopost"
CONFIG = ".tgcamp-handoff.json"


def backup(source, target):
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def scheduled(ident, at):
    slot = Slot(id=str(uuid5(NAMESPACE_URL, f"content-factory:yourhelp:legacy:yourhelp:{ident}")),
                tenant_slug="yourhelp", at=at, kind="post", channel_ids=[TARGET], caption=ident)
    item = {"id": ident, "at": at.astimezone(KYIV).replace(tzinfo=None).isoformat(),
            "kind": "photos", "channels": ["tgcamp"], "caption": ident}
    return slot, item


def test_plan_offset_matches_legacy_wall_clock_in_import_and_handoff(tmp_path):
    slot, item = scheduled("local-time", AT)
    item["at"] += "+00:00"
    write_json(tmp_path / "slots.json", [item])
    write_json(tmp_path / "slots-state.json", {})
    report = read_yourhelp(tmp_path / "slots.json", now=AT - timedelta(minutes=1))
    entry, = report.entries
    assert entry.at == AT
    rows, _ = yourhelp_handoff.check_legacy(tmp_path, slot, require_plan=True)
    assert rows[slot.id] == (entry.at, None)


def guard_attempt(store, slot, state, *, channel=TARGET, step="send", continuation=None, method="post"):
    post_id = f"synthetic-post-{slot.id}-{channel}"
    with store.db:
        store.db.execute("""INSERT OR IGNORE INTO postiz_post(postiz_post_id,tenant_slug,slot_id,channel_id,created_at)
            VALUES(?,?,?,?,?)""", (post_id, slot.tenant_slug, slot.id, channel, utc_text(slot.at)))
        store.db.execute("""INSERT INTO guard_attempt(tenant_slug,attempt_id,postiz_post_id,slot_id,channel_id,step,
            method,path,slot_version,created_at,lease_until,state,continuation,updated_at)
            VALUES(?,?,?,?,?,?,?,'api',1,?,?,?,?,?)""",
                         (slot.tenant_slug, post_id + step + state + str(continuation), post_id, slot.id, channel,
                          step, method, utc_text(slot.at), utc_text(slot.at + timedelta(minutes=5)), state,
                          continuation, utc_text(slot.at)))


class Clock:
    at = AT

    def now(self):
        return self.at


@pytest.fixture
def rehearsal(tmp_path, tenant, monkeypatch):
    clock = Clock()

    class DecisionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now().astimezone(tz)

    monkeypatch.setattr(storage, "datetime", DecisionDatetime)
    monkeypatch.setattr(sys, "argv", ["rehearsal"])
    tenant.slug = "yourhelp"
    channel = tenant.channels[0]
    channel.id = TARGET
    channel.type, channel.publisher, channel.external_id = "tg_channel", "telegram", "-1000000000001"
    channel.secret_ref = "CF_HANDOFF_FIXTURE_TOKEN"
    tenant.channels.extend(channel.model_copy(update={"id": f"yourhelp-{name}", "publisher": "dry",
                                                       "external_id": f"synthetic-{name}", "active_publisher": LEGACY})
                           for name in ("fb", "ig"))
    tenant.schedule.daily_caps["post"] = 20
    tenant.schedule.hours = ("00:00", "24:00")
    root = tmp_path / "legacy"
    root.mkdir()
    for name in (".slots.lock", ".queue.lock", ".env", "posted.jsonl"):
        (root / name).touch()
    write_json(root / "slots-state.json", {})
    write_json(root / "queue.json", {"items": []})
    first, first_item = scheduled("factory-first", AT - timedelta(hours=4))
    old, old_item = scheduled("old-held", AT - timedelta(hours=8))
    legacy, legacy_item = scheduled("legacy-next", AT + timedelta(minutes=20))
    final, final_item = scheduled("factory-next", AT + timedelta(minutes=40))
    expired, expired_item = scheduled("expired", AT - timedelta(hours=9))
    write_json(root / "slots.json", [first_item, old_item, legacy_item, final_item, expired_item])
    source, target = tmp_path / "source.sqlite3", tmp_path / "copy.sqlite3"
    with Store(source) as store:
        store.migrate()
        store.register(tenant)
        for slot in (first, old, legacy, final, expired):
            store.add_slot(slot)
        backup(source, target)
    lock_file(target).touch()
    config = root / CONFIG
    write_json(config, {"cf_db": str(target), "legacy_root": str(root)})
    config.chmod(0o600)
    monkeypatch.setenv("CF_YOURHELP_HANDOFF_CONFIG", str(config))
    monkeypatch.setenv("CF_DB", str(target))
    return clock, tenant, root, target, first, old, legacy, final


@pytest.fixture(autouse=True)
def forbid_socket_network(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("handoff tests must not use a network socket")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


def run_handoff(target, root, slot, *, expected=FACTORY, owner=LEGACY):
    return CliRunner().invoke(cli.app, ["--db", str(target), "publisher-handoff", "--legacy-root", str(root),
                                       "--next-slot", slot.id, "--expected", expected.value, "--to", owner.value])


def assert_unchanged(target, *, owner=FACTORY, audits=0):
    with Store(target, existing=True) as db:
        assert db.active_publisher("yourhelp", TARGET) == owner
        assert db.db.execute("SELECT COUNT(*) FROM event_log WHERE event='active_publisher_changed'").fetchone()[0] == audits
        assert db.db.execute("SELECT COUNT(*) FROM publisher_handoff").fetchone()[0] == bool(audits)


def signed_admit(app, clock, body):
    path = "/policy/admit"
    content = json.dumps(body).encode()
    stamp = int(clock().timestamp())
    nonce = secrets.token_hex(16)
    headers = {"X-CF-Key-Id": ORG, "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce,
               "X-CF-Signature": sign_request(ORG_KEY, timestamp=stamp, nonce=nonce, method="POST",
                                              path=path, body=content)}

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://policy.test", trust_env=False) as client:
            return await client.post(path, content=content, headers=headers)

    response = asyncio.run(request())
    assert response.headers["X-CF-Response-Signature"] == sign_response(
        ORG_KEY, nonce=nonce, status=response.status_code, body=response.content)
    assert response.json()["verdict"] == ("allow" if response.status_code == 200 else "deny")
    assert response.json()["allow"] is (response.status_code == 200)
    return response


@pytest.mark.parametrize("state", ["in_flight", "unknown", "partial", "unfinished finalize", "postPending"])
def test_store_and_cli_refuse_undrained_guard_attempt(rehearsal, state):
    _, tenant, root, target, first, _, next_slot, _ = rehearsal
    with Store(target, existing=True) as store:
        if state == "unfinished finalize":
            guard_attempt(store, first, "published", step="finalize", continuation="pending", method="finalizePost")
        elif state == "postPending":
            guard_attempt(store, first, "published", method="postPending")
        else:
            guard_attempt(store, first, state)
        reason = "unfinished finalize" if state == "postPending" else state
        with pytest.raises(ValueError, match=reason):
            store.set_active_publisher(tenant.slug, TARGET, LEGACY, expected=FACTORY,
                                       legacy_root=root, next_slot_id=next_slot.id)
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and reason in result.output, result.output
    assert_unchanged(target)


@pytest.mark.parametrize(("table", "state"), [
    ("attempt", "sent"), ("attempt", "unknown"), ("attempt", "reserved"),
    ("delivery", "submitting"), ("delivery", "deferred"), ("delivery", "accepted"), ("delivery", "unknown"),
])
def test_open_old_attempt_or_delivery_blocks(rehearsal, table, state):
    _, tenant, root, target, first, _, next_slot, _ = rehearsal
    with Store(target) as store:
        if table == "attempt":
            with store.db:
                store.db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,'send',?,?,?)",
                                 (tenant.slug, first.id, TARGET, "old-attempt", "old-post", state,
                                  utc_text(AT), utc_text(AT)))
        else:
            store.begin_delivery(first, TARGET)
            with store.db:
                store.db.execute("UPDATE delivery SET state=?,next_attempt_at=?",
                                 (state, utc_text(AT) if state == "deferred" else None))
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and f"{table} {state}" in result.output, result.output
    assert_unchanged(target)


@pytest.mark.parametrize("lock_name", [".slots.lock", ".queue.lock", "tick"])
def test_busy_flocks_refuse_and_release(rehearsal, lock_name):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    path = lock_file(target) if lock_name == "tick" else root / lock_name
    with path.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_handoff(target, root, next_slot)
        assert result.exit_code == 1 and f"lock is busy: {path.name}" in result.output, result.output
        assert_unchanged(target)
    assert run_handoff(target, root, next_slot).exit_code == 0


@pytest.mark.parametrize("lock_name", [".slots.lock", ".queue.lock", "tick"])
def test_missing_lock_is_not_created(rehearsal, lock_name):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    path = lock_file(target) if lock_name == "tick" else root / lock_name
    path.unlink()
    assert run_handoff(target, root, next_slot).exit_code == 1
    assert not path.exists()
    assert_unchanged(target)


@pytest.mark.parametrize("change", ["lock inode", "slot became due", "legacy plan changed"])
def test_handoff_rechecks_lock_and_cutoff_before_commit(rehearsal, monkeypatch, change):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    lock_path = root / ".slots.lock"
    original_event = Store._event

    def before_commit(self, *args, **kwargs):
        original_event(self, *args, **kwargs)
        if change == "lock inode":
            lock_path.rename(root / ".old-slots.lock")
            lock_path.touch()
        elif change == "slot became due":
            clock.at = next_slot.at
        else:  # a writer that ignores .slots.lock moves the selected slot after it was checked
            plan = json.loads((root / "slots.json").read_text())
            next(i for i in plan if i["id"] == next_slot.caption)["at"] = "2026-12-21T14:25:00"
            write_json(root / "slots.json", plan)

    monkeypatch.setattr(Store, "_event", before_commit)
    result = run_handoff(target, root, next_slot)
    expected = "lock file changed" if change == "lock inode" else change
    assert result.exit_code == 1 and expected in result.output, result.output
    assert_unchanged(target)


def test_busy_writer_refuses_and_missing_db_is_not_created(rehearsal):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    with closing(sqlite3.connect(target)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = run_handoff(target, root, next_slot)
        assert result.exit_code == 1 and "database is locked" in result.output, result.output
    assert_unchanged(target)
    target.unlink()
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "database unavailable" in result.output, result.output
    assert not target.exists()


def test_handoff_rejects_copied_root_and_db_while_the_real_lock_is_held(rehearsal, monkeypatch):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    copied_root = root.with_name("copied-legacy")
    shutil.copytree(root, copied_root)
    copied_db = target.with_name("copied.sqlite3")
    backup(target, copied_db)
    lock_file(copied_db).touch()
    with (root / ".slots.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for db, directory, reason in ((target, copied_root, "CF_YOURHELP_HANDOFF_CONFIG"),
                                      (copied_db, root, "cf_db"),
                                      (copied_db, copied_root, "CF_YOURHELP_HANDOFF_CONFIG")):
            result = run_handoff(db, directory, next_slot)
            assert result.exit_code == 1 and reason in result.output, result.output
        # A copied directory cannot appoint itself as the lock authority for the still-active database.
        write_json(copied_root / CONFIG, {"cf_db": str(target), "legacy_root": str(copied_root)})
        assert run_handoff(target, copied_root, next_slot).exit_code == 1
        with monkeypatch.context() as missing_config:
            missing_config.delenv("CF_YOURHELP_HANDOFF_CONFIG")
            for directory in (copied_root, root):
                result = run_handoff(target, directory, next_slot)
                assert result.exit_code == 1 and "CF_YOURHELP_HANDOFF_CONFIG" in result.output, result.output
        assert "lock is busy: .slots.lock" in run_handoff(target, root, next_slot).output
    assert_unchanged(target)
    assert_unchanged(copied_db)
    assert run_handoff(target, root, next_slot).exit_code == 0


@pytest.mark.parametrize("fault", ["another env path", "missing", "writable", "symlink"])
def test_operator_arguments_cannot_bootstrap_trust(rehearsal, monkeypatch, tmp_path, fault):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    config = root / CONFIG
    other = tmp_path / "other.json"
    other.write_bytes(config.read_bytes())
    other.chmod(0o600)
    if fault == "another env path":
        monkeypatch.setenv("CF_YOURHELP_HANDOFF_CONFIG", str(other))
    elif fault == "writable":
        config.chmod(0o666)
    else:
        config.unlink()
        if fault == "symlink":
            config.symlink_to(other)
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "configuration" in result.output, result.output
    assert_unchanged(target)


def test_command_requires_the_configured_path_before_changing_owner(rehearsal, monkeypatch):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    with monkeypatch.context() as missing_config:
        missing_config.delenv("CF_YOURHELP_HANDOFF_CONFIG")
        result = run_handoff(target, root, next_slot)
        assert result.exit_code == 1 and "CF_YOURHELP_HANDOFF_CONFIG" in result.output, result.output
        assert_unchanged(target)
    assert run_handoff(target, root, next_slot).exit_code == 0


def test_explicit_db_cannot_override_a_conflicting_service_cf_db(rehearsal, monkeypatch):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    copied_db = target.with_name("copied.sqlite3")
    backup(target, copied_db)
    monkeypatch.setenv("CF_DB", str(copied_db))
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "CF_DB does not match" in result.output, result.output
    assert_unchanged(target)
    assert_unchanged(copied_db)


@pytest.mark.parametrize("expected,owner", [(FACTORY, LEGACY), (LEGACY, FACTORY)])
@pytest.mark.parametrize("source", ["factory", "legacy"])
@pytest.mark.parametrize("position", ["earlier future", "due", "simultaneous"])
def test_pending_work_blocks_the_handoff_in_either_plan(rehearsal, expected, owner, source, position):
    clock, _, root, target, _, _, first_transfer, selected = rehearsal
    audits = 0
    if expected == LEGACY:
        assert run_handoff(target, root, first_transfer).exit_code == 0
        write_json(root / "slots-state.json", {first_transfer.caption: {"result": {"tgcamp": "receipt"}}})
        clock.at = first_transfer.at + timedelta(minutes=5)
        audits = 1
    else:
        selected = first_transfer
    at = {"earlier future": clock.at + timedelta(minutes=5), "due": clock.at - timedelta(minutes=1),
          "simultaneous": selected.at}[position]
    pending, item = scheduled("other-pending-slot", at)
    if source == "factory":
        with Store(target) as store:
            store.add_slot(pending)
    else:
        plan = json.loads((root / "slots.json").read_text())
        write_json(root / "slots.json", [*plan, item])  # deliberately absent from SQLite

    result = run_handoff(target, root, selected, expected=expected, owner=owner)
    reason = "due" if position == "due" else "future"
    assert result.exit_code == 1 and f"{source} tgcamp pending {reason} slot {pending.id}" in result.output
    assert_unchanged(target, owner=expected, audits=audits)
    with Store(target) as db:
        assert db.db.execute("SELECT COUNT(*) FROM publisher_handoff_excluded WHERE slot_id=?",
                             (pending.id,)).fetchone()[0] == 0
        if source == "factory":
            assert db.slot_in_publisher_window(pending, TARGET)


def test_resolved_and_expired_rows_are_audited_and_stay_held_after_late_import(rehearsal):
    clock, tenant, root, target, _, _, selected, _ = rehearsal
    expired, expired_item = scheduled("unimported-reconciliation", clock.at - timedelta(hours=3, seconds=1))
    planned, manual_item = scheduled("manual-slot", clock.at + timedelta(minutes=1))
    cancelled, cancelled_item = scheduled("cancelled-slot", clock.at + timedelta(minutes=2))
    completed, completed_item = scheduled("completed-slot", clock.at - timedelta(minutes=1))
    rescheduled, _ = scheduled("already-published", selected.at + timedelta(minutes=1))
    plan_path = root / "slots.json"
    write_json(plan_path, [*json.loads(plan_path.read_text()), expired_item, {**manual_item, "ask": True},
                           cancelled_item, completed_item])
    (root / "posted.jsonl").write_text("".join(
        json.dumps({"id": slot.caption, "ch": "tgcamp", "event": "confirmed"}) + "\n"
        for slot in (completed, rescheduled)
    ))
    with Store(target) as db:
        db.add_slot(cancelled)
        db.cancel(tenant.slug, cancelled.id)
        db.add_slot(completed)
        db.add_slot(rescheduled)
        db.add_slot(planned)
    result = run_handoff(target, root, selected)
    assert result.exit_code == 0, result.output
    assert_unchanged(target, owner=LEGACY, audits=1)
    with Store(target) as db:
        audit = json.loads(db.db.execute(
            "SELECT details FROM event_log WHERE event='active_publisher_changed'").fetchone()[0])
        held = {(entry["source"], entry["slot_id"]): entry["reason"] for entry in audit["held_slots"]}
        assert held["legacy", expired.id] == "expired_for_reconciliation"
        assert held["legacy", planned.id] == "manual"
        assert held["factory", planned.id] == "legacy_manual"
        assert held["factory", cancelled.id] == held["legacy", cancelled.id] == "cancelled"
        assert held["factory", completed.id] == "legacy_terminal"
        assert held["factory", rescheduled.id] == "legacy_terminal"
        assert not db.slot_in_publisher_window(rescheduled, TARGET)
        assert all(set(entry) == {"source", "slot_id", "reason", "at"} for entry in audit["held_slots"])
        moved = expired.model_copy(update={"at": selected.at + timedelta(minutes=1)})
        db.add_slot(moved)
        assert not db.slot_in_publisher_window(moved, TARGET)


def test_due_slot_at_its_engine_lateness_limit_is_still_pending(rehearsal):
    clock, tenant, root, target, _, _, selected, _ = rehearsal
    tenant.schedule.max_lateness_minutes = 30
    factory_due, _ = scheduled("factory-lateness-boundary", clock.at - timedelta(minutes=30))
    legacy_due, legacy_item = scheduled("legacy-lateness-boundary", clock.at - timedelta(hours=3))
    with Store(target) as db:
        db.register(tenant)
        db.add_slot(factory_due)
    result = run_handoff(target, root, selected)
    assert result.exit_code == 1 and f"factory tgcamp pending due slot {factory_due.id}" in result.output, result.output
    with Store(target) as db:
        db.cancel(tenant.slug, factory_due.id)
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), legacy_item])
    result = run_handoff(target, root, selected)
    assert result.exit_code == 1 and f"legacy tgcamp pending due slot {legacy_due.id}" in result.output, result.output
    assert_unchanged(target)
    clock.at += timedelta(seconds=1)
    result = run_handoff(target, root, selected)
    assert result.exit_code == 0, result.output


def test_expected_owner_and_repeated_transition(rehearsal):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    assert "expected legacy_yourhelp" in run_handoff(target, root, next_slot, expected=LEGACY, owner=FACTORY).output
    assert_unchanged(target)
    assert run_handoff(target, root, next_slot).exit_code == 0
    assert run_handoff(target, root, next_slot).exit_code == 1
    assert "already owned" in run_handoff(target, root, next_slot, expected=LEGACY, owner=LEGACY).output
    assert_unchanged(target, owner=LEGACY, audits=1)


def test_closed_finalize_and_other_channels_do_not_block(rehearsal):
    _, tenant, root, target, first, _, next_slot, _ = rehearsal
    with Store(target) as store:
        guard_attempt(store, first, "published", step="finalize", continuation="ready", method="finalizePost")
        guard_attempt(store, first, "published", step="finalize", method="finalizePost")
        sibling = "yourhelp-fb"
        with store.db:
            store.db.execute("INSERT INTO slot_channel VALUES(?,?,?)", (tenant.slug, first.id, sibling))
        guard_attempt(store, first, "partial", channel=sibling)
        store.begin_delivery(first, sibling)
        other = tenant.model_copy(update={"slug": "another"})
        store.register(other)
        foreign = first.model_copy(update={"tenant_slug": other.slug, "id": "another-slot"})
        store.add_slot(foreign)
        guard_attempt(store, foreign, "unknown")
        store.begin_delivery(foreign, TARGET)
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    assert_unchanged(target, owner=LEGACY, audits=1)


@pytest.mark.parametrize("reason", ["wrong time", "cancelled", "terminal receipt", "duplicate ID"])
def test_handoff_requires_a_clean_matching_next_slot(rehearsal, reason):
    _, tenant, root, target, _, _, next_slot, _ = rehearsal
    with Store(target) as store:
        if reason == "wrong time":
            store.revise(tenant.slug, next_slot.id, caption=None, at=next_slot.at + timedelta(minutes=1))
        elif reason == "cancelled":
            store.cancel(tenant.slug, next_slot.id)
        elif reason == "terminal receipt":
            receipt = store.begin_delivery(next_slot, TARGET)
            store.checkpoint(receipt, Result(state=State.PUBLISHED, external_ids={"id": "existing"}))
        else:
            raw = json.loads((root / "slots.json").read_text())
            raw.append(next(i for i in raw if i["id"] == next_slot.caption))
            write_json(root / "slots.json", raw)
    assert run_handoff(target, root, next_slot).exit_code == 1
    assert_unchanged(target)


@pytest.mark.parametrize("status", ["inflight", "unknown", "retrydue", "exhausted"])
@pytest.mark.parametrize("ledger", ["slots", "queue"])
def test_open_or_partial_legacy_receipt_blocks(rehearsal, status, ledger):
    _, _, root, target, first, _, next_slot, _ = rehearsal
    progress = {"message_ids": [11]} if status == "exhausted" else {}
    entry = {
        "delivery": {"channels": {"tgcamp": {"status": status, "attempts": 1, "progress": progress}}},
    }
    if ledger == "slots":
        write_json(root / "slots-state.json", {first.caption: entry})
    else:
        write_json(root / "queue.json", {"items": [{"id": first.caption, **entry}]})
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "legacy tgcamp delivery is not drained" in result.output, result.output
    assert_unchanged(target)


def test_signed_postiz_http_reserve_and_step_share_the_handoff_fence(rehearsal, tmp_path, monkeypatch):
    clock, tenant, root, target, _, _, next_slot, final = rehearsal

    async def inline_dispatch(handler, *args):
        return handler(*args)

    # The sandbox can stall the AnyIO worker. Exercise the ASGI route and signed handler on this thread.
    monkeypatch.setattr("content_factory.api.policy.run_in_threadpool", inline_dispatch)
    with Store(target, existing=True) as db:
        world = build_world(db, tenant, tmp_path, now=clock.now(), channel_type="tg_channel")
        app = create_app(db_path=target, tenants=[tenant], secret=SECRET, keys=KEYS,
                         clock=clock.now, transport_clock=clock.now)
        request = world.reserve_body(provider="telegram", settings={"__type": "telegram"})
        admitted = signed_admit(app, clock.now, request)
        assert admitted.status_code == 200, admitted.text
        attempt = admitted.json()["attempt_id"]
        step = {
            "phase": "step", "attempt_id": attempt, "seq": 1,
            "request": {"method": "POST", "host": "api.telegram.org", "path": "/sendMessage"},
            "prev_outcome": None,
        }
        assert signed_admit(app, clock.now, step).status_code == 200
        result = run_handoff(target, root, next_slot)
        assert result.exit_code == 1 and "guard_attempt in_flight" in result.output, result.output
        assert_unchanged(target)

        report = guard_journal.ReportRequest.model_validate(
            world.report_body(attempt, [{"seq": 1, "outcome": "ok", "ids": ["synthetic"]}]))
        with db.db:
            db.db.execute("BEGIN IMMEDIATE")
            code, receipt = guard_journal.record_report(db, tenant.slug, report, clock.now())
            assert (code, receipt["state"]) == (200, "published")
        [delivery] = db.deliveries(tenant.slug, world.slot.id)
        db.checkpoint(delivery, Result(state=State.PUBLISHED, external_ids=delivery.external_ids))

        reads = []
        original_drain = guard_journal.publisher_handoff_blocker

        subsequent_step = {**step, "seq": 2, "prev_outcome": "ok"}

        def verify_writer_excludes_postiz(store, slug, channel):
            for body in (request, subsequent_step):
                reply = signed_admit(app, clock.now, body)
                assert reply.status_code == 503 and reply.json()["code"] == "unavailable", reply.text
            reads.append((slug, channel))
            return original_drain(store, slug, channel)

        with monkeypatch.context() as patch:
            # Keep the real handler and SQLite writes while making the busy failure immediate.
            patch.setattr("content_factory.api.policy.Store", lambda path: Store(path, existing=True))
            patch.setattr(guard_journal, "publisher_handoff_blocker", verify_writer_excludes_postiz)
            assert run_handoff(target, root, next_slot).exit_code == 0
        assert reads == [(tenant.slug, TARGET)]
        for body in (request, subsequent_step):
            reply = signed_admit(app, clock.now, body)
            assert reply.status_code == 403 and "channel_owner:legacy_yourhelp" in reply.json()["reasons"], reply.text
        with pytest.raises(ValueError, match="publisher handoff"):
            db.begin_delivery(next_slot, TARGET)
        clock.at = next_slot.at
        write_json(root / "slots-state.json", {next_slot.caption: {"result": {"tgcamp": "synthetic"}}})
        result = run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)
        assert result.exit_code == 0, result.output
        for body in (request, subsequent_step):
            reply = signed_admit(app, clock.now, body)
            assert reply.status_code == 403 and "slot_outside_publisher_handoff" in reply.json()["reasons"], reply.text
        print("policy_admit_asgi signed_200=2 signed_503_writer=2 signed_403_owner=2 signed_403_cutoff=2 external=0")


@pytest.fixture(scope="session", autouse=True)
def legacy_input(pytestconfig):
    location = pytestconfig.getoption("--yourhelp-legacy-input")
    if location is None:
        return None
    files = {}
    for name, approved in LEGACY_INPUT_SHA256.items():
        try:
            content = (Path(location) / name).read_bytes()
        except OSError as exc:
            pytest.fail(f"required YourHelp input {name} is unavailable: {exc}")
        assert hashlib.sha256(content).hexdigest() == approved, f"YourHelp fixture SHA-256 mismatch: {name}"
        files[name] = content
    return files


@pytest.fixture
def legacy_modules(legacy_input, rehearsal, monkeypatch):
    if legacy_input is None:
        pytest.skip("requires the explicit --yourhelp-legacy-input profile")
    clock, _, root, *_ = rehearsal
    for name, content in legacy_input.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(content)
    patch =["patch", "--batch", "--fuzz=0", "-p1", "-i", str(ROOT / "ops/yourhelp-tgcamp-handoff.patch")]
    for options in (["--dry-run"], []):
        result = subprocess.run([*patch, *options], cwd=root, text=True, capture_output=True)
        assert result.returncode == 0 and "offset" not in result.stdout, (result.stdout, result.stderr)
    monkeypatch.syspath_prepend(str(root))
    with monkeypatch.context() as modules:
        for name in ("delivery", "autopost", "slots"):
            modules.delitem(sys.modules, name, raising=False)
        slots = importlib.import_module("slots")
        for name in ("delivery", "autopost", "slots"):
            # Track newly imported modules for cleanup at fixture teardown.
            modules.setitem(sys.modules, name, sys.modules.pop(name))
        adhoc_spec = importlib.util.spec_from_file_location("rehearsal_adhoc", root / "post-adhoc.py")
        adhoc = importlib.util.module_from_spec(adhoc_spec)
        adhoc_spec.loader.exec_module(adhoc)
        monkeypatch.setenv("CF_HANDOFF_FIXTURE_TOKEN", "synthetic-transport")
        monkeypatch.setenv("TG_BOT_TOKEN", "synthetic-transport")
        monkeypatch.delenv("TG_PAVEL_CHAT_ID", raising=False)

        class LegacyDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now().astimezone(tz)

        monkeypatch.setattr(slots.A, "datetime", LegacyDatetime)
        monkeypatch.setattr(slots, "time", SimpleNamespace(sleep=lambda _: None))
        yield slots, adhoc


@pytest.fixture
def transport(rehearsal, legacy_modules, monkeypatch, offline_http):
    _, _, root, target, *_ = rehearsal
    slots, _ = legacy_modules
    counters = Counter()

    def blocked(*args, **kwargs):
        counters["unexpected_external"] += 1
        pytest.fail("unregistered network or external handler")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(slots.os, "system", blocked)

    def verify_flock_held(path):
        with path.open() as check:
            with pytest.raises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def stub_payload(data, engine):
        assert data["chat_id"] == slots.TG_CAMP
        counters[engine, data["text"]] += 1
        return {"ok": True, "result": {"message_id": 100 + sum(counters.values())}}

    def factory(request):
        verify_flock_held(lock_file(target))
        return httpx.Response(200, json=stub_payload(json.loads(request.content), "factory"))

    def legacy(request, **kwargs):
        verify_flock_held(root / ".slots.lock")
        assert urlparse(request.full_url).hostname == "api.telegram.org"
        assert urlparse(request.full_url).path.endswith("/sendMessage")
        return BytesIO(json.dumps(stub_payload(json.loads(request.data), "legacy")).encode())

    offline_http.post("https://api.telegram.org/botsynthetic-transport/sendMessage").mock(side_effect=factory)
    monkeypatch.setattr(urllib.request, "urlopen", legacy)
    return counters


CDN = "https://media.test/"
LONG = "Synthetic paragraph. " * 60  # over the 1024-character caption limit, with a trailing space legacy strips
CONTENT_ROWS = {
    "reel": {"kind": "reel", "file": "reels/r1.mp4", "urls": [CDN + "r1.mp4"], "caption": "Shared words",
             "tg_caption": "Telegram words"},
    "reel, long text": {"kind": "reel", "file": "reels/r1.mp4", "urls": [CDN + "r1.mp4"], "caption": "Shared words",
                        "tg_caption": LONG},
    "one photo": {"kind": "photos", "urls": [CDN + "1.jpg"], "caption": "Shared words"},
    "photos": {"kind": "photos", "urls": [CDN + "2.jpg", CDN + "1.jpg", CDN + "3.mp4"], "caption": "Shared words",
               "tg_caption": " Telegram words\n"},
    "tg_urls": {"kind": "photos", "urls": [CDN + "1.jpg", CDN + "2.jpg"], "caption": "Shared words",
                "tg_urls": [CDN + "tg2.jpg", CDN + "tg1.jpg"]},
    "photos, long text": {"kind": "photos", "urls": [CDN + "1.jpg", CDN + "2.jpg"], "caption": LONG},
    "twelve photos": {"kind": "photos", "urls": [f"{CDN}{n}.jpg" for n in range(12)], "caption": "Shared words"},
    "text": {"kind": "photos", "urls": [], "caption": "Shared words", "tg_caption": ""},
}


def import_row(rehearsal, tmp_path, row):
    """One row through the real importer, with every channel still owned by legacy."""
    clock, tenant, root, *_ = rehearsal
    tenant.kind = TenantKind.CHARITY
    tenant.channel(TARGET).active_publisher = LEGACY
    for channel, channel_type in zip(tenant.channels, ("tg_channel", "fb_page", "ig"), strict=True):
        channel.type, channel.capabilities = channel_type, ["post", "carousel", "story", "reel"]
    tenant.schedule.daily_caps.update(reel=20, story=20)
    (root / "reels").mkdir(exist_ok=True)
    (root / "reels/r1.mp4").write_bytes(b"synthetic reel")
    item = {"id": "row", "at": (AT + timedelta(hours=1)).astimezone(KYIV).replace(tzinfo=None).isoformat(),
            "channels": ["fb", "ig", "tgcamp"], **row}
    write_json(root / "slots.json", [item])
    store = Store(tmp_path / "content.sqlite3")
    store.migrate()
    store.register(tenant)
    report = read_yourhelp(root / "slots.json", now=AT)
    process_report(tenant, "yourhelp", report, store=store)
    assert report.added == 1, report
    return store, item


def telegram_call(method, fields, files):
    """(method, text, [(type, URL or uploaded bytes)]) whichever wire format the sender chose."""
    def ref(value):
        return files[value.removeprefix("attach://")] if value.startswith("attach://") else value

    if method == "sendMediaGroup":
        media = fields["media"] if isinstance(fields["media"], list) else json.loads(fields["media"])
        assert not any("caption" in entry for entry in media[1:])
        return method, media[0].get("caption", ""), [(entry["type"], ref(entry["media"])) for entry in media]
    kind = {"sendPhoto": "photo", "sendVideo": "video"}.get(method)
    text = fields.get("caption", "") if kind else fields["text"]
    return method, text, [(kind, files[kind] if kind in files else fields[kind])] if kind else []


def telegram_wire(url, content_type, body):
    method = urlparse(url).path.rsplit("/", 1)[1]
    if content_type.startswith("application/json"):
        fields, files = json.loads(body), {}
    else:
        fields, files = {}, {}
        message = email.message_from_bytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        for part in message.get_payload():
            name = part.get_param("name", header="content-disposition")
            content = part.get_payload(decode=True)
            if part.get_filename():
                files[name] = content
            else:
                fields[name] = content.decode()
    assert str(fields["chat_id"]) == "-1000000000001"
    call = telegram_call(method, fields, files)
    messages = [{"message_id": n + 1} for n in range(max(1, len(call[2])))]
    return call, {"ok": True, "result": messages if method == "sendMediaGroup" else messages[0]}


@pytest.mark.parametrize("name", CONTENT_ROWS)
def test_telegram_gets_from_the_factory_what_legacy_would_send(rehearsal, legacy_modules, monkeypatch, tmp_path,
                                                               offline_http, name):
    clock, tenant, _, *_ = rehearsal
    slots, _ = legacy_modules
    sent = {"legacy": [], "factory": []}

    def legacy(request, **kwargs):
        call, reply = telegram_wire(request.full_url, request.get_header("Content-type"), request.data)
        sent["legacy"].append(call)
        return BytesIO(json.dumps(reply).encode())

    def factory(request):
        call, reply = telegram_wire(str(request.url), request.headers["content-type"], request.content)
        sent["factory"].append(call)
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(urllib.request, "urlopen", legacy)
    monkeypatch.setattr(slots, "video_meta", lambda path: {})

    def open_gate():  # the ownership gate of the handoff patch has its own tests
        pass

    open_gate.tgcamp_delivery = True
    monkeypatch.setattr(slots.A, "GUARD", open_gate)
    offline_http.post(url__startswith="https://api.telegram.org/botsynthetic-transport/").mock(side_effect=factory)
    store, item = import_row(rehearsal, tmp_path, CONTENT_ROWS[name])
    with store:
        slots.publish_channel(item, "tgcamp", slots.media_path(item), {}, None)
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher='factory' WHERE id=?", (TARGET,))
        clock.at = AT + timedelta(hours=1)
        report = tick(store, tenant, clock=clock.now, decision_clock=clock.now)
        assert (report.blocked, report.failed) == (0, 0), store.deliveries(tenant.slug)
        delivery, = store.deliveries(tenant.slug)
        assert (delivery.channel_id, delivery.state) == (TARGET, State.PUBLISHED), delivery
    if name == "one photo":  # the one accepted difference: a one-item album is the same post as sendPhoto
        assert [call[0] for call in sent["legacy"]] == ["sendMediaGroup"]
        sent["legacy"] = [("sendPhoto", *call[1:]) for call in sent["legacy"]]
    assert sent["factory"] == sent["legacy"]


@pytest.mark.parametrize("row", [
    *CONTENT_ROWS.values(),
    {"kind": "story", "urls": [CDN + "s1.jpg", CDN + "s2.jpg"], "caption": "Not shown"},
    {"kind": "story", "file": "reels/r1.mp4", "urls": [CDN + "s1.mp4"], "caption": "Not shown"},
    {"kind": "photos", "fb_feed_video": True, "urls": [CDN + "v.mp4", CDN + "v2.mp4"], "caption": "Shared words"},
])
def test_facebook_and_instagram_content_matches_the_legacy_senders(rehearsal, legacy_modules, monkeypatch, tmp_path, row):
    slots, _ = legacy_modules
    sent = {}

    def record(channel, text, media):
        sent[channel] = (text, [str(source) for source in media])
        return {}

    monkeypatch.setattr(slots.A, "fb_reel", lambda path, text: record("fb", text, [path]))
    monkeypatch.setattr(slots.A, "fb_photos", lambda urls, text: record("fb", text, urls))
    monkeypatch.setattr(slots, "fb_feed_video", lambda url, text: record("fb", text, [url]))
    monkeypatch.setattr(slots, "fb_story", lambda url, path: record("fb", "", [path if slots.is_video(url) else url]))
    monkeypatch.setattr(slots, "ig_story", lambda url, **kw: record("ig", "", [url]))
    monkeypatch.setattr(slots.A, "ig_post", lambda kind, urls, text, **kw: record(
        "ig", text, urls[:1] if kind == "reel" else urls))
    store, item = import_row(rehearsal, tmp_path, row)
    with store:
        slot, = store.slots("yourhelp")
        for channel in ("fb", "ig"):
            slots.publish_channel(item, channel, slots.media_path(item), {}, None)
            own = slot.for_channel(f"yourhelp-{channel}")
            assert (own.caption, [asset.source for asset in store.media(own)]) == sent[channel]


@pytest.mark.parametrize("channel", ["fb", "ig", "tgcamp"])
@pytest.mark.parametrize("row", [
    *CONTENT_ROWS.values(),
    {"kind": "story", "urls": [CDN + "s1.jpg", CDN + "s2.jpg"], "caption": "Shared words"},
    {"kind": "story", "file": "reels/r1.mp4", "urls": [CDN + "s1.mp4"], "caption": "Shared words"},
    {"kind": "photos", "fb_feed_video": True, "urls": [CDN + "v.mp4", CDN + "v2.mp4"], "caption": "Shared words"},
])
def test_shadow_expectation_is_what_legacy_hands_to_its_senders(rehearsal, legacy_modules, monkeypatch, tmp_path, row,
                                                                channel):
    """The match must not learn the legacy rules from the importer, so its own restatement is held to the original."""
    slots, _ = legacy_modules
    sent = []

    def record(text, media):
        sent.append((text, [str(source) for source in media]))
        return {}

    def telegram(method, data, files=None):
        _, text, media = telegram_call(method, data, files or {})
        record(text, [source for _, source in media])
        return [{"message_id": 1}] if method == "sendMediaGroup" else {"message_id": 1}

    monkeypatch.setattr(slots, "tg_api", telegram)
    monkeypatch.setattr(slots, "video_meta", lambda path: {})
    monkeypatch.setattr(slots.A, "fb_reel", lambda path, text: record(text, [path]))
    monkeypatch.setattr(slots.A, "fb_photos", lambda urls, text: record(text, urls))
    monkeypatch.setattr(slots, "fb_feed_video", lambda url, text: record(text, [url]))
    monkeypatch.setattr(slots, "fb_story", lambda url, path: record("", [path if slots.is_video(url) else url]))
    monkeypatch.setattr(slots, "ig_story", lambda url, **kw: record("", [url]))
    monkeypatch.setattr(slots.A, "ig_post", lambda kind, urls, text, **kw: record(
        text, urls[:1] if kind == "reel" else urls))
    store, item = import_row(rehearsal, tmp_path, row)
    with store:
        slots.publish_channel(item, channel, slots.media_path(item), {}, None)
    _, text, media = legacy_content(item, channel, Path(slots.A.HERE))
    # Telegram gets a long text as a message of its own before the media.
    assert (text, [source for _, source in media]) == (
        "".join(part for part, _ in sent), [source for _, sources in sent for source in sources])
    if channel == "tgcamp":  # the plan loader compares edits by the same rule
        content = slots.D._tgcamp_content(item)
        assert (content["текст"], [m if "://" in m else str(Path(slots.A.HERE) / m) for m in content["медиа"]]) == (
            text, [source for _, source in media])


@pytest.mark.parametrize("factory_publisher", ["telegram", "postiz"])
def test_both_publishers_through_entry_points(rehearsal, legacy_modules, transport, monkeypatch, tmp_path,
                                              offline_http, factory_publisher):
    clock, tenant, root, target, first, old, next_slot, final = rehearsal
    clock.at = first.at
    slots, adhoc = legacy_modules
    postiz = None
    if factory_publisher == "postiz":
        channel = tenant.channel(TARGET)
        channel.publisher, channel.external_id = "postiz", "synthetic-integration"
        tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG, channel.secret_ref
        monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
        monkeypatch.setenv("CF_POSTIZ_API_LIMIT", "30")
        postiz = FakePostiz(offline_http, {channel.external_id: "telegram"}, clock.now())

        def fake_postiz_worker(post):
            wire = postiz.requests("POST", "/posts")[-1].body["posts"][0]
            message = wire["value"][0]["content"]
            reserve = ReserveRequest.model_validate({
                "phase": "reserve", "org": ORG,
                "integration": {"id": post["integration"]["id"], "providerIdentifier": "telegram",
                                "internalId": "synthetic-chat"},
                "post": {"id": post["id"], "organizationId": ORG, "publishDate": post["publishDate"],
                         "state": post["state"], "creationMethod": "API"},
                "method": "post", "payload": {"posts": [{"message": message, "settings": wire["settings"],
                                                        "media": []}]},
                "temporal": None, "guard_flags": [],
            })
            with Store(target, existing=True) as db:
                decision = decide(db, {ORG: tenant}, reserve, clock.now, key_id=ORG)
                assert decision.allow, decision.reasons
                step = StepRequest.model_validate({
                    "phase": "step", "attempt_id": decision.attempt_id, "seq": 1,
                    "request": {"method": "POST", "host": "api.telegram.org", "path": "/sendMessage"},
                    "prev_outcome": None,
                })
                decision = decide_step(db, {ORG: tenant}, step, clock.now, key_id=ORG)
                assert decision.allow, decision.reasons
                with httpx.Client(trust_env=False) as client:
                    reply = client.post("https://api.telegram.org/botsynthetic-transport/sendMessage",
                                        json={"chat_id": slots.TG_CAMP, "text": message}).json()
                report = guard_journal.ReportRequest.model_validate({
                    "attempt_id": decision.attempt_id,
                    "steps": [{"seq": 1, **step.request.model_dump(), "outcome": "ok", "status": 200,
                               "ids": [str(reply["result"]["message_id"])]}],
                    "result": "ok", "error_class": None, "error_message": None, "release": None,
                    "releases": [], "continuation": None,
                })
                with db.db:
                    db.db.execute("BEGIN IMMEDIATE")
                    status, outcome = guard_journal.record_report(db, tenant.slug, report, clock.now())
                    assert (status, outcome["state"]) == (200, "published")
            postiz.run_workflow(post["id"])

        postiz.on_workflow_start = fake_postiz_worker

    tenants_root = tmp_path / "tenants"
    (tenants_root / "yourhelp").mkdir(parents=True)
    write_json(tenants_root / "yourhelp" / "tenant.yaml", tenant.model_dump(mode="json", by_alias=True))
    (tenants_root / "yourhelp" / "policy.md").write_text("Synthetic rehearsal policy.\n", encoding="utf-8")
    run_real_tick = cli.run_tick
    monkeypatch.setattr(cli, "run_tick",
                        lambda *a, **kw: run_real_tick(*a, clock=clock.now, decision_clock=clock.now, **kw))

    def factory_tick():
        if postiz is not None:
            postiz.now = clock.now()
        checkpoint = Store.checkpoint

        def guarded_checkpoint(store, delivery, result):
            if delivery.channel_id == TARGET and result.state in (State.ACCEPTED, State.PUBLISHED):
                with lock_file(target).open() as lock:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return checkpoint(store, delivery, result)

        with monkeypatch.context() as patch:
            patch.setattr(Store, "checkpoint", guarded_checkpoint)
            result = CliRunner().invoke(cli.app, ["--db", str(target), "--tenants-root", str(tenants_root),
                                                 "tick", "--tenant", "yourhelp"])
        assert result.exit_code == 0, (result.output, result.exception)

    def legacy_tick():
        # Verify the same flock is still held at durable confirmed journal append.
        append = slots.D.append_jsonl

        def guarded_append(path, entry):
            if entry.get("ch") == "tgcamp" and entry.get("event") == "confirmed":
                with slots_path.open() as lock:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return append(path, entry)

        with monkeypatch.context() as patch:
            patch.setattr(slots.D, "append_jsonl", guarded_append)
            slots.main()

    slots_path = root / ".slots.lock"
    neighbors = ["yourhelp-fb", "yourhelp-ig"]
    with Store(target) as store:
        historical = first.model_copy(update={"id": "terminal-neighbor", "at": AT - timedelta(days=1),
                                               "channel_ids": neighbors})
        store.add_slot(historical)
        for channel in neighbors:
            receipt = store.begin_delivery(historical, channel)
            store.checkpoint(receipt, Result(state=State.PUBLISHED, external_ids={"id": f"receipt-{channel}"}))
        receipts_before = store.deliveries(tenant.slug, historical.id)

    legacy_tick()
    factory_tick()
    legacy_tick()
    factory_tick()
    assert transport == {("factory", first.caption): 1}

    before = json.loads((root / "slots-state.json").read_text())
    assert before["expired"]["status"] == "missed"
    clock.at = AT
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    assert_unchanged(target, owner=LEGACY, audits=1)
    # A repeat already queued by legacy still cannot cross the new time boundary.
    plan = json.loads((root / "slots.json").read_text())
    old_item = next(item for item in plan if item["id"] == old.caption)
    old_item["at"] = next_slot.at.astimezone(KYIV).replace(tzinfo=None).isoformat()
    write_json(root / "slots.json", plan)
    with Store(target) as db:
        db.revise(tenant.slug, old.id, caption=None, at=next_slot.at)
    old_record = {}
    slots.D.start(old_record, old_item, ["tgcamp"], next_slot.at, next_slot.at, slots.A.HERE)
    before[old.caption] = old_record
    write_json(root / "slots-state.json", before)

    clock.at = next_slot.at
    factory_tick()
    legacy_tick()
    legacy_tick()
    factory_tick()
    assert transport == {("factory", first.caption): 1, ("legacy", next_slot.caption): 1}
    state = json.loads((root / "slots-state.json").read_text())
    assert state[old.caption]["delivery"]["channels"]["tgcamp"]["attempts"] == 0
    assert state[next_slot.caption]["delivery"]["channels"]["tgcamp"]["status"] == "confirmed"

    spec = root / "adhoc-spec.json"
    write_json(spec, {"channels": ["tgcamp"], "kind": "photos", "caption": "manual"})
    assert adhoc.main([str(spec)]) == 1
    with monkeypatch.context() as patch:
        patch.setenv("TG_PAVEL_CHAT_ID", slots.TG_CAMP)
        slots.A.tg("notification must never reach tgcamp")

    result = run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)
    assert result.exit_code == 0, result.output
    assert_unchanged(target, audits=2)
    # Moving an excluded old slot forward does not attach it to the new owner.
    with Store(target) as store:
        store.revise(tenant.slug, old.id, caption=None, at=final.at + timedelta(minutes=1))
    clock.at = final.at
    legacy_tick()
    factory_tick()
    clock.at += timedelta(minutes=2)
    legacy_tick()
    factory_tick()
    assert transport == {("factory", first.caption): 1, ("legacy", next_slot.caption): 1,
                         ("factory", final.caption): 1}
    assert [row["id"] for row in map(json.loads, (root / "posted.jsonl").read_text().splitlines())
            if row["event"] == "confirmed"] == [next_slot.caption]
    with Store(target) as store:
        assert store.deliveries(tenant.slug, historical.id) == receipts_before
        assert [store.active_publisher(tenant.slug, channel) for channel in neighbors] == [LEGACY, LEGACY]
        assert [store.deliveries(tenant.slug, slot.id)[0].state for slot in (first, final)] == [State.PUBLISHED] * 2
        assert not store.deliveries(tenant.slug, next_slot.id)
        assert not store.deliveries(tenant.slug, old.id)
        audit = [json.loads(r[0]) for r in store.db.execute(
            "SELECT details FROM event_log WHERE event='active_publisher_changed' ORDER BY rowid")]
        assert [(a["expected"], a["from"], a["to"], a["next_slot_id"], a["starts_at"]) for a in audit] == [
            (FACTORY, FACTORY, LEGACY, next_slot.id, utc_text(next_slot.at)),
            (LEGACY, LEGACY, FACTORY, final.id, utc_text(final.at)),
        ]
        assert all(any(h["slot_id"] == old.id for h in a["held_slots"]) for a in audit)
    if postiz is not None:
        assert len(postiz.workflows) == 2
    print(f"adapter={factory_publisher} cli_transfers=2 factory_initial=1 legacy_transfer=1 factory_transfer=1 "
          "neighbors=2 receipts=2 audit=2 old=0 repeats=0 expired=0 manual=0 external=0")


def test_legacy_retries_wait_for_db_and_queue_cannot_send_tgcamp(rehearsal, legacy_modules, transport, monkeypatch):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    assert run_handoff(target, root, next_slot).exit_code == 0
    clock.at = next_slot.at
    copied_root = root.with_name("copied-root")
    copied_root.mkdir()
    copied_db = target.with_name("copied.sqlite3")
    backup(target, copied_db)
    wrong_lock_path = copied_root / ".slots.lock"
    with slots.D.try_lock(wrong_lock_path) as wrong_lock:
        assert not slots.D.tgcamp_allowed(wrong_lock, wrong_lock_path, next_slot.caption, next_slot.at)
    lock_path = root / ".slots.lock"
    with slots.D.try_lock(lock_path) as lock:
        assert slots.D.tgcamp_allowed(lock, lock_path, next_slot.caption, next_slot.at)
        with monkeypatch.context() as patch:
            patch.setenv("CF_DB", str(copied_db))
            assert not slots.D.tgcamp_allowed(lock, lock_path, next_slot.caption, next_slot.at)
    item = next(i for i in json.loads((root / "slots.json").read_text()) if i["id"] == next_slot.caption)
    entry, queue_retry = {}, dict(item)
    slots.D.start(entry, item, ["tgcamp"], next_slot.at, next_slot.at, slots.A.HERE)
    entry["delivery"]["channels"]["tgcamp"]["attempts"] = 1
    slots.D.start(queue_retry, queue_retry, ["tgcamp"], next_slot.at, next_slot.at, slots.A.HERE)
    write_json(root / "slots-state.json", {item["id"]: entry})
    write_json(root / "queue.json", {"items": [dict(item, status="pending"), queue_retry]})
    saved = target.with_suffix(".offline")
    target.rename(saved)
    slots.main()
    slots.A.main()
    assert not target.exists()
    assert not transport
    state = json.loads((root / "slots-state.json").read_text())
    retry = state[item["id"]]["delivery"]["channels"]["tgcamp"]
    assert (retry["status"], retry["attempts"]) == ("retrydue", 1)
    assert json.loads((root / "queue.json").read_text())["items"][1]["delivery"]["channels"]["tgcamp"]["attempts"] == 0
    saved.rename(target)
    slots.main()
    slots.A.main()
    slots.main()
    assert transport == {("legacy", next_slot.caption): 1}


class Loader:
    """The real intake/push-slots.sh; only sudo is a stub that maps the runtime directory to the synthetic root."""

    def __init__(self, tmp_path, root, script):
        self.root, self.script = root, script
        home, bin_dir = tmp_path / "home", tmp_path / "bin"
        self.canon = home / "www/yourhelp/autopost/slots.json"
        self.canon.parent.mkdir(parents=True)
        bin_dir.mkdir()
        self.ready, self.go, hook = tmp_path / "ready", tmp_path / "go", tmp_path / "hook.py"
        # Pauses the installer just before its atomic replace, while it holds the lock.
        hook.write_text("\n".join([
            "import os, pathlib, time",
            "_replace = os.replace",
            "def paused(*args):",
            f"    pathlib.Path({str(self.ready)!r}).touch()",
            "    deadline = time.monotonic() + 20",
            f"    while not pathlib.Path({str(self.go)!r}).exists() and time.monotonic() < deadline:",
            "        time.sleep(0.01)",
            "    _replace(*args)",
            "os.replace = paused",
        ]), encoding="utf-8")
        # Like sudo, the stub drops the environment; only what the script passes through `env` survives.
        prefix = f"exec(open({str(hook)!r}).read()); sys.exit("
        # Fails only the directory fsync that follows the atomic replace.
        broken = "\n".join([
            "import os, stat",
            "_fsync = os.fsync",
            "def failing(fd):",
            "    if stat.S_ISDIR(os.fstat(fd).st_mode):",
            "        raise OSError('directory fsync failed')",
            "    _fsync(fd)",
            "os.fsync = failing",
        ])
        fault = f"exec({broken!r}); sys.exit("
        stub = bin_dir / "sudo"
        stub.write_text("\n".join([
            f"#!{sys.executable}",
            "import os, sys",
            f"args = [a.replace({RUNTIME!r}, {str(root)!r}) for a in sys.argv[2:]]",
            "if os.environ.get('PAUSE'):",
            f"    args = [a.replace('sys.exit(', {prefix!r}) for a in args]",
            "if os.environ.get('SYNC_FAULT'):",
            f"    args = [a.replace('sys.exit(', {fault!r}) for a in args]",
            "os.execve('/usr/bin/env', ['env', *args], {'PATH': '/usr/bin:/bin'})",
        ]), encoding="utf-8")
        stub.chmod(0o700)
        self.env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    def start(self, plan, *, config=None, pause=False, sync_fault=False):
        self.canon.write_text(plan if isinstance(plan, str) else json.dumps(plan), encoding="utf-8")
        env = dict(self.env)
        if config:
            env["CF_YOURHELP_HANDOFF_CONFIG"] = str(config)
        if pause:
            env["PAUSE"] = "1"
        if sync_fault:
            env["SYNC_FAULT"] = "1"
        return subprocess.Popen(["bash", str(self.script)], env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def push(self, plan, *, config=None, sync_fault=False):
        process = self.start(plan, config=config, sync_fault=sync_fault)
        out, err = process.communicate(timeout=30)
        return SimpleNamespace(code=process.returncode, out=out, err=err)

    def bytes(self):
        return (self.root / "slots.json").read_bytes()

    def plan(self):
        return json.loads(self.bytes())


@pytest.fixture
def loader(rehearsal, legacy_modules, tmp_path):
    root = rehearsal[2]
    return Loader(tmp_path, root, root / "intake/push-slots.sh")


def moved(plan, ident, at="2026-12-21T14:25:00"):
    return [dict(row, at=at) if row["id"] == ident else row for row in plan]


def config_of(tmp_path):
    return tmp_path / "legacy" / CONFIG


def test_old_loader_replaces_the_plan_under_a_held_lock(rehearsal, loader, legacy_input, tmp_path):
    _, _, root, _, _, _, next_slot, _ = rehearsal
    old = tmp_path / "old-push-slots.sh"
    old.write_bytes(legacy_input["intake/push-slots.sh"])
    loader.script = old
    before = loader.bytes()
    with (root / ".slots.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = loader.push(moved(loader.plan(), next_slot.caption))
    assert result.code == 0, result.err
    assert loader.bytes() != before


def test_loader_keeps_bytes_while_the_slot_lock_is_held(rehearsal, loader):
    _, _, root, _, _, _, next_slot, _ = rehearsal
    before = loader.bytes()
    with (root / ".slots.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = loader.push(moved(loader.plan(), next_slot.caption))
        assert result.code == 75 and "план ок" not in result.out, (result.out, result.err)
        assert loader.bytes() == before


def test_loader_first_then_the_command_refuses(rehearsal, loader):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    before = loader.bytes()
    process = loader.start(moved(loader.plan(), next_slot.caption), pause=True)
    try:
        deadline = datetime.now() + timedelta(seconds=15)
        while not loader.ready.exists():
            assert process.poll() is None and datetime.now() < deadline, "loader did not reach the replace"
        busy = run_handoff(target, root, next_slot)
        assert busy.exit_code == 1 and "lock is busy: .slots.lock" in busy.output, busy.output
        assert loader.bytes() == before
    finally:
        loader.go.touch()
        out, err = process.communicate(timeout=30)
    assert process.returncode == 0 and loader.bytes() != before, (out, err)
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "differs from the legacy plan" in result.output, result.output
    assert_unchanged(target)


def test_command_first_then_conflicting_update_is_refused_and_legacy_sends_once(
        rehearsal, loader, legacy_modules, tmp_path, monkeypatch, request):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    conflicting = moved(loader.plan(), next_slot.caption)
    before = loader.bytes()
    original_event = Store._event

    def while_the_command_holds_the_lock(self, *args, **kwargs):
        original_event(self, *args, **kwargs)
        result = loader.push(conflicting, config=config_of(tmp_path))
        assert result.code == 75, (result.out, result.err)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_event", while_the_command_holds_the_lock)
        result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    refused = loader.push(conflicting, config=config_of(tmp_path))
    assert refused.code == 2 and "согласуйте SQLite" in refused.err, (refused.out, refused.err)
    assert loader.bytes() == before
    transport = request.getfixturevalue("transport")  # it forbids subprocesses, so it starts after the loader
    slots, _ = legacy_modules
    clock.at = next_slot.at
    slots.main()
    slots.main()
    assert transport == {("legacy", next_slot.caption): 1}


@pytest.mark.parametrize("change", ["move", "move before boundary", "remove", "hold", "drop channel"])
def test_after_handoff_the_loader_refuses_to_diverge_from_sqlite(rehearsal, loader, tmp_path, change):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    assert run_handoff(target, root, next_slot).exit_code == 0
    plan, before, ident = loader.plan(), loader.bytes(), next_slot.caption
    row = next(i for i in plan if i["id"] == ident)
    if change == "move":
        plan = moved(plan, ident)
    elif change == "move before boundary":
        plan = moved(plan, ident, "2026-12-20T10:00:00")
    elif change == "remove":
        plan.remove(row)
    elif change == "hold":
        row["ask"] = True
    else:
        row["channels"] = ["fb"]
    result = loader.push(plan, config=config_of(tmp_path))
    assert result.code == 2 and "план не изменён" in result.err, (result.out, result.err)
    assert loader.bytes() == before


@pytest.mark.parametrize("owner", [LEGACY, FACTORY])
def test_after_handoff_compatible_and_neighbor_edits_install_and_repeat(rehearsal, loader, tmp_path, request, owner):
    _, _, root, target, _, _, next_slot, final = rehearsal
    if owner == LEGACY:  # it sends from the plan, so the new words reach the channel
        assert run_handoff(target, root, next_slot).exit_code == 0
        slot, words = next_slot, {"caption": "new words"}
    else:  # the factory sends the words it imported, so only the other channels may get new ones
        assert request.getfixturevalue("legacy_owned")().exit_code == 0
        slot, words = final, {"caption": "new words", "tg_caption": final.caption}
    plan = loader.plan()
    next(i for i in plan if i["id"] == slot.caption).update(words, channels=["fb", "tgcamp"])
    plan.append({"id": "neighbor", "at": "2026-12-21T16:00:00", "kind": "photos", "channels": ["fb", "ig"]})
    (root / "slots.json").chmod(0o640)
    for _ in range(2):
        result = loader.push(plan, config=config_of(tmp_path))
        assert result.code == 0 and "план ок: 6" in result.out, (result.out, result.err)
        assert loader.bytes() == loader.canon.read_bytes()
        assert (root / "slots.json").stat().st_mode & 0o777 == 0o640
    assert not list(root.glob(".slots.json.*"))


def test_loss_of_env_or_another_database_does_not_relax_the_loader(rehearsal, loader, legacy_modules, tmp_path,
                                                                  monkeypatch):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    stale = tmp_path / "stale.sqlite3"
    backup(target, stale)  # migrated, same channel, no handoff record
    other = tmp_path / "other.json"
    write_json(other, {"cf_db": str(stale), "legacy_root": str(root)})
    other.chmod(0o600)
    assert run_handoff(target, root, next_slot).exit_code == 0
    before, plan = loader.bytes(), moved(loader.plan(), next_slot.caption)
    for config, reason in ((None, "согласуйте SQLite"), (other, "CF_YOURHELP_HANDOFF_CONFIG must be")):
        result = loader.push(plan, config=config)
        assert result.code == 2 and reason in result.err, (result.out, result.err)
    assert loader.bytes() == before
    monkeypatch.delenv("CF_DB")
    monkeypatch.delenv("CF_YOURHELP_HANDOFF_CONFIG")
    lock_path = root / ".slots.lock"
    with slots.D.try_lock(lock_path) as lock:
        assert slots.D.tgcamp_allowed(lock, lock_path, next_slot.caption, next_slot.at)
        monkeypatch.setenv("CF_YOURHELP_HANDOFF_CONFIG", str(other))
        assert not slots.D.tgcamp_allowed(lock, lock_path, next_slot.caption, next_slot.at)


def test_loader_installs_before_the_first_handoff_and_requires_the_fixed_configuration(rehearsal, loader):
    _, _, root, _, _, _, next_slot, _ = rehearsal
    result = loader.push(moved(loader.plan(), next_slot.caption))
    assert result.code == 0, result.err
    before = loader.bytes()
    (root / CONFIG).unlink()
    refused = loader.push(moved(loader.plan(), next_slot.caption, "2026-12-21T14:30:00"))
    assert refused.code == 2 and "план не изменён" in refused.err, (refused.out, refused.err)
    assert loader.bytes() == before


def test_refused_command_does_not_change_the_loader_mode(rehearsal, loader, monkeypatch):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    original_event, saved_at = Store._event, clock.at

    def become_due_after_the_audit(self, *args, **kwargs):
        original_event(self, *args, **kwargs)
        clock.at = next_slot.at

    files = sorted(path.name for path in root.iterdir())
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_event", become_due_after_the_audit)
        result = run_handoff(target, root, next_slot)
    assert result.exit_code == 1 and "became due" in result.output, result.output
    clock.at = saved_at
    assert_unchanged(target)
    assert sorted(path.name for path in root.iterdir()) == files
    result = loader.push(moved(loader.plan(), next_slot.caption))
    assert result.code == 0, result.err


def test_new_mixed_slot_serves_neighbors_and_holds_tgcamp_until_sqlite_has_it(rehearsal, loader, legacy_modules,
                                                                             monkeypatch, request):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    assert run_handoff(target, root, next_slot).exit_code == 0
    added, row = scheduled("mixed-new", next_slot.at + timedelta(minutes=5))
    row.update(channels=["fb", "ig", "tgcamp"], urls=[])  # no photos: tgcamp sends plain text to the stub
    result = loader.push([*loader.plan(), row])
    assert result.code == 0 and "план ок" in result.out, (result.out, result.err)
    transport = request.getfixturevalue("transport")  # after the loader: it forbids subprocesses
    slots, _ = legacy_modules
    sent = Counter()
    monkeypatch.setattr(slots.A, "fb_photos", lambda *a, **kw: sent.update(["fb"]) or {"id": "fb"})
    monkeypatch.setattr(slots.A, "ig_post", lambda *a, **kw: sent.update(["ig"]) or {"id": "ig"})
    clock.at = added.at
    slots.main()
    slots.main()
    assert sent == {"fb": 1, "ig": 1}
    assert transport == {("legacy", next_slot.caption): 1}
    record = json.loads((root / "slots-state.json").read_text())["mixed-new"]["delivery"]["channels"]["tgcamp"]
    assert record["attempts"] == 0
    with Store(target) as db:
        db.add_slot(added)
    slots.main()
    assert sent == {"fb": 1, "ig": 1}
    assert transport == {("legacy", next_slot.caption): 1, ("legacy", "mixed-new"): 1}


def test_boundary_slot_cannot_move_under_either_owner(rehearsal):
    clock, tenant, root, target, _, _, next_slot, final = rehearsal
    assert run_handoff(target, root, next_slot).exit_code == 0

    def check(boundary, neighbor):
        with Store(target) as db:
            with pytest.raises(ValueError, match="selected handoff slot"):
                db.revise(tenant.slug, boundary.id, caption=None, at=boundary.at + timedelta(minutes=1))
            assert db.get_slot(tenant.slug, boundary.id).at == boundary.at
            assert db.revise(tenant.slug, boundary.id, caption="new words", at=boundary.at).caption == "new words"
            db.revise(tenant.slug, neighbor.id, caption=None, at=neighbor.at + timedelta(minutes=1))
            db.revise(tenant.slug, neighbor.id, caption=None, at=neighbor.at)

    check(next_slot, final)
    clock.at = next_slot.at
    write_json(root / "slots-state.json", {next_slot.caption: {"result": {"tgcamp": "synthetic"}}})
    result = run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)
    assert result.exit_code == 0, result.output
    check(final, next_slot)  # the previous boundary is free again
    with Store(target) as db:
        db.cancel(tenant.slug, final.id)


def test_optional_status_listing_cannot_hide_a_successful_install(rehearsal, loader):
    _, _, root, _, _, _, next_slot, _ = rehearsal
    (root / "slots-state.json").write_text("{", encoding="utf-8")
    result = loader.push(moved(loader.plan(), next_slot.caption))
    assert result.code == 0 and "статус не прочитан" in result.err, (result.out, result.err)
    assert loader.bytes() == loader.canon.read_bytes()


def test_unconfirmed_durability_stays_distinct(rehearsal, loader):
    _, _, _, _, _, _, next_slot, _ = rehearsal
    result = loader.push(moved(loader.plan(), next_slot.caption), sync_fault=True)
    assert result.code == 74 and "план ок" not in result.out, (result.out, result.err)
    assert loader.bytes() == loader.canon.read_bytes()


@pytest.mark.parametrize("bad", ["{", "{}", '[{"id": "a"}]', "duplicate", "channel", "missing lock", "symlink lock"])
def test_loader_refuses_invalid_input_and_unsafe_lock(rehearsal, loader, bad):
    _, _, root, *_ = rehearsal
    before, plan, lock = loader.bytes(), loader.plan(), root / ".slots.lock"
    if bad == "duplicate":
        plan = plan + plan[:1]
    elif bad == "channel":
        plan[0]["channels"] = ["x"]
    elif bad.endswith("lock"):
        lock.unlink()
        if bad == "symlink lock":
            lock.symlink_to(root / ".queue.lock")
    else:
        plan = bad
    result = loader.push(plan)
    assert result.code == 2 and "план ок" not in result.out, (result.out, result.err)
    assert loader.bytes() == before
    if bad == "missing lock":
        assert not lock.exists()


@pytest.mark.parametrize("closed_by", ["missed", "cancelled"])
@pytest.mark.parametrize(("table", "state"), [
    ("delivery", "deferred"), ("delivery", "submitting"), ("delivery", "accepted"), ("delivery", "unknown"),
    ("attempt", "sent"), ("attempt", "reserved"), ("attempt", "unknown"),
    ("guard_attempt", "in_flight"), ("guard_attempt", "unknown"),
])
def test_only_a_deferred_delivery_of_a_closed_slot_lets_the_handoff_through(rehearsal, closed_by, table, state):
    _, tenant, root, target, first, _, next_slot, _ = rehearsal
    with Store(target) as store:
        if table == "guard_attempt":
            guard_attempt(store, first, state)
        elif table == "attempt":
            with store.db:
                store.db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,'send',?,?,?)",
                                 (tenant.slug, first.id, TARGET, "old-attempt", "old-post", state,
                                  utc_text(AT), utc_text(AT)))
        else:
            store.begin_delivery(first, TARGET)
            with store.db:
                store.db.execute("UPDATE delivery SET state=?,next_attempt_at=?",
                                 (state, utc_text(AT) if state == "deferred" else None))
        store.miss(first) if closed_by == "missed" else store.cancel(tenant.slug, first.id)
    result = run_handoff(target, root, next_slot)
    if state == "deferred":
        assert result.exit_code == 0, result.output
        assert_unchanged(target, owner=LEGACY, audits=1)
    else:
        assert result.exit_code == 1 and f"{table} {state}" in result.output, result.output
        assert_unchanged(target)


@pytest.mark.parametrize("closed_by", ["missed", "cancelled"])
def test_legacy_never_sends_a_closed_slot_with_a_deferred_delivery(rehearsal, legacy_modules, transport, closed_by):
    clock, tenant, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    early, early_item = scheduled("deferred-early", clock.at - timedelta(minutes=30))
    later, later_item = scheduled("deferred-later", next_slot.at + timedelta(minutes=1))
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), early_item, later_item])
    with Store(target) as store:
        for slot in (early, later):
            store.add_slot(slot)
            store.defer(store.begin_delivery(slot, TARGET), at=clock.at, error="429")
            store.miss(slot) if closed_by == "missed" else store.cancel(tenant.slug, slot.id)
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    clock.at = later.at
    slots.main()
    slots.main()
    assert transport == {("legacy", next_slot.caption): 1}


@pytest.mark.parametrize("expected,owner", [(FACTORY, LEGACY), (LEGACY, FACTORY)])
def test_command_reports_and_audits_later_slots_known_to_one_side(rehearsal, expected, owner):
    clock, tenant, root, target, _, _, selected, final = rehearsal
    if expected == LEGACY:
        assert run_handoff(target, root, selected).exit_code == 0
        write_json(root / "slots-state.json", {selected.caption: {"result": {"tgcamp": "receipt"}}})
        clock.at, selected = selected.at, final
    later = selected.at + timedelta(hours=1)
    factory_only, _ = scheduled("factory-only", later)
    legacy_only, legacy_item = scheduled("legacy-only", later)
    shared, shared_item = scheduled("both-sides", later)
    cancelled, _ = scheduled("cancelled-later", later)
    manual, manual_item = scheduled("manual-later", later)
    with Store(target) as store:
        for slot in (factory_only, shared, cancelled):
            store.add_slot(slot)
        store.cancel(tenant.slug, cancelled.id)
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), legacy_item, shared_item, dict(manual_item, ask=True)])
    result = run_handoff(target, root, selected, expected=expected, owner=owner)
    assert result.exit_code == 0, result.output
    with Store(target) as store:
        assert store.active_publisher(tenant.slug, TARGET) == owner
        audit = json.loads(store.db.execute("""SELECT details FROM event_log
            WHERE event='active_publisher_changed' ORDER BY rowid DESC""").fetchone()[0])
    for source, slot in (("factory", factory_only), ("legacy", legacy_only)):
        assert f"only in {source}: slot {slot.id} at {utc_text(later)}" in result.output, result.output
    assert not any(slot.id in result.output for slot in (shared, cancelled, manual))
    assert sorted((row["source"], row["slot_id"], row["at"]) for row in audit["unmatched_slots"]) == [
        ("factory", factory_only.id, utc_text(later)), ("legacy", legacy_only.id, utc_text(later))]


@pytest.mark.parametrize("expected,owner", [(FACTORY, LEGACY), (LEGACY, FACTORY)])
@pytest.mark.parametrize("position", ["later in both", "before the boundary in the plan", "before the boundary in SQLite"])
@pytest.mark.parametrize("way_out", ["move back", "cancel"])
def test_a_slot_moved_in_one_plan_blocks_the_handoff_in_either_direction(rehearsal, expected, owner, position, way_out):
    clock, tenant, root, target, _, _, selected, final = rehearsal
    if expected == LEGACY:
        assert run_handoff(target, root, selected).exit_code == 0
        write_json(root / "slots-state.json", {selected.caption: {"result": {"tgcamp": "receipt"}}})
        clock.at, selected = selected.at, final
    planned_at = selected.at + timedelta(minutes=-5 if position == "before the boundary in the plan" else 5)
    moved_to = selected.at + timedelta(minutes=-5 if position == "before the boundary in SQLite" else 10)
    slot, item = scheduled("moved-slot", planned_at)
    with Store(target) as store:
        store.add_slot(slot)
        store.revise(tenant.slug, slot.id, caption=None, at=moved_to)
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), item])
    before = db_dump(target)
    result = run_handoff(target, root, selected, expected=expected, owner=owner)
    assert result.exit_code == 1 and f"{slot.id}: time" in result.output, result.output
    assert "cf slot move" in result.output and "cf slot cancel" in result.output, result.output
    assert slot.caption not in result.output
    assert db_dump(target) == before
    with Store(target) as store:
        if way_out == "cancel":
            store.cancel(tenant.slug, slot.id)
        else:
            store.revise(tenant.slug, slot.id, caption=None, at=planned_at)
    result = run_handoff(target, root, selected, expected=expected, owner=owner)
    if way_out == "move back" and planned_at < selected.at:  # agreed again, but now it is the next slot to resolve
        assert result.exit_code == 1 and "must be resolved first" in result.output, result.output
        assert "time" not in result.output and "cf slot move" not in result.output, result.output
    else:
        assert result.exit_code == 0, result.output


@pytest.mark.parametrize("change", [
    {"caption": "Changed words"}, {"tg_caption": "Changed words"}, {"urls": ["https://media.test/1.jpg"]},
    {"kind": "story", "urls": ["https://media.test/1.jpg"]}, {"kind": "reel", "file": "reels/r1.mp4"}, {"ask": True},
])
def test_a_difference_that_loses_no_slot_lets_the_rollback_through(rehearsal, change):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    (root / "reels").mkdir()
    (root / "reels/r1.mp4").write_bytes(b"synthetic reel")
    slot, item = scheduled("edited-slot", next_slot.at + timedelta(minutes=5))
    with Store(target) as store:
        store.add_slot(slot)
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), item | change])
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    assert_unchanged(target, owner=LEGACY, audits=1)


@pytest.mark.parametrize("held", [False, True])
def test_after_the_rollback_legacy_sends_its_own_words_once(rehearsal, legacy_modules, transport, held):
    clock, _, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    slot, item = scheduled("edited-slot", next_slot.at + timedelta(minutes=5))
    with Store(target) as store:
        store.add_slot(slot)
    plan = root / "slots.json"
    rows, item["caption"] = json.loads(plan.read_text()), "Changed words"
    write_json(plan, [*rows, item | {"ask": held}])
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    clock.at = slot.at
    slots.main()
    assert transport["legacy", "Changed words"] == (not held)
    write_json(plan, [*rows, item])  # the approval lifts the hold
    slots.main()
    slots.main()
    assert transport == {("legacy", next_slot.caption): 1, ("legacy", "Changed words"): 1}


@pytest.mark.parametrize("handed", [False, True])
def test_loader_lists_tgcamp_rows_missing_from_sqlite(rehearsal, loader, handed):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    if handed:
        assert run_handoff(target, root, next_slot).exit_code == 0
    assert "нет в SQLite" not in loader.push(loader.plan()).err
    _, row = scheduled("not-imported", next_slot.at + timedelta(minutes=5))
    neighbor = {"id": "neighbor", "at": "2026-12-21T16:00:00", "kind": "photos", "channels": ["fb", "ig"]}
    for _ in range(2):  # the second push installs identical bytes and still warns
        result = loader.push([*loader.plan()[:5], row, neighbor])
        assert result.code == 0 and "план ок: 7" in result.out, (result.out, result.err)
        [line] = [line for line in result.err.splitlines() if "нет в SQLite" in line]
        assert "not-imported" in line and "12:25" in line, line


def add_held(root, at):
    """Legacy rows for one time: tgcamp only, all three channels, tgcamp only.

    A held attempt saves nothing. The mixed row's FB attempt puts the first row on disk with it; the last row stays
    unsaved, so legacy later reports it through the "missed" path."""
    saved, saved_item = scheduled("saved-held", at)
    mixed, mixed_item = scheduled("mixed-held", at)
    mixed_item.update(channels=["fb", "ig", "tgcamp"], urls=[])
    unsaved, unsaved_item = scheduled("last-held", at)
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), saved_item, mixed_item, unsaved_item])
    return saved, mixed, unsaved


def tgcamp_record(root, slot):
    return json.loads((root / "slots-state.json").read_text())[slot.caption]["delivery"]["channels"]["tgcamp"]


@pytest.mark.parametrize("cause", ["delivered", "no database", "no config", "not in SQLite", "outside the handoff"])
def test_legacy_alarm_for_a_held_slot_depends_on_the_cause(rehearsal, legacy_modules, transport, monkeypatch, cause):
    clock, _, root, target, _, _, next_slot, final = rehearsal
    slots, _ = legacy_modules
    if cause == "outside the handoff":  # the factory owns the channel but may not send a slot before its boundary
        assert run_handoff(target, root, next_slot).exit_code == 0
        write_json(root / "slots-state.json", {next_slot.caption: {"result": {"tgcamp": "receipt"}, "status": "posted"}})
        clock.at = next_slot.at
        assert run_handoff(target, root, final, expected=LEGACY, owner=FACTORY).exit_code == 0
    saved, mixed, unsaved = held = add_held(root, clock.at)
    if cause != "not in SQLite":
        with Store(target) as store:
            for slot in held:
                store.add_slot(slot)
                if cause == "delivered":
                    set_delivery(store, slot, "published")

    def refuse(*args, **kwargs):
        raise slots.D.ChannelError("synthetic", slots.D.RETRY)

    monkeypatch.setattr(slots.A, "fb_photos", refuse)
    monkeypatch.setattr(slots.A, "ig_post", refuse)
    slots.main()
    if cause == "no database":
        target.rename(target.with_suffix(".offline"))
    elif cause == "no config":
        (root / CONFIG).unlink()
    sent = []
    monkeypatch.setattr(slots.A, "tg", sent.append)
    clock.at = mixed.at + timedelta(hours=3, minutes=1)
    slots.main()
    about = {slot.caption: [text for text in sent if slot.caption in text] for slot in held}
    [mixed_alarm] = about[mixed.caption]
    assert "FB: не ушёл" in mixed_alarm and "IG: не ушёл" in mixed_alarm, mixed_alarm
    assert ("канал табора" not in mixed_alarm) == (cause == "delivered"), mixed_alarm
    for slot, words in ((saved, "канал табора: не ушёл"), (unsaved, "пропущен, опоздание больше 3 часов")):
        assert [words in text for text in about[slot.caption]] == [True] * (cause != "delivered"), sent
    # The closed state is on disk, so a later change of owner cannot bring the alarm back.
    assert [tgcamp_record(root, slot)["status"] for slot in (saved, mixed)] == ["exhausted"] * 2
    assert json.loads((root / "slots-state.json").read_text())[unsaved.caption]["status"] == "missed"
    sent.clear()
    slots.main()
    assert not [text for text in sent if any(slot.caption in text for slot in held)]
    assert not transport


def set_delivery(store, slot, state):
    store.begin_delivery(slot, TARGET)
    with store.db:
        store.db.execute("UPDATE delivery SET state=?,next_attempt_at=? WHERE slot_id=?",
                         (state, utc_text(AT) if state == "deferred" else None, slot.id))


@pytest.mark.parametrize(("state", "words"), [
    ("published", None), ("accepted", None),
    ("nothing", "фабрика канал не отправила"), ("missed", "фабрика канал не отправила"),
    ("failed", "фабрика канал не отправила"), ("deferred", "фабрика канал не отправила"),
    ("unknown", "исход отправки фабрикой неизвестен"), ("submitting", "исход отправки фабрикой неизвестен"),
    ("cancelled", "слот отменён в фабрике"), ("cancelled deferred", "слот отменён в фабрике"),
    ("cancelled unknown", "исход отправки фабрикой неизвестен"),
    ("cancelled under legacy", "слот отменён в фабрике"),
])
def test_legacy_reports_what_the_factory_did_not_deliver(rehearsal, legacy_modules, transport, monkeypatch, state,
                                                         words):
    clock, tenant, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    if state == "cancelled under legacy":
        assert run_handoff(target, root, next_slot).exit_code == 0
    saved, mixed, unsaved = held = add_held(root, clock.at)
    with Store(target) as store:
        for slot in held:
            store.add_slot(slot)

    def refuse(*args, **kwargs):
        raise slots.D.ChannelError("synthetic", slots.D.RETRY)

    monkeypatch.setattr(slots.A, "fb_photos", refuse)
    monkeypatch.setattr(slots.A, "ig_post", refuse)
    slots.main()
    delivery = state.removeprefix("cancelled ")
    with Store(target) as store:
        for slot in held:
            if delivery in {item.value for item in State}:
                set_delivery(store, slot, delivery)
            if state.startswith("cancelled"):
                store.cancel(tenant.slug, slot.id)
            elif state == "missed":
                store.miss(slot)
    sent = []
    monkeypatch.setattr(slots.A, "tg", sent.append)
    clock.at = mixed.at + timedelta(hours=3, minutes=1)
    slots.main()
    about = {slot.caption: [text for text in sent if slot.caption in text] for slot in held}
    [mixed_alarm] = about[mixed.caption]
    assert "FB: не ушёл" in mixed_alarm and "IG: не ушёл" in mixed_alarm, mixed_alarm
    assert ("канал табора" in mixed_alarm) == (words is not None), mixed_alarm
    for slot in (saved, unsaved):
        assert len(about[slot.caption]) == (words is not None), sent
    if words:
        for text in (*about[saved.caption], mixed_alarm.partition("канал табора")[2], *about[unsaved.caption]):
            assert words in text and "вручную" in text and "после проверки канала" in text, text
            assert "не ушёл" not in text and "пропущен" not in text, text
    assert not [caption for _, caption in transport if caption in about]


@pytest.mark.parametrize("state", ["published", "unknown"])
def test_late_mixed_slot_keeps_its_alarm_and_adds_the_factory_note(rehearsal, legacy_modules, transport, monkeypatch,
                                                                   state):
    clock, _, root, target, *_ = rehearsal
    slots, _ = legacy_modules
    _, mixed, _ = add_held(root, clock.at)
    with Store(target) as store:
        store.add_slot(mixed)
        set_delivery(store, mixed, state)
    sent = []
    monkeypatch.setattr(slots.A, "tg", sent.append)
    clock.at = mixed.at + timedelta(hours=3, minutes=1)
    slots.main()
    [alarm] = [text for text in sent if mixed.caption in text]
    assert "пропущен, опоздание больше 3 часов" in alarm
    assert ("исход отправки фабрикой неизвестен" in alarm) == (state == "unknown"), alarm
    assert not transport


def test_window_closing_inside_a_tick_is_silent_only_after_a_factory_delivery(rehearsal, legacy_modules, transport):
    clock, _, root, target, _, _, _, _ = rehearsal
    slots, _ = legacy_modules
    single, _, _ = add_held(root, clock.at)
    item = next(i for i in json.loads((root / "slots.json").read_text()) if i["id"] == single.caption)
    with Store(target) as store:
        store.add_slot(single)
        set_delivery(store, single, "published")
    clock.at += timedelta(hours=3, minutes=1)
    for offline in (False, True):
        state = {single.caption: {}}
        slots.D.start(state[single.caption], item, ["tgcamp"], single.at, single.at, slots.A.HERE)
        if offline:
            target.rename(target.with_suffix(".offline"))
        with slots.D.try_lock(root / ".slots.lock") as lock:
            notes = slots.D.run_due(state[single.caption], slots.slot_env(state, item, None, lock))
        assert ["не ушёл" in note for note in notes] == [True] * offline
        assert tgcamp_record(root, single)["status"] == "exhausted"
    assert not transport


def break_state(root, target, fault):
    config = root / CONFIG
    if fault == "no database":
        target.rename(target.with_suffix(".offline"))
    elif fault == "broken database":
        for suffix in ("-wal", "-shm"):
            target.with_name(target.name + suffix).unlink(missing_ok=True)
        target.write_bytes(b"not a database" * 100)
    elif fault == "no config":
        config.unlink()
    else:
        config.chmod(0o664)


@pytest.mark.parametrize("fault", ["no database", "broken database", "no config", "writable config"])
@pytest.mark.parametrize("handed", [False, True])
def test_unavailable_state_lets_only_unchanged_tgcamp_rows_install(rehearsal, loader, fault, handed):
    _, _, root, target, _, _, next_slot, _ = rehearsal
    mixed, item = scheduled("mixed-kept", next_slot.at + timedelta(minutes=5))
    item.update(channels=["fb", "tgcamp"], ask=False)
    with Store(target) as store:
        store.add_slot(mixed)
    assert loader.push([*loader.plan(), item]).code == 0
    if handed:
        assert run_handoff(target, root, next_slot).exit_code == 0
    break_state(root, target, fault)
    neighbor = {"id": "neighbor", "at": "2026-12-21T16:00:00", "kind": "photos", "channels": ["fb", "ig"]}
    result = loader.push([neighbor, *reversed(loader.plan())])
    assert result.code == 0 and "план ок: 7" in result.out, (result.out, result.err)
    assert "SQLite не проверена" in result.err, result.err
    assert loader.bytes() == loader.canon.read_bytes()

    before, plan = loader.bytes(), loader.plan()
    kept = next(i for i in plan if i["id"] == mixed.caption)
    others = [i for i in plan if i is not kept]
    _, added = scheduled("added", next_slot.at + timedelta(minutes=6))
    for changed in (moved(plan, mixed.caption, "2026-12-21T14:27:00"), others, [*plan, added], [*others, dict(kept, channels=["fb"])],
                    [*others, dict(kept, caption="new")], [*others, dict(kept, ask=0)]):
        refused = loader.push(changed)
        assert refused.code == 2 and "план не изменён" in refused.err, (refused.out, refused.err)
        assert loader.bytes() == before


def test_busy_sqlite_asks_the_loader_to_retry(rehearsal, loader):
    _, _, _, target, _, _, next_slot, _ = rehearsal
    before = loader.bytes()
    with closing(sqlite3.connect(target)) as writer:
        writer.execute("PRAGMA locking_mode=EXCLUSIVE")
        writer.execute("BEGIN IMMEDIATE")
        for plan in (loader.plan(), moved(loader.plan(), next_slot.caption)):
            result = loader.push(plan)
            assert result.code == 75 and "повторите позже" in result.err, (result.out, result.err)
            assert loader.bytes() == before
    assert loader.push(moved(loader.plan(), next_slot.caption)).code == 0


def db_dump(target):
    with closing(sqlite3.connect(target)) as db:
        return list(db.iterdump())


def set_channel(target, **values):
    with closing(sqlite3.connect(target)) as db, db:
        for key, value in values.items():
            db.execute("UPDATE channel SET config=json_set(config,?,?) WHERE id=?", ("$." + key, value, TARGET))


@pytest.mark.parametrize(("name", "value"), [("publisher", "dry"), ("external_id", ""), ("external_id", " "),
                                             ("secret_ref", ""), ("secret_ref", None)])
def test_factory_takes_the_channel_only_with_a_live_publisher(rehearsal, name, value):
    clock, tenant, root, target, _, _, next_slot, final = rehearsal
    set_channel(target, **dict([(name, value)]))
    # The way back never depends on the factory's publisher.
    back = run_handoff(target, root, next_slot)
    assert back.exit_code == 0, back.output
    write_json(root / "slots-state.json", {next_slot.caption: {"result": {"tgcamp": "receipt"}}})
    clock.at = next_slot.at
    before = db_dump(target)
    result = run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)
    assert result.exit_code == 1 and name in result.output, result.output
    assert db_dump(target) == before
    set_channel(target, **dict([(name, getattr(tenant.channel(TARGET), name))]))
    result = run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)
    assert result.exit_code == 0, result.output


PUBLISHED = ("--outcome", "published", "--message-id", "41", "--message-id", "42")
NOT_PUBLISHED = ("--outcome", "not-published")


def resolve(target, slot, *outcome, reason="checked the channel by eye", confirm=True):
    args = ["--db", str(target), "delivery-resolve", slot.id, "--tenant", "yourhelp", "--channel", TARGET, *outcome]
    if reason is not None:
        args += ["--reason", reason]
    if confirm:
        args.append("--confirm-channel-checked")
    return CliRunner().invoke(cli.app, args, env=dict(COLUMNS="200", NO_COLOR="1"))


@pytest.mark.parametrize("outcome", [PUBLISHED, NOT_PUBLISHED])
def test_operator_closes_an_unknown_delivery_and_the_rollback_passes(rehearsal, outcome):
    _, tenant, root, target, first, _, next_slot, _ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, "unknown")
    assert "delivery unknown" in run_handoff(target, root, next_slot).output
    result = resolve(target, first, *outcome)
    assert result.exit_code == 0, result.output
    ids = ["41", "42"] if outcome == PUBLISHED else []
    with Store(target, existing=True) as store:
        [delivery] = store.deliveries(tenant.slug, first.id)
        assert delivery.state == (State.PUBLISHED if ids else State.FAILED)
        assert delivery.external_ids == (dict(chat_id="-1000000000001", message_ids=ids) if ids else dict())
        assert [part.external_id for part in store.parts(tenant.slug, delivery.id)] == ids
        [event] = store.db.execute("SELECT * FROM event_log WHERE event='delivery_resolved'").fetchall()
    assert (event["slot_id"], event["delivery_id"]) == (first.id, delivery.id)
    assert json.loads(event["details"]) == dict(
        channel_id=TARGET, to=delivery.state.value, reason="checked the channel by eye", message_ids=ids,
        previous_error=None, **dict([("from", "unknown")]))
    before = db_dump(target)
    again = resolve(target, first, *outcome)
    assert again.exit_code == 1 and delivery.state.value in again.output, again.output
    assert db_dump(target) == before
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("state", [state.value for state in State if state != State.UNKNOWN])
def test_only_an_unknown_delivery_can_be_closed(rehearsal, state):
    _, _, _, target, first, *_ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, state)
    before = db_dump(target)
    for outcome in (PUBLISHED, NOT_PUBLISHED):
        result = resolve(target, first, *outcome)
        assert result.exit_code == 1 and state in result.output, result.output
    assert db_dump(target) == before


@pytest.mark.parametrize(("outcome", "options", "words"), [
    (NOT_PUBLISHED, dict(confirm=False), "--confirm-channel-checked"),
    (NOT_PUBLISHED, dict(reason=" "), "reason"),
    (NOT_PUBLISHED, dict(reason=None), "--reason"),
    ((), dict(), "--outcome"),
    (("--outcome", "published"), dict(), "message ID"),
    (("--outcome", "published", "--message-id", "0"), dict(), "message ID"),
    (("--outcome", "published", "--message-id", "41", "--message-id", "41"), dict(), "message ID"),
    ((*NOT_PUBLISHED, "--message-id", "41"), dict(), "message ID"),
])
def test_closing_needs_a_complete_statement(rehearsal, outcome, options, words):
    _, _, _, target, first, *_ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, "unknown")
    before = db_dump(target)
    result = resolve(target, first, *outcome, **options)
    assert result.exit_code != 0 and words in result.output, result.output
    assert db_dump(target) == before


def test_closing_keeps_the_ids_telegram_already_returned(rehearsal):
    _, tenant, _, target, first, *_ = rehearsal
    with Store(target) as store:
        delivery = store.begin_delivery(first, TARGET)
        part = Part(tenant_slug=tenant.slug, delivery_id=delivery.id, kind="message", external_id="40")
        store.checkpoint(delivery, Result(state=State.UNKNOWN, parts=[part],
                                          external_ids=dict(chat_id="-1000000000001", message_ids=["40"])))
    before = db_dump(target)
    for outcome in (NOT_PUBLISHED, PUBLISHED):
        result = resolve(target, first, *outcome)
        assert result.exit_code == 1 and "40" in result.output, result.output
    assert db_dump(target) == before
    result = resolve(target, first, *PUBLISHED, "--message-id", "40")
    assert result.exit_code == 0, result.output
    with Store(target, existing=True) as store:
        assert sorted(part.external_id for part in store.parts(tenant.slug, delivery.id)) == ["40", "41", "42"]


def test_closing_ignores_provisional_telegram_ids_checkpointed_by_old_versions(rehearsal):
    _, tenant, _, target, first, *_ = rehearsal
    with Store(target) as store:
        delivery = store.begin_delivery(first, TARGET)
        store.checkpoint(delivery, Result(state=State.UNKNOWN,
                         parts=[Part(tenant_slug=tenant.slug, delivery_id=delivery.id, kind="message", external_id="0")],
                         external_ids=dict(chat_id="-1000000000001", message_ids=["0"])))
        assert store.parts(tenant.slug, delivery.id) == []
        assert "message_ids" not in store.deliveries(tenant.slug, first.id)[0].external_ids
    result = resolve(target, first, *PUBLISHED)
    assert result.exit_code == 0, result.output
    with Store(target, existing=True) as store:
        delivery, = store.deliveries(tenant.slug, first.id)
        assert delivery.state == State.PUBLISHED and delivery.external_ids["message_ids"] == ["41", "42"]
        assert sorted(part.external_id for part in store.parts(tenant.slug, delivery.id)) == ["41", "42"]
        assert {row[0] for row in store.db.execute("SELECT external_id FROM part WHERE delivery_id=?", (delivery.id,))} == {
            "0", "41", "42"}


def test_closing_is_atomic_and_refuses_while_a_tick_runs(rehearsal, monkeypatch):
    _, _, _, target, first, *_ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, "unknown")
    before = db_dump(target)
    with lock_file(target).open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "holds the database lock" in resolve(target, first, *NOT_PUBLISHED).output
    with closing(sqlite3.connect(target)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert "database is locked" in resolve(target, first, *NOT_PUBLISHED).output

    def fail(*args, **kwargs):
        raise ValueError("synthetic audit failure")

    monkeypatch.setattr(Store, "_event", fail)
    for outcome in (PUBLISHED, NOT_PUBLISHED):
        assert "synthetic audit failure" in resolve(target, first, *outcome).output
    assert db_dump(target) == before


@pytest.mark.parametrize("publisher", ["postiz", "dry"])
def test_only_a_telegram_channel_is_closed_by_hand(rehearsal, publisher):
    _, _, _, target, first, *_ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, "unknown")
    set_channel(target, publisher=publisher)
    before = db_dump(target)
    result = resolve(target, first, *NOT_PUBLISHED)
    assert result.exit_code == 1 and publisher in result.output, result.output
    assert db_dump(target) == before


def test_after_not_published_neither_side_sends_the_post(rehearsal, legacy_modules, transport):
    clock, tenant, root, target, _, _, next_slot, _ = rehearsal
    slots, _ = legacy_modules
    lost, item = scheduled("lost-answer", clock.at - timedelta(minutes=5))
    plan = root / "slots.json"
    write_json(plan, [*json.loads(plan.read_text()), item])

    def factory_tick():
        with Store(target) as store:
            cli.run_tick(store, tenant, clock=clock.now, decision_clock=clock.now)

    with Store(target) as store:
        store.add_slot(lost)
        set_delivery(store, lost, "unknown")
    result = resolve(target, lost, *NOT_PUBLISHED)
    assert result.exit_code == 0, result.output
    assert not transport  # the command itself sends nothing
    factory_tick()
    slots.main()
    result = run_handoff(target, root, next_slot)
    assert result.exit_code == 0, result.output
    factory_tick()
    slots.main()
    clock.at = next_slot.at
    slots.main()
    assert not [key for key in transport if key[1] == lost.caption]
    assert transport["legacy", next_slot.caption] == 1  # legacy does send, it only leaves the closed post alone


@pytest.fixture
def legacy_owned(rehearsal):
    """Legacy owns the channel and has sent its slot; the returned call gives the next slot to the factory."""
    clock, tenant, root, target, _, _, next_slot, final = rehearsal
    tenant.kind = TenantKind.CHARITY
    assert run_handoff(target, root, next_slot).exit_code == 0
    write_json(root / "slots-state.json", {next_slot.caption: {"result": {"tgcamp": "receipt"}}})
    clock.at = next_slot.at
    (root / "reels").mkdir()
    (root / "reels/r1.mp4").write_bytes(b"synthetic reel")
    return lambda: run_handoff(target, root, final, expected=LEGACY, owner=FACTORY)


def test_the_ownership_journal_of_two_real_handoffs_names_the_owner_of_every_slot(rehearsal, legacy_owned):
    _, _, _, target, first, _, next_slot, final = rehearsal
    result = legacy_owned()
    assert result.exit_code == 0, result.output
    with Store(target) as store:
        history = store.publisher_history("yourhelp", TARGET)
        assert [(e["from"], e["to"]) for e in history.events] == [(FACTORY, LEGACY), (LEGACY, FACTORY)]
        assert [history.publisher_for(ident, at) for ident, at in (
            (first.id, first.at), (next_slot.id, next_slot.at), ("between", final.at - timedelta(minutes=1)),
            ("same time", final.at), (final.id, final.at), ("later", final.at + timedelta(minutes=1)))] == [
                FACTORY, LEGACY, LEGACY, LEGACY, FACTORY, FACTORY]
        assert store.publisher_history("yourhelp", "yourhelp-fb").publisher_for("any", final.at) == LEGACY
        with store.db:
            store.db.execute("UPDATE publisher_handoff SET next_slot_id=?", (next_slot.id,))
        with pytest.raises(ValueError, match="ownership journal of channel yourhelp-tgcamp is inconsistent"):
            store.publisher_history("yourhelp", TARGET)


def plan_row(root, ident, row):
    """Put this tgcamp row into the legacy plan instead of the one with the same ID."""
    plan = [item for item in json.loads((root / "slots.json").read_text()) if item["id"] != ident]
    write_json(root / "slots.json", [*plan, {"id": ident, "channels": ["tgcamp"], **row}])


def import_plan(rehearsal, **options):
    clock, tenant, root, target, *_ = rehearsal
    report = read_yourhelp(root / "slots.json", now=clock.at)
    with Store(target) as store:
        process_report(tenant, "yourhelp", report, store=store, **options)
    return report


PHOTOS = {"at": "2026-12-21T16:00:00", "kind": "photos", "urls": [CDN + "1.jpg", CDN + "2.jpg"], "caption": "Shared words"}
REEL = {"at": "2026-12-21T16:00:00", "kind": "reel", "file": "reels/r1.mp4", "urls": [CDN + "r1.mp4"],
        "caption": "Shared words", "tg_caption": "Telegram words"}


@pytest.mark.parametrize(("row", "change", "field"), [
    (PHOTOS, {"caption": "Changed words"}, "text"), (PHOTOS, {"tg_caption": "Changed words"}, "text"),
    (REEL, {"tg_caption": "Changed words"}, "text"), (REEL, {"file": "reels/r2.mp4"}, "media"),
    (PHOTOS, {"urls": PHOTOS["urls"][::-1]}, "media"), (PHOTOS, {"tg_urls": [CDN + "3.jpg"]}, "media"),
    (PHOTOS, {"kind": "story"}, "kind"), (PHOTOS, {"at": "2026-12-21T16:05:00"}, "time"),
    (PHOTOS, {"ask": True}, "held for approval"), (PHOTOS, {"kind": "poll"}, "unreadable plan row"),
])
def test_factory_takes_the_channel_only_with_the_content_of_the_legacy_plan(rehearsal, legacy_owned, row, change, field):
    _, _, root, target, *_ = rehearsal
    plan_row(root, "later", row)
    assert import_plan(rehearsal).added == 1
    later, _ = scheduled("later", AT)
    plan_row(root, "later", row | change)
    before = db_dump(target)
    result = legacy_owned()
    assert result.exit_code == 1 and f"{later.id}: {field}" in result.output, result.output
    assert "words" not in result.output and "media.test" not in result.output
    assert db_dump(target) == before
    plan_row(root, "later", row)
    result = legacy_owned()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("change", ["row", "channel"])
@pytest.mark.parametrize("position", ["later", "boundary"])
def test_an_imported_slot_gone_from_the_legacy_plan_blocks_the_factory_until_cancelled(
        rehearsal, legacy_owned, position, change):
    _, tenant, root, target, _, _, _, final = rehearsal
    plan_row(root, "later", PHOTOS)
    assert import_plan(rehearsal).added == 1
    ident, slot_id = ("later", scheduled("later", AT)[0].id) if position == "later" else (final.caption, final.id)
    if position == "boundary":
        with Store(target) as store, store.db:
            store._event(tenant.slug, "legacy_slot_imported", slot_id=slot_id)
    plan = json.loads((root / "slots.json").read_text())
    write_json(root / "slots.json", [item for item in plan if item["id"] != ident] if change == "row" else [
        item | {"channels": ["fb"]} if item["id"] == ident else item for item in plan])
    before = db_dump(target)
    result = legacy_owned()
    assert result.exit_code == 1 and "no longer in the legacy plan" in result.output, result.output
    assert slot_id in result.output
    assert db_dump(target) == before
    if position == "later":
        with Store(target) as store:
            store.cancel(tenant.slug, slot_id)
        result = legacy_owned()
        assert result.exit_code == 0, result.output


def test_the_boundary_slot_is_compared_and_a_refresh_lets_the_handoff_through(rehearsal, legacy_owned):
    _, _, root, target, _, _, _, final = rehearsal
    [row] = [item for item in json.loads((root / "slots.json").read_text()) if item["id"] == final.caption]
    plan_row(root, final.caption, row | {"caption": "Changed words", "urls": [CDN + "1.jpg"]})
    result = legacy_owned()
    assert result.exit_code == 1 and f"{final.id}: text, media" in result.output, result.output
    assert "--refresh-pending" in result.output
    report = import_plan(rehearsal, refresh=True)
    assert (report.added, report.refreshed) == (0, 1), report
    result = legacy_owned()
    assert result.exit_code == 0, result.output
    with Store(target) as store:
        assert store.get_slot("yourhelp", final.id).caption == "Changed words"


@pytest.fixture
def factory_owned(rehearsal, legacy_owned, loader):
    """The factory owns the channel and waits to send the slot "later" with this plan row."""
    def start(row):
        plan_row(rehearsal[2], "later", row)
        assert import_plan(rehearsal).added
        result = legacy_owned()
        assert result.exit_code == 0, result.output
        return scheduled("later", datetime(2026, 12, 21, 14, tzinfo=timezone.utc))[0]
    return start


def edited(plan, ident, change):
    return [row | change if row["id"] == ident else row for row in plan]


@pytest.mark.parametrize(("ident", "row", "change", "field"), [
    ("later", PHOTOS, {"caption": "Changed words"}, "текст"), ("later", PHOTOS, {"tg_caption": "Changed words"}, "текст"),
    ("later", REEL, {"tg_caption": "Changed words"}, "текст"), ("later", REEL, {"tg_caption": ""}, "текст"),
    ("later", REEL, {"file": "reels/r2.mp4"}, "медиа"), ("later", PHOTOS, {"urls": PHOTOS["urls"][::-1]}, "медиа"),
    ("later", PHOTOS, {"tg_urls": [CDN + "3.jpg"]}, "медиа"), ("later", PHOTOS, {"kind": "story"}, "вид"),
    ("later", PHOTOS, {"kind": "reel", "file": "reels/r1.mp4", "caption": "Changed words"}, "вид, текст, медиа"),
    ("factory-next", PHOTOS, {"caption": "Changed words"}, "текст"),  # the boundary slot itself
])
def test_the_loader_refuses_an_edit_the_factory_would_not_send(rehearsal, factory_owned, loader, ident, row, change, field):
    factory_owned(row)
    before = loader.bytes()
    result = loader.push(edited(loader.plan(), ident, change))
    assert result.code == 2 and "план не изменён" in result.err, (result.out, result.err)
    assert f"слот {ident} " in result.err and f"({field})" in result.err and "--refresh-pending" in result.err
    assert "words" not in result.err and "Changed" not in result.err
    assert len(result.out + result.err) <= 290, "social.py shows only the last 300 characters"
    assert loader.bytes() == before


@pytest.mark.parametrize(("row", "change"), [
    (REEL, {"caption": "Changed words"}), (REEL, {"urls": [CDN + "r2.mp4"]}), (PHOTOS, {"caption": " Shared words\n"}),
    (PHOTOS | {"tg_urls": [CDN + "3.jpg"]}, {"urls": [CDN + "4.jpg"]}), (PHOTOS, {"channels": ["fb", "ig", "tgcamp"]}),
    (PHOTOS | {"tg_caption": "Telegram words"}, {"caption": "Changed words"}),
    (PHOTOS | {"urls": [f"{CDN}{n}.jpg" for n in range(10)]}, {"urls": [f"{CDN}{n}.jpg" for n in range(11)]}),
])
def test_the_loader_installs_an_edit_that_leaves_the_telegram_post_alone(rehearsal, factory_owned, loader, row, change):
    factory_owned(row)
    result = loader.push(edited(loader.plan(), "later", change))
    assert result.code == 0, (result.out, result.err)
    assert loader.bytes() == loader.canon.read_bytes()


def test_the_loader_refuses_new_content_after_the_slot_moved_in_sqlite(rehearsal, factory_owned, loader):
    _, tenant, _, target, *_ = rehearsal
    slot = factory_owned(PHOTOS)
    with Store(target) as store:
        store.revise(tenant.slug, slot.id, caption=None, at=slot.at + timedelta(minutes=5))
    plan = moved(loader.plan(), "later", "2026-12-21T16:05:00")
    result = loader.push(edited(plan, "later", {"caption": "Changed words"}))
    assert result.code == 2 and "(текст)" in result.err, (result.out, result.err)
    result = loader.push(plan)
    assert result.code == 0, (result.out, result.err)


@pytest.mark.parametrize("state", ["deferred", "submitting"])
def test_the_loader_refuses_edits_of_a_slot_whose_factory_delivery_is_still_open(
        rehearsal, factory_owned, loader, state):
    target = rehearsal[3]
    slot = factory_owned(PHOTOS)
    with Store(target) as store:
        set_delivery(store, slot, state)
    before, plan = loader.bytes(), loader.plan()
    for changed in (edited(plan, "later", {"caption": "Changed words"}), moved(plan, "later", "2026-12-21T16:05:00"),
                    [row for row in plan if row["id"] != "later"], edited(plan, "later", {"ask": True})):
        result = loader.push(changed)
        assert result.code == 2 and "слот later" in result.err and f"({state})" in result.err, result.err
        assert "cf slot cancel" in result.err and "words" not in result.err
        assert len(result.out + result.err) <= 290, "social.py shows only the last 300 characters"
        assert loader.bytes() == before
    assert loader.push(edited(plan, "later", {"channels": ["fb", "ig", "tgcamp"]})).code == 0


@pytest.mark.parametrize("closed", ["cancelled", "missed"])
def test_a_deferred_slot_the_factory_gave_up_blocks_neither_rollback_nor_edit(rehearsal, factory_owned, loader, closed):
    clock, tenant, root, target, _, _, _, final = rehearsal
    plan_row(root, "second", PHOTOS | {"at": "2026-12-21T16:30:00"})
    slot = factory_owned(PHOTOS)
    second, _ = scheduled("second", slot.at + timedelta(minutes=30))
    with Store(target) as store:
        set_delivery(store, final, "published")
        set_delivery(store, slot, "deferred")
    clock.at = final.at + timedelta(minutes=1)
    result = run_handoff(target, root, second)
    assert result.exit_code == 1 and "not drained: delivery deferred" in result.output, result.output
    with Store(target) as store:
        store.cancel(tenant.slug, slot.id) if closed == "cancelled" else store.miss(slot)
    assert loader.push(edited(loader.plan(), "later", {"caption": "Changed words"})).code == 0
    result = run_handoff(target, root, second)
    assert result.exit_code == 0, result.output
    assert loader.push(edited(loader.plan(), "later", {"caption": "Newer words"})).code == 0


@pytest.mark.parametrize("state", ["deferred", "submitting"])
def test_under_legacy_any_factory_delivery_closes_the_slot_for_the_loader(rehearsal, factory_owned, loader, state):
    slot = factory_owned(PHOTOS)
    with Store(rehearsal[3]) as store:
        set_delivery(store, slot, state)
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher=? WHERE id=?", (LEGACY, TARGET))
    assert loader.push(edited(loader.plan(), "later", {"caption": "Changed words"})).code == 0
    assert loader.push([row for row in loader.plan() if row["id"] != "later"]).code == 0


@pytest.mark.parametrize(("change", "field"), [
    ({"caption": 5}, "caption"), ({"tg_caption": ["Shared words"]}, "tg_caption"), ({"urls": CDN + "1.jpg"}, "urls"),
    ({"urls": [CDN + "1.jpg", 2]}, "urls"), ({"tg_urls": {"a": 1}}, "tg_urls"), ({"kind": "story", "urls": 5}, "urls"),
    ({"kind": "reel", "file": 5}, "file"),
])
def test_the_loader_names_a_malformed_content_field(rehearsal, factory_owned, loader, change, field):
    factory_owned(PHOTOS)
    before = loader.bytes()
    result = loader.push(edited(loader.plan(), "later", change))
    assert result.code == 2 and f"слот later: неверное поле {field}\n" in result.err, (result.out, result.err)
    assert loader.bytes() == before


def test_an_unchanged_malformed_row_does_not_block_other_edits(rehearsal, factory_owned, loader):
    factory_owned(PHOTOS | {"tg_caption": "Telegram words"})
    root = rehearsal[2]
    write_json(root / "slots.json", edited(json.loads((root / "slots.json").read_text()), "later", {"caption": 5}))
    _, facebook = scheduled("facebook", AT)
    _, telegram = scheduled("telegram", AT + timedelta(hours=9))
    plan = loader.plan()
    assert loader.push([*plan, facebook | {"channels": ["fb"]}]).code == 0
    result = loader.push([*plan, telegram])
    assert result.code == 0 and "SQLite не проверена" not in result.err, (result.out, result.err)


@pytest.mark.parametrize("closed", ["published", "accepted", "failed", "unknown", "cancelled", "legacy outcome", "excluded",
                                    "before the boundary"])
def test_the_loader_installs_edits_of_a_slot_the_factory_does_not_wait_to_send(rehearsal, factory_owned, loader, closed):
    _, tenant, root, target, *_ = rehearsal
    slot = factory_owned(PHOTOS)
    with Store(target) as store:
        if closed in {item.value for item in State}:
            set_delivery(store, slot, closed)
        elif closed == "cancelled":
            store.cancel(tenant.slug, slot.id)
        elif closed == "legacy outcome":
            state = json.loads((root / "slots-state.json").read_text())
            write_json(root / "slots-state.json", state | {"later": {"result": {"tgcamp": "receipt"}}})
        else:
            with store.db:
                if closed == "excluded":
                    store.db.execute("INSERT INTO publisher_handoff_excluded VALUES(?,?,?)", (tenant.slug, slot.id, TARGET))
                else:
                    store.db.execute("UPDATE publisher_handoff SET starts_at=?", (utc_text(slot.at),))
    result = loader.push(edited(loader.plan(), "later", {"caption": "Changed words"}))
    assert result.code == 0, (result.out, result.err)


def test_the_way_out_of_a_refused_edit_ends_with_the_new_words_at_the_factory(rehearsal, factory_owned, loader):
    clock, tenant, root, target, _, _, _, final = rehearsal
    plan_row(root, "second", PHOTOS | {"at": "2026-12-21T16:30:00"})
    first = factory_owned(PHOTOS)  # legacy sends this one after the rollback
    second, _ = scheduled("second", first.at + timedelta(minutes=30))
    with Store(target) as store:
        set_delivery(store, final, "published")
    clock.at = final.at + timedelta(minutes=1)
    plan = edited(loader.plan(), "second", {"caption": "Changed words"})
    assert loader.push(plan).code == 2
    result = run_handoff(target, root, first)
    assert result.exit_code == 0, result.output
    result = loader.push(plan)
    assert result.code == 0, (result.out, result.err)
    assert import_plan(rehearsal, refresh=True).refreshed == 1
    state = json.loads((root / "slots-state.json").read_text())
    write_json(root / "slots-state.json", state | {"later": {"result": {"tgcamp": "receipt"}}})
    clock.at = first.at
    result = run_handoff(target, root, second, expected=LEGACY, owner=FACTORY)
    assert result.exit_code == 0, result.output
    with Store(target) as store:
        assert store.get_slot(tenant.slug, second.id).caption == "Changed words"
    assert loader.push(plan).code == 0


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing", "missing"), ("directory", "not a file"), ("unreadable", "unreadable"), ("too big", "over 50 MB"),
    (None, None)])
def test_factory_takes_the_channel_only_with_sendable_files(rehearsal, legacy_owned, fault, reason):
    _, _, root, target, *_ = rehearsal
    plan_row(root, "later", REEL)
    assert import_plan(rehearsal).added == 1
    later, _ = scheduled("later", AT)
    file = root / "reels/r1.mp4"
    if fault in ("missing", "directory"):
        file.unlink()
        if fault == "directory":
            file.mkdir()
    elif fault == "unreadable":
        file.chmod(0)
    else:
        with file.open("wb") as sparse:
            sparse.truncate(50 * 1024 * 1024 + (fault == "too big"))
    before = db_dump(target)
    result = legacy_owned()
    if fault is None:
        assert result.exit_code == 0, result.output
        return
    assert result.exit_code == 1 and f"{later.id}: {reason}" in result.output, result.output
    assert db_dump(target) == before


def test_a_file_this_channel_does_not_send_does_not_block(rehearsal, legacy_owned):
    _, _, root, *_ = rehearsal
    plan_row(root, "later", PHOTOS | {"file": "reels/absent.mp4"})
    assert import_plan(rehearsal).added == 1
    result = legacy_owned()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(("links", "limit", "taken"), [(10, 10, True), (11, 10, False), (3, 3, True), (4, 3, False)])
def test_one_album_limit_binds_the_handoff_check_and_the_publisher(rehearsal, monkeypatch, links, limit, taken):
    _, tenant, _, target, *_ = rehearsal
    if limit != telegram.ALBUM_ITEMS:
        monkeypatch.setattr(telegram, "ALBUM_ITEMS", limit)
    assets = [Asset(tenant_slug="yourhelp", source=f"https://media.example.test/{n}.jpg", kind="photo")
              for n in range(links)]
    # The import cuts a Telegram row to ten links, so only a slot made in the factory can hold more.
    slot = scheduled("album", AT + timedelta(hours=2))[0].model_copy(update={"media_ids": [a.id for a in assets]})
    with Store(target) as store:
        for asset in assets:
            store.add_asset(asset)
        store.add_slot(slot)
        problems = [] if taken else [f"{slot.id}: over {limit} files"]
        assert yourhelp_handoff.media_problems(store.db, AT) == problems
        assert yourhelp_handoff.media_problems(store.db, AT, skip={slot.id}) == []
    publisher = telegram.TelegramPublisher(httpx.Client(), "synthetic", "-1000000000001")
    with nullcontext() if taken else pytest.raises(PublishRejected, match=f"2-{limit} items"):
        publisher.preflight(slot, tenant.channel(TARGET), assets)


def test_the_handoff_refuses_an_album_over_the_limit(rehearsal, legacy_owned):
    _, _, _, target, *_ = rehearsal
    assets = [Asset(tenant_slug="yourhelp", source=f"https://media.example.test/{n}.jpg", kind="photo") for n in range(11)]
    slot = scheduled("album", AT + timedelta(hours=2))[0].model_copy(update={"media_ids": [a.id for a in assets]})
    with Store(target) as store:
        for asset in assets:
            store.add_asset(asset)
        store.add_slot(slot)
    before = db_dump(target)
    result = legacy_owned()
    assert result.exit_code == 1 and f"{slot.id}: over 10 files" in result.output, result.output
    assert db_dump(target) == before


@pytest.mark.parametrize("state", [None, "submitting", "accepted", "unknown", "deferred"])
def test_tick_refuses_a_factory_channel_with_a_dry_publisher(rehearsal, state):
    clock, tenant, root, target, first, _, next_slot, _ = rehearsal
    clock.at = first.at
    with Store(target) as store:
        if state:
            set_delivery(store, first, state)
            with store.db:  # the dry publisher would call such a delivery published
                store.db.execute("UPDATE delivery SET external_ids=?", (json.dumps({"dry_id": "synthetic"}),))
        before = store.deliveries("yourhelp")
        tenant.channel(TARGET).publisher = "dry"
        with pytest.raises(ValueError, match="yourhelp-tgcamp.*factory.*dry"):
            tick(store, tenant, clock=clock.now, decision_clock=clock.now)
        assert store.deliveries("yourhelp") == before
        assert store.db.execute("SELECT error FROM service_beat").fetchone()[0] == "ValueError"
    if state:
        return
    clock.at = AT
    assert run_handoff(target, root, next_slot).exit_code == 0
    with Store(target) as store:  # a rehearsal or a shadow run: legacy owns the channel
        tick(store, tenant, clock=clock.now, decision_clock=clock.now)
        assert not store.deliveries("yourhelp")


@pytest.mark.parametrize("outcome", [PUBLISHED, NOT_PUBLISHED])
def test_an_imported_legacy_delivery_is_not_closed_by_hand(rehearsal, outcome):
    _, _, _, target, first, *_ = rehearsal
    with Store(target) as store:
        set_delivery(store, first, "unknown")
        with store.db:
            store.db.execute("UPDATE delivery SET delivery_key=?",
                             (imported_delivery_key("yourhelp", first.id, TARGET),))
    before = db_dump(target)
    result = resolve(target, first, *outcome)
    assert result.exit_code == 1 and "imported from legacy" in result.output, result.output
    assert db_dump(target) == before


RECEIPT = (ROOT / "ops/yourhelp-tgcamp-handoff-receipt.md").read_text(encoding="utf-8")
RELEASES = "/secure/automation/content-factory/releases"
TICK_ENV = "/secure/automation/content-factory/yourhelp/tick.env"


def receipt_block(marker):
    """The first bash block after this text, exactly as the operator copies it."""
    lines = RECEIPT.partition(marker)[2].split("\n")
    start = next(n for n, line in enumerate(lines) if line.strip() == "```bash")
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = next(n for n, line in enumerate(lines) if n > start and line == " " * indent + "```")
    return "\n".join(line[indent:] for line in lines[start + 1:end]) + "\n"


@pytest.fixture
def operator(tmp_path):
    """Runs a receipt block with the given stub commands. sudo is always a stub that runs the command as this user."""
    bin_dir = tmp_path / "operator-bin"
    bin_dir.mkdir()

    def run(block, *, replace=(), stubs=(), **env):
        for old, new in replace:
            assert old in block, old
            block = block.replace(old, str(new))
        assert "/secure" not in block and "/root" not in block
        for name, body in {"sudo": 'test "$1" = -n || exit 98\nshift\nexec "$@"', **dict(stubs)}.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (bin_dir / name).chmod(0o700)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", **{key: str(value) for key, value in env.items()}}
        found = subprocess.run(["bash", "-c", "command -v sudo"], env=env, text=True, capture_output=True)
        assert found.stdout.strip() == str(bin_dir / "sudo"), "the real sudo must stay out of reach"
        return subprocess.run(["bash"], input=block, env=env, text=True, capture_output=True, timeout=30)

    return run


@pytest.mark.parametrize("fault", [None, "cf", "migration", "archive"])
def test_receipt_release_block_stops_with_an_error(operator, tmp_path, fault):
    releases, tree = tmp_path / "releases", tmp_path / "tree"
    (releases / "372a2ccb266b").mkdir(parents=True)
    (releases / "372a2ccb266b/constraints.txt").touch()
    (tree / "migrations").mkdir(parents=True)
    for number in ("018", "020") if fault == "migration" else ("018", "019", "020"):
        (tree / f"migrations/{number}_synthetic.sql").touch()
    stubs = {
        "git": f'case "$1" in rev-parse) echo 0123456789abcdef;; archive) tar -C "{tree}" -c migrations'
               f'{"; exit 1" if fault == "archive" else ""};; esac',
        "python3": 'mkdir -p "$3/bin"\nprintf "#!/bin/sh\\n" > "$3/bin/pip"\n'
                   f'printf "#!/bin/sh\\nexit {int(fault == "cf")}\\n" > "$3/bin/cf"\nchmod 700 "$3/bin/pip" "$3/bin/cf"'}
    result = operator(receipt_block("1. **Выпуск.**"), replace=[(RELEASES, releases)], stubs=stubs)
    release = releases / "0123456789ab"
    sealed = not (release / "migrations").stat().st_mode & 0o200
    assert (result.returncode == 0, sealed) == (fault is None, fault is None), (result.stdout, result.stderr)
    words = {"cf": "стоп: cf не запускается\n", "migration": "стоп, нет миграций: 019\n"}
    assert result.stdout == words.get(fault, ""), result.stdout


@pytest.mark.parametrize(("legacy", "tick", "fault"), [
    (["TG_BOT_TOKEN='one'"], ["CF_HANDOFF_FIXTURE_TOKEN=one"], None),
    (["#TG_BOT_TOKEN=two", " TG_BOT_TOKEN = one "], ["CF_HANDOFF_FIXTURE_TOKEN=one"], None),
    (["TG_BOT_TOKEN=one"], ["CF_HANDOFF_FIXTURE_TOKEN=two"], "sha256 токена и токена legacy: отличается"),
    # Legacy sends with the first one, so the last one must not pass for its token.
    (["TG_BOT_TOKEN=one", "TG_BOT_TOKEN=two"], ["CF_HANDOFF_FIXTURE_TOKEN=two"],
     "sha256 токена и токена legacy: отличается"),
    (["TG_BOT_TOKEN=one", "TG_BOT_TOKEN=two"], ["CF_HANDOFF_FIXTURE_TOKEN=one"], "повтор токена в .env legacy: есть"),
    (["TG_BOT_TOKEN=one"], ["CF_HANDOFF_FIXTURE_TOKEN=one"] * 2, "повтор токена в tick.env: есть"),
])
def test_receipt_token_check_reads_the_token_as_legacy_does(token_check, legacy, tick, fault):
    result, words = token_check(legacy, tick)
    assert result.returncode == (fault is not None) and not result.stderr, (result.stdout, result.stderr)
    assert fault is None or fault in words, words
    assert "one" not in words and "two" not in words


@pytest.fixture
def token_check(rehearsal, operator, tmp_path):
    """Script А over synthetic files: its result and its output without the temporary path."""
    _, _, root, target, *_ = rehearsal
    with closing(sqlite3.connect(target)) as db, db:
        db.execute("UPDATE channel SET active_publisher=? WHERE id=?", (LEGACY, TARGET))
    (root / "slots.py").write_text('TG_CAMP = "-1000000000001"\n', encoding="utf-8")

    def run(legacy, tick, cron=()):
        (root / ".env").write_text("\n".join(["OTHER=1", "OTHER=2", *legacy]), encoding="utf-8")
        (tmp_path / "tick.env").write_text("\n".join(tick), encoding="utf-8")
        for name, line in {"cron/crontab-root": "", "etc/crontab": "", "etc/environment": "PATH=/usr/bin",
                           "etc/cron.d/other": "", **dict(cron)}.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            if line is not None:
                (tmp_path / name).write_text(f"MAILTO=nobody\n{line}\n", encoding="utf-8")
        result = operator(receipt_block("Скрипт А, шаг 7"), CF_DB=target, L=root, replace=[
            (TICK_ENV, tmp_path / "tick.env"), ("/var/spool/cron/crontabs/root", tmp_path / "cron/crontab-root"),
            (" /etc/", f" {tmp_path}/etc/")])
        return result, result.stdout.replace(str(tmp_path), "")

    return run


@pytest.mark.parametrize(("name", "line", "found"), [
    ("cron/crontab-root", "TG_BOT_TOKEN=one", True), ("cron/crontab-root", "\"TG_BOT_TOKEN\" = 'one'", True),
    ("cron/crontab-root", "*/10 * * * * cd /srv && TG_BOT_TOKEN=one python3 slots.py", True),
    ("etc/crontab", "TG_BOT_TOKEN=two", True), ("etc/environment", "export TG_BOT_TOKEN=two", True),
    ("etc/cron.d/legacy", "TG_BOT_TOKEN=two", True),
    ("etc/crontab", " # TG_BOT_TOKEN=two", False), ("etc/cron.d/legacy", "OTHER_TG_BOT_TOKEN=two", False),
])
def test_receipt_token_check_refuses_a_token_from_the_cron_environment(token_check, name, line, found):
    result, words = token_check(["TG_BOT_TOKEN=one"], ["CF_HANDOFF_FIXTURE_TOKEN=one"], {name: line})
    assert result.returncode == found and not result.stderr, (result.stdout, result.stderr)
    source = "/etc/cron.d" if "cron.d" in name else f"/{name}"
    assert [row for row in words.splitlines() if row.startswith("TG_BOT_TOKEN в ")] == [
        f"TG_BOT_TOKEN в {path}: {'есть' if found and path == source else 'нет'}"
        for path in ("/cron/crontab-root", "/etc/crontab", "/etc/environment", "/etc/cron.d")]
    assert "one" not in words and "two" not in words


def test_receipt_token_check_stops_without_the_root_crontab(token_check):
    result, _ = token_check(["TG_BOT_TOKEN=one"], ["CF_HANDOFF_FIXTURE_TOKEN=one"], {"cron/crontab-root": None})
    assert result.returncode != 0 and "crontab-root" in result.stderr, (result.stdout, result.stderr)


# Step 6 in the order of the receipt: the legacy files, the loader in the canon, the mark of the patch.
STEP_6 = ("6. **Патч legacy (root)", "**Загрузчик в каноне.**", "**Отметка патча, последняя команда шага.**")


@pytest.fixture
def patched(operator, tmp_path):
    """The legacy directory and the canon under the real step 6 blocks, and script Д over a chosen view of /proc."""
    root, keep, proc, canon = (tmp_path / name for name in ("autopost", "kept", "proc", "canon"))
    names = ("delivery.py", "autopost.py", "slots.py")
    for folder, words in ((root, "old"), (keep / "before", "old"), (keep / "after", "new")):
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_text(f"import time  # {words}\ntime.sleep(60)\n", encoding="utf-8")
    for folder, words in ((canon, "old"), (keep / "before", "old"), (keep / "after", "new")):
        (folder / "intake").mkdir(parents=True)
        (folder / "intake/push-slots.sh").write_text(f"#!/bin/bash\necho {words}\nread -r line\n", encoding="utf-8")
    (canon / "intake/push-slots.sh").chmod(0o750)
    for part in ("before", "after"):
        (keep / f"{part}.sha256").write_text("".join(
            f"{hashlib.sha256((keep / part / name).read_bytes()).hexdigest()}  {name}\n"
            for name in (*names, "intake/push-slots.sh")))
    for lock in (".slots.lock", ".queue.lock"):
        (root / lock).touch()
    (proc / "sys/kernel/random").mkdir(parents=True)
    shutil.copyfile("/proc/sys/kernel/random/boot_id", proc / "sys/kernel/random/boot_id")

    def step(marker):
        return operator(receipt_block(marker), L=root, KEEP=keep, CANON=canon)

    def install(markers=STEP_6):
        for marker in markers:
            result = step(marker)
            assert result.returncode == 0, (marker, result.stdout, result.stderr)

    def gate(*, given=root, before="", stubs=()):
        return operator(before + receipt_block("Скрипт Д, шаг 10"), replace=[(" /proc <<", f" {proc} <<")], stubs=stubs,
                        L=given, KEEP=keep)

    def process(argv=("python3",), cwd="/", env=None, started=1):
        """A synthetic /proc/4242; {root} is the legacy directory, {link} a symlink to it, {canon} the canon."""
        fill = {"root": root, "link": tmp_path / "link", "canon": canon}
        entry = proc / "4242"
        shutil.rmtree(entry, ignore_errors=True)
        entry.mkdir()
        rows = [f"{key}={value}" for key, value in {"TG_BOT_TOKEN": "synthetic-secret", **(env or {})}.items()]
        for name, values in (("cmdline", [*argv, "--token=synthetic-secret"]), ("environ", rows)):
            (entry / name).write_bytes(b"".join(value.format(**fill).encode() + b"\0" for value in values))
        (entry / "cwd").symlink_to(cwd.format(**fill))
        (entry / "stat").write_text(f"4242 (a) name) S {' '.join(['0'] * 18)} {started} 0 0\n")
        return entry

    (tmp_path / "link").symlink_to(root)
    return SimpleNamespace(root=root, keep=keep, proc=proc, canon=canon, step=step, install=install, gate=gate,
                           process=process)


CLEAR = (0, "процессов со старым кодом нет\n")


@pytest.mark.parametrize(("argv", "inside", "path"), [
    (["-I", "slots.py"], True, False), (["-m", "slots"], True, False), (["-m", "slots"], False, True)])
def test_receipt_gate_finds_a_live_process_started_before_the_patch(patched, tmp_path, argv, inside, path):
    def start():
        process = subprocess.Popen([sys.executable, *argv], cwd=patched.root if inside else tmp_path,
                                   env={"PYTHONPATH": str(patched.root)} if path else {})
        (patched.proc / str(process.pid)).unlink(missing_ok=True)
        (patched.proc / str(process.pid)).symlink_to(f"/proc/{process.pid}")
        return process

    old = start()
    try:
        missing = patched.gate()
        assert missing.returncode != 0 and "installed" in missing.stderr, (missing.stdout, missing.stderr)
        patched.install()
        assert "new" in (patched.root / "slots.py").read_text()
        result = patched.gate()
        program = Path(f"/proc/{old.pid}/comm").read_text()
        assert (result.returncode, result.stdout) == (1, f"{old.pid} {program}"), result.stderr
    finally:
        old.kill()
        old.wait()
    result = patched.gate()
    assert (result.returncode, result.stdout) == CLEAR, result.stderr
    # A tick of the process clock is 10 ms, and a process of the same tick counts as an old one.
    time.sleep(0.05)
    new = start()
    try:
        result = patched.gate()
        assert (result.returncode, result.stdout) == CLEAR, result.stderr
    finally:
        new.kill()
        new.wait()


@pytest.mark.parametrize("done", [0, 1])  # started before the patch, or between the patch and the new loader
def test_receipt_gate_finds_a_loader_started_before_its_replacement(patched, tmp_path, done):
    def start(words):
        process = subprocess.Popen(["/bin/bash", str(patched.canon / "intake/push-slots.sh")], cwd=tmp_path, env={},
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        (patched.proc / str(process.pid)).unlink(missing_ok=True)
        (patched.proc / str(process.pid)).symlink_to(f"/proc/{process.pid}")
        assert process.stdout.readline() == f"{words}\n"  # it runs and has not named the legacy directory yet
        return process

    patched.install(STEP_6[:done])
    with start("old") as old:
        try:
            patched.install(STEP_6[done:])
            result = patched.gate()
            program = Path(f"/proc/{old.pid}/comm").read_text()
            assert (result.returncode, result.stdout) == (1, f"{old.pid} {program}"), result.stderr
        finally:
            old.kill()
    time.sleep(0.05)  # as above: a process of the same clock tick counts as an old one
    with start("new") as new:
        try:
            result = patched.gate()
            assert (result.returncode, result.stdout) == CLEAR, result.stderr
        finally:
            new.kill()


def test_receipt_writes_the_mark_only_over_the_complete_patch(patched):
    mark, loader = patched.keep / "installed", patched.canon / "intake/push-slots.sh"

    def refused():
        result = patched.step(STEP_6[2])
        assert result.returncode != 0 and not mark.exists(), (result.stdout, result.stderr)
        assert patched.gate().returncode != 0

    patched.install(STEP_6[:1])
    assert not mark.exists()
    refused()  # the canon still has the old loader
    patched.install(STEP_6[1:])
    assert mark.exists() and "new" in loader.read_text()
    assert loader.stat().st_mode & 0o777 == 0o750 and [path.name for path in loader.parent.iterdir()] == [loader.name]
    (patched.root / "slots.py").write_text("old", encoding="utf-8")
    refused()  # and the mark of the complete patch is gone as well


@pytest.mark.parametrize(("argv", "cwd", "env", "found"), [
    (["python3", "{root}/slots.py"], "/", {}, True),
    (["python3", "{link}/slots.py"], "/", {}, True),
    (["python3", "slots.py"], "{root}", {}, True),
    (["python3", "-m", "slots"], "{root}", {}, True),
    (["python3", "-m", "slots"], "/", {"PYTHONPATH": "/srv/lib:{root}"}, True),
    (["python3", "-m", "slots"], "{root}/..", {"PYTHONPATH": "autopost"}, True),
    (["python3", "-c", "import sys; sys.path.insert(0,'{root}'); import slots"], "/", {}, True),
    (["python3", "./autopost/post-adhoc.py", "spec.json"], "{root}/..", {}, True),
    (["flock", "-n", "/tmp/lock", "python3", "{root}/slots.py"], "/", {}, True),
    (["/bin/sh", "-c", "cd {root} && python3 -m slots >> cron.log 2>&1"], "/", {}, True),
    (["sudo", "-n", "bash", "-c", "cd '{root}'; python3 slots.py --status"], "/", {}, True),
    (["bash"], "{root}", {}, True),  # from here the known false hits
    (["bash"], "{root}/media", {}, True),
    (["tail", "-f", "{root}/slots.log"], "/", {}, True),
    (["sleep", "60"], "/", {"CF_YOURHELP_HANDOFF_CONFIG": "{root}/.tgcamp-handoff.json"}, True),
    (["/bin/bash", "{canon}/intake/push-slots.sh"], "/", {}, True),
    (["sh", "-c", "sleep 5; ./push-slots.sh"], "{canon}/intake", {}, True),
    (["bash"], "{canon}", {}, False),  # editors and agent sessions live in the canon for days
    (["vim", "slots.json"], "{canon}/intake", {"PWD": "{canon}/intake"}, False),
    (["python3", "/srv/other/slots.py"], "/srv/other", {"PYTHONPATH": "/srv/other"}, False),
    (["python3", "-m", "slots"], "/", {}, False),
    (["python3", "{root}-patch/after/slots.py"], "{root}-patch", {"PYTHONPATH": "{root}-patch"}, False),
])
def test_receipt_gate_counts_every_old_process_that_points_into_the_legacy_directory(patched, argv, cwd, env, found):
    patched.install()
    patched.process(argv, cwd, env)
    for given in (patched.root, patched.root.parent / "link"):
        result = patched.gate(given=given)  # the exact output leaves no place for a secret of the process
        assert (result.returncode, result.stdout) == ((1, "4242 a) name\n") if found else CLEAR), result.stderr
        assert not result.stderr
    patched.process(argv, cwd, env, started=10**12)
    assert patched.gate().returncode == 0
    patched.process(argv, cwd, env)
    (patched.proc / "sys/kernel/random/boot_id").write_text("another boot\n")  # the patch is older than every process
    assert patched.gate().returncode == 0


@pytest.mark.parametrize("name", ["cmdline", "environ"])
def test_receipt_gate_refuses_an_unreadable_process_and_skips_a_finished_one(patched, name):
    patched.install()
    entry = patched.process(cwd="{root}")
    (entry / name).unlink()
    result = patched.gate()
    assert (result.returncode, result.stdout) == CLEAR, result.stderr
    (entry / name).mkdir()  # a read error for any user, root included
    result = patched.gate()
    assert (result.returncode, result.stdout) == (1, "4242 не прочитан: IsADirectoryError\n"), result.stderr
    assert "synthetic-secret" not in result.stdout + result.stderr


def test_receipt_gate_leaves_out_itself_and_the_shell_it_was_started_from(patched):
    patched.install()
    boot = (patched.keep / "installed").read_text().split()[0]
    (patched.keep / "installed").write_text(f"{boot}\n1e12 0\n")  # every process below is older than the patch
    patched.process(cwd="{root}")
    link = "".join(f'ln -s "/proc/{pid}" "{patched.proc}/{pid}"\n' for pid in ("$$", "$PPID"))
    result = patched.gate(before='cd "$L"\n', stubs={"sudo": f'test "$1" = -n || exit 98\nshift\n{link}exec "$@"'})
    assert (result.returncode, result.stdout) == (1, "4242 a) name\n"), result.stderr
    assert len([entry for entry in patched.proc.iterdir() if entry.name.isdigit()]) == 3


def test_receipt_handoff_step_requires_the_process_gate():
    step = RECEIPT.partition("10. **Передача.**")[2].partition("`cf --db")[0]
    assert "скрипта Д" in step and "кода 0" in step
    assert RECEIPT.count('/proc/uptime > "$KEEP/installed"') == 1  # only the last command of step 6 writes the mark
    places = [RECEIPT.index(text) for text in (*STEP_6, '/proc/uptime > "$KEEP/installed"', "7. **Издатель")]
    assert places == sorted(places)


def test_default_run_keeps_its_temporary_files_inside_the_checkout(pytestconfig):
    assert pytestconfig.getini("addopts") == ["--basetemp=.cf/pytest"]
