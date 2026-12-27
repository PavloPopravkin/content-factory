from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from content_factory.admin.auth import link_postiz_user, member_for
from content_factory.cli import app
from content_factory.config import load_tenant
from content_factory.models import Result, Role, State
from content_factory.storage import Store

runner = CliRunner()
ROOT = Path(__file__).parents[1]


def invoke(tmp_path, *args):
    return runner.invoke(app, ["--db", str(tmp_path / "db.sqlite3"), "--tenants-root", str(tmp_path / "tenants"), *args])


def demo(tmp_path):
    source = Path(__file__).parents[1] / "examples/tenants/demo"
    shutil.copytree(source, tmp_path / "tenants/demo")


def test_quick_start_cli(tmp_path, monkeypatch):
    demo(tmp_path)
    # A fixed Sunday avoids a clock-dependent weekly blackout in the test.
    monkeypatch.setattr("content_factory.cli.run_tick", lambda store, tenant, emit, mirror:
                        __import__("content_factory.scheduler", fromlist=["tick"]).tick(
                            store, tenant, clock=lambda: datetime(2026, 10, 25, 12, tzinfo=timezone.utc),
                            emit=emit, mirror=mirror))
    assert invoke(tmp_path, "tenant", "validate", str(tmp_path / "tenants/demo")).exit_code == 0
    assert invoke(tmp_path, "db", "migrate").exit_code == 0
    added = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", "2026-10-25T10:00:00Z", "--kind", "post",
                   "--channels", "demo-feed", "--caption", "Demo")
    assert added.exit_code == 0, added.output
    slot_id = added.output.strip()
    blocked = invoke(tmp_path, "tick", "--tenant", "demo")
    assert blocked.exit_code == 0 and "blocked=1" in blocked.output
    assert invoke(tmp_path, "slot", "approve", slot_id, "--actor", "cli:operator").exit_code == 1
    assert invoke(tmp_path, "approver", "add", "--tenant", "demo", "--actor", "cli:operator").exit_code == 0
    assert invoke(tmp_path, "approver", "list", "--tenant", "demo").output.split() == ["cli:operator"]
    assert invoke(tmp_path, "slot", "approve", slot_id, "--actor", "cli:operator").exit_code == 0
    result = invoke(tmp_path, "tick", "--tenant", "demo")
    assert result.exit_code == 0 and "published=1" in result.output
    repeat = invoke(tmp_path, "tick", "--tenant", "demo")
    assert repeat.exit_code == 0 and "published=0" in repeat.output and "skipped=1" in repeat.output
    status = invoke(tmp_path, "status", "--tenant", "demo")
    assert status.exit_code == 0 and "demo-feed=published" in status.output
    assert '  demo-feed: external_ids={"dry_id":' in status.output
    assert invoke(tmp_path, "slot", "cancel", slot_id, "--tenant", "demo").exit_code == 0
    with Store(tmp_path / "db.sqlite3") as store:
        assert store.get_slot("demo", slot_id).cancelled
        assert len(store.deliveries("demo")) == 1


def test_tick_has_its_own_exit_code_for_a_busy_lock(tmp_path, monkeypatch):
    demo(tmp_path)
    assert invoke(tmp_path, "db", "migrate").exit_code == 0
    with Store(tmp_path / "db.sqlite3") as store, store.lock():
        busy = invoke(tmp_path, "tick", "--tenant", "demo")
    assert busy.exit_code == 75 and "holds the database lock" in busy.output

    def fail(*args, **kwargs):
        raise ValueError("synthetic failure")

    monkeypatch.setattr("content_factory.cli.run_tick", fail)
    failed = invoke(tmp_path, "tick", "--tenant", "demo")
    assert failed.exit_code == 1 and "synthetic failure" in failed.output


def test_cli_fails_clearly_on_naive_at(tmp_path):
    demo(tmp_path)
    result = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", "2026-10-25T10:00:00",
                    "--kind", "post", "--channels", "demo-feed")
    assert result.exit_code == 1 and "timezone" in result.output


def test_cli_bad_tenant_and_channel(tmp_path):
    demo(tmp_path)
    result = invoke(tmp_path, "tick", "--tenant", "../other")
    assert result.exit_code == 1 and "invalid tenant slug" in result.output
    result = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", "2026-10-25T10:00:00Z",
                    "--kind", "post", "--channels", "other")
    assert result.exit_code == 1 and "unknown channel" in result.output


def test_cli_add_media_and_cancel_tenant_scope(tmp_path):
    demo(tmp_path)
    file = tmp_path / "photo.jpg"
    file.write_bytes(b"fake")
    added = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", "2026-10-25T10:00:00Z",
                   "--kind", "post", "--channels", "demo-feed", "--media", str(file))
    assert added.exit_code == 0, added.output
    slot_id = added.output.strip()
    assert invoke(tmp_path, "slot", "cancel", slot_id, "--tenant", "other").exit_code == 1
    with Store(tmp_path / "db.sqlite3") as store:
        slot = store.get_slot("demo", slot_id)
        assert store.media(slot)[0].source == str(file)
        assert not slot.cancelled


def add_slot(tmp_path, at="2026-10-25T10:00:00Z"):
    demo(tmp_path)
    added = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", at, "--kind", "post",
                   "--channels", "demo-feed", "--caption", "Demo")
    assert added.exit_code == 0, added.output
    return added.output.strip()


def test_slot_move_bumps_version_and_clears_approval(tmp_path):
    slot_id = add_slot(tmp_path)
    assert invoke(tmp_path, "approver", "add", "--tenant", "demo", "--actor", "cli:operator").exit_code == 0
    assert invoke(tmp_path, "slot", "approve", slot_id, "--actor", "cli:operator").exit_code == 0
    with Store(tmp_path / "db.sqlite3") as store:
        before = store.get_slot("demo", slot_id)
    assert before.version == 1 and before.approved_version == 1
    target = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=5)
    moved = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo", "--at", target.isoformat())
    assert moved.exit_code == 0, moved.output
    assert "v2" in moved.output and "approval cleared" in moved.output
    with Store(tmp_path / "db.sqlite3") as store:
        after = store.get_slot("demo", slot_id)
    assert after.at == target and after.version == 2
    assert after.approved_version is None and after.approved_hash is None
    assert after.caption == before.caption and not after.cancelled


def test_slot_move_refuses_another_tenants_slot(tmp_path):
    slot_id = add_slot(tmp_path)
    target = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    result = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "other", "--at", target)
    assert result.exit_code == 1
    with Store(tmp_path / "db.sqlite3") as store:
        slot = store.get_slot("demo", slot_id)
    assert slot.version == 1 and slot.at == datetime(2026, 10, 25, 10, tzinfo=timezone.utc)


def test_slot_move_refuses_naive_or_past_time(tmp_path):
    slot_id = add_slot(tmp_path)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    naive = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo",
                   "--at", future.replace(tzinfo=None).isoformat())
    assert naive.exit_code == 1 and "timezone" in naive.output
    past = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo",
                  "--at", (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    assert past.exit_code == 1 and "future" in past.output
    junk = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo", "--at", "tomorrow")
    assert junk.exit_code == 1 and "ISO 8601" in junk.output
    with Store(tmp_path / "db.sqlite3") as store:
        assert store.get_slot("demo", slot_id).version == 1


def test_slot_move_refuses_a_slot_with_a_delivery(tmp_path, monkeypatch):
    slot_id = add_slot(tmp_path)
    monkeypatch.setattr("content_factory.cli.run_tick", lambda store, tenant, emit, mirror:
                        __import__("content_factory.scheduler", fromlist=["tick"]).tick(
                            store, tenant, clock=lambda: datetime(2026, 10, 25, 12, tzinfo=timezone.utc),
                            emit=emit, mirror=mirror))
    assert invoke(tmp_path, "approver", "add", "--tenant", "demo", "--actor", "cli:operator").exit_code == 0
    assert invoke(tmp_path, "slot", "approve", slot_id, "--actor", "cli:operator").exit_code == 0
    assert "published=1" in invoke(tmp_path, "tick", "--tenant", "demo").output
    target = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    result = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo", "--at", target)
    assert result.exit_code == 1 and "after delivery started" in result.output
    with Store(tmp_path / "db.sqlite3") as store:
        slot = store.get_slot("demo", slot_id)
    assert slot.version == 1 and slot.approved_version == 1


def test_slot_move_cannot_overtake_a_delivery_that_begins_during_it(tmp_path, monkeypatch):
    """Review probe: a worker began a delivery right after `cf slot move` saw none, and the slot ended at v2 with a
    v1 delivery in `submitting`. The move now holds the write lock from its delivery check to the version bump."""
    slot_id = add_slot(tmp_path)
    outcome = []
    original = Store.deliveries
    with Store(tmp_path / "db.sqlite3") as worker:
        worker.db.execute("PRAGMA busy_timeout=50")
        stale = worker.get_slot("demo", slot_id)

        def interleave(self, tenant, slot_id=None):
            rows = original(self, tenant, slot_id)
            if self is not worker and not rows and not outcome:
                try:
                    worker.begin_delivery(stale, "demo-feed")
                    outcome.append("began")
                except sqlite3.OperationalError:
                    outcome.append("locked")
            return rows

        monkeypatch.setattr(Store, "deliveries", interleave)
        target = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
        moved = invoke(tmp_path, "slot", "move", slot_id, "--tenant", "demo", "--at", target.isoformat())
        monkeypatch.setattr(Store, "deliveries", original)
        assert moved.exit_code == 0 and "v2" in moved.output, moved.output
        assert outcome == ["locked"]
        assert worker.deliveries("demo", slot_id) == []
        with pytest.raises(ValueError, match="stale slot"):
            worker.begin_delivery(stale, "demo-feed")


def test_status_prints_only_safe_receipt_fields(tmp_path):
    """An imported legacy receipt keeps the old system's whole dictionary, credentials included."""
    slot_id = add_slot(tmp_path)
    receipt = {"message_id": 4417, "message_ids": [4417, 4418], "url": "https://t.me/demo/4417?token=SYNTH-URL-TOKEN#top",
               "permalink": "https://user:SYNTH-PASSWORD@example.test/p/9?sig=SYNTH-SIG",
               "access_token": "SYNTH-ACCESS", "Api-Key": "SYNTH-APIKEY", "clientSecret": "SYNTH-SECRET",
               "refresh_token": "SYNTH-REFRESH", "cookie": "SYNTH-COOKIE", "signature": "SYNTH-SIGNATURE",
               "containers": [{"id": "c1", "auth": "SYNTH-AUTH"}], "raw_response": {"note": "SYNTH-RAW"}, "note": "SYNTH-NOTE"}
    with Store(tmp_path / "db.sqlite3") as store:
        delivery = store.begin_delivery(store.get_slot("demo", slot_id), "demo-feed")
        store.checkpoint(delivery, Result(state=State.PUBLISHED, external_ids=receipt))
    status = invoke(tmp_path, "status", "--tenant", "demo")
    assert status.exit_code == 0, status.output
    line = next(row for row in status.output.splitlines() if "external_ids=" in row)
    assert '"message_id":4417' in line and '"message_ids":[4417,4418]' in line
    assert '"url":"https://t.me/demo/4417"' in line and '"permalink":"https://example.test/p/9"' in line
    assert '"containers":[{"auth":"***","id":"c1"}]' in line
    for key in ("access_token", "Api-Key", "clientSecret", "refresh_token", "cookie", "signature"):
        assert f'"{key}":"***"' in line
    assert "(+2 not shown)" in line  # raw_response and note
    assert "SYNTH" not in status.output and "raw_response" not in line


def test_status_masks_a_url_and_a_token_in_a_stored_error(tmp_path):
    slot_id = add_slot(tmp_path)
    with Store(tmp_path / "db.sqlite3") as store:
        delivery = store.begin_delivery(store.get_slot("demo", slot_id), "demo-feed")
        store.checkpoint(delivery, Result(state=State.FAILED, error=(
            "provider HTTP 400: https://media.test/a.jpg?key=SYNTH-KEY 1234567890:SYNTH-AbCdEfGhIjKlMnOpQrStUvWx")))
    status = invoke(tmp_path, "status", "--tenant", "demo")
    assert status.exit_code == 0 and "  demo-feed: provider HTTP 400: *** ***" in status.output, status.output
    assert "SYNTH" not in status.output and "media.test" not in status.output


def test_status_receipt_view_keeps_publisher_ids(tmp_path):
    from content_factory.receipt_view import safe_receipt
    kept = {"dry_id": "d1", "post_id": "p1", "ig_id": "i1", "release_id": "r1", "story_ids": ["s1"], "stage": "promoted",
            "publish_date": "2026-10-25T10:00:00.000Z", "sequence_complete": True, "network": "instagram",
            "video_sessions": ["v1"], "video_post_ids": {"v1": "p2"}, "photo_uploads": ["u1"], "name": "accounts/1/posts/2"}
    assert safe_receipt(kept) == (kept, 0)


def add_member(tmp_path, tg_user_id, role="admin"):
    result = invoke(tmp_path, "member", "add", "--tenant", "demo", "--tg-user-id", str(tg_user_id),
                    "--display-name", f"Member {tg_user_id}", "--language", "uk", "--role", role)
    assert result.exit_code == 0, result.output
    return result.output.strip()


def link(tmp_path, member_id, postiz_user="postiz-user-1", tenant="demo"):
    return invoke(tmp_path, "admin", "link-postiz-user", "--tenant", tenant, "--member-id", member_id,
                  "--postiz-user", postiz_user)


def test_admin_link_postiz_user_is_idempotent(tmp_path):
    demo(tmp_path)
    member_id = add_member(tmp_path, 11)
    first = link(tmp_path, member_id)
    assert first.exit_code == 0 and first.output.startswith("linked "), first.output
    again = link(tmp_path, member_id)
    assert again.exit_code == 0 and again.output.startswith("already linked "), again.output
    with Store(tmp_path / "db.sqlite3") as store:
        assert member_for(store, "demo", "postiz-user-1").id == member_id
        assert store.db.execute("SELECT count(*) FROM member_postiz_user").fetchone()[0] == 1
        assert store.db.execute("SELECT count(*) FROM event_log WHERE event='postiz_user_linked'").fetchone()[0] == 1


def test_admin_link_postiz_user_is_idempotent_under_concurrency(tmp_path):
    """Two container starts racing on the same link: both succeed, one link row and one audit event."""
    demo(tmp_path)
    member_id = add_member(tmp_path, 11)

    def run(_):
        with Store(tmp_path / "db.sqlite3") as store:
            return link_postiz_user(store, "demo", member_id, "postiz-user-1")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(run, range(8)))
    assert sorted(results) == [False] * 7 + [True]
    with Store(tmp_path / "db.sqlite3") as store:
        assert member_for(store, "demo", "postiz-user-1").id == member_id
        assert store.db.execute("SELECT count(*) FROM member_postiz_user").fetchone()[0] == 1
        assert store.db.execute("SELECT count(*) FROM event_log WHERE event='postiz_user_linked'").fetchone()[0] == 1


def test_admin_link_postiz_user_never_moves_or_invents_a_link(tmp_path):
    demo(tmp_path)
    admin = add_member(tmp_path, 11)
    approver = add_member(tmp_path, 12, "approver")
    assert link(tmp_path, admin).exit_code == 0
    moved = link(tmp_path, approver)  # moving must go through unlink, which ends the old member's sessions
    assert moved.exit_code == 1 and "unlink it" in moved.output
    second_user = link(tmp_path, admin, postiz_user="postiz-user-2")  # one member has one Postiz user
    assert second_user.exit_code == 1 and "cannot link" in second_user.output
    unknown = link(tmp_path, "no-such-member", postiz_user="postiz-user-3")
    assert unknown.exit_code == 1 and "not found" in unknown.output
    spaced = link(tmp_path, approver, postiz_user="has space")
    assert spaced.exit_code == 1 and "plain id" in spaced.output
    foreign = link(tmp_path, admin, tenant="../other")
    assert foreign.exit_code == 1 and "invalid tenant slug" in foreign.output
    with Store(tmp_path / "db.sqlite3") as store:
        assert member_for(store, "demo", "postiz-user-1").id == admin
        assert store.db.execute("SELECT count(*) FROM member_postiz_user").fetchone()[0] == 1


def test_shadow_entry_restores_the_admin_link_after_a_refresh(tmp_path):
    """deploy/shadow/entry.sh as the shadow container runs it, with `python -m uvicorn` replaced by a recorder."""
    tenants = tmp_path / "tenants"
    shutil.copytree(ROOT / "tenants/yourhelp", tenants / "yourhelp")
    source_yaml = tenants / "yourhelp/tenant.yaml"
    source_bytes = source_yaml.read_bytes()
    for path in (source_yaml, *source_yaml.parent.iterdir(), source_yaml.parent):
        path.chmod(0o555 if path.is_dir() else 0o444)  # the compose file mounts the tenant read-only
    shim = tmp_path / "bin/python"
    shim.parent.mkdir()
    shim.write_text('#!/bin/sh\nif [ "$1 $2" = "-m uvicorn" ]; then shift 2; echo "$*" > "$UVICORN_ARGS"; '
                    'echo "$CF_TENANTS_ROOT" > "$UVICORN_ARGS.root"; exit 0; fi\n'
                    f'exec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    (tmp_path / "tmp").mkdir()
    db = tmp_path / "shadow/shadow.sqlite3"
    args = tmp_path / "uvicorn.args"
    env = {**os.environ, "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": str(ROOT / "src"),
           "TMPDIR": str(tmp_path / "tmp"),
           "CF_DB": str(db), "CF_TENANTS_ROOT": str(tenants), "CF_SHADOW_TENANT": "yourhelp",
           "CF_SHADOW_MEMBER_TG_USER_ID": "4027", "CF_SHADOW_MEMBER_NAME": "Shadow Admin",
           "CF_SHADOW_POSTIZ_USER_ID": "shadow-user", "CF_SHADOW_POSTIZ_ORG_ID": "yourhelp-shadow",
           "CF_SHADOW_POSTIZ_KEY_REF": "YOURHELP_SHADOW_POSTIZ_KEY", "UVICORN_ARGS": str(args)}

    def start():
        args.unlink(missing_ok=True)
        done = subprocess.run(["sh", str(ROOT / "deploy/shadow/entry.sh")], env=env, capture_output=True, text=True,
                              timeout=120)
        assert done.returncode == 0, done.stderr
        assert args.read_text().split() == ["content_factory.admin.app:app_from_env", "--factory", "--host", "0.0.0.0",
                                            "--port", "8800", "--workers", "1"]
        # The admin serves from a private copy of the tenant that carries the shadow organisation.
        served = Path(Path(f"{args}.root").read_text().strip())
        assert served != tenants and served.parent == tmp_path / "tmp"
        shadow = load_tenant(served / "yourhelp/tenant.yaml")
        assert (shadow.postiz_org_id, shadow.postiz_api_key_ref) == ("yourhelp-shadow", "YOURHELP_SHADOW_POSTIZ_KEY")
        assert shadow.channels == load_tenant(source_yaml).channels
        assert source_yaml.read_bytes() == source_bytes
        with Store(db) as store:
            org = tuple(store.db.execute("SELECT postiz_org_id, postiz_api_key_ref FROM tenant "
                                         "WHERE tenant_slug='yourhelp'").fetchone())
            return member_for(store, "yourhelp", "shadow-user"), len(store.members("yourhelp")), org

    member, members, org = start()
    assert (member.role, member.display_name, members) == (Role.ADMIN, "Shadow Admin", 1)
    assert org == ("yourhelp-shadow", "YOURHELP_SHADOW_POSTIZ_KEY")
    assert start()[:2] == (member, 1)  # a plain restart changes nothing
    db.unlink()  # shadow_yh_refresh.sh renames a fresh import over the database: no members, no links
    renewed, members, _ = start()
    assert (renewed.role, members) == (Role.ADMIN, 1)
    # The repository YAML itself carries no shadow key: the organisation exists only in the copy.
    assert load_tenant(ROOT / "tenants/yourhelp/tenant.yaml").postiz_org_id is None
    for name in ("CF_SHADOW_POSTIZ_USER_ID", "CF_SHADOW_POSTIZ_ORG_ID", "CF_SHADOW_POSTIZ_KEY_REF"):
        missing = subprocess.run(["sh", str(ROOT / "deploy/shadow/entry.sh")], capture_output=True, text=True,
                                 env={**env, name: ""})
        assert missing.returncode != 0 and name in missing.stderr


def test_status_receipt_view_hides_sessions_and_unknown_nested_fields():
    from content_factory.receipt_view import safe_receipt
    shown, hidden = safe_receipt({
        "post_id": "p1", "session_id": "SYNTH-SESSION",
        "containers": [{"id": "c1", "upload_url": "https://u.example/x?sig=1", "auth_hint": "SYNTH-AUTH", "note": "SYNTH-NOTE"}],
    })
    text = repr(shown)
    assert shown["post_id"] == "p1" and "c1" in text
    assert "SYNTH-SESSION" not in text and "SYNTH-AUTH" not in text and "SYNTH-NOTE" not in text and "sig=1" not in text
