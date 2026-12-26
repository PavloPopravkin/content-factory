import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from content_factory.cli import app
from content_factory.models import Result, State
from content_factory.scheduler import tick
from content_factory.storage import Store

runner = CliRunner()


def invoke(tmp_path, *args):
    return runner.invoke(app, ["--db", str(tmp_path / "db.sqlite3"), "--tenants-root", str(tmp_path / "tenants"), *args])


def demo(tmp_path):
    source = Path(__file__).parents[1] / "examples/tenants/demo"
    shutil.copytree(source, tmp_path / "tenants/demo")


def test_quick_start_cli(tmp_path, monkeypatch):
    demo(tmp_path)
    # A fixed Sunday avoids a clock-dependent weekly blackout in the test.
    monkeypatch.setattr("content_factory.cli.run_tick", lambda store, tenant, emit:
                        __import__("content_factory.scheduler", fromlist=["tick"]).tick(
                            store, tenant, clock=lambda: datetime(2026, 10, 25, 12, tzinfo=timezone.utc), emit=emit))
    assert invoke(tmp_path, "tenant", "validate", str(tmp_path / "tenants/demo")).exit_code == 0
    assert invoke(tmp_path, "db", "migrate").exit_code == 0
    added = invoke(tmp_path, "slot", "add", "--tenant", "demo", "--at", "2026-10-25T10:00:00Z", "--kind", "post",
                   "--channels", "demo-feed", "--caption", "Demo")
    assert added.exit_code == 0, added.output
    slot_id = added.output.strip()
    blocked = invoke(tmp_path, "tick", "--tenant", "demo")
    assert blocked.exit_code == 0 and "blocked=1" in blocked.output
    assert invoke(tmp_path, "slot", "approve", slot_id).exit_code == 0
    result = invoke(tmp_path, "tick", "--tenant", "demo")
    assert result.exit_code == 0 and "published=1" in result.output
    repeat = invoke(tmp_path, "tick", "--tenant", "demo")
    assert repeat.exit_code == 0 and "published=0" in repeat.output and "skipped=1" in repeat.output
    status = invoke(tmp_path, "status", "--tenant", "demo")
    assert status.exit_code == 0 and "demo-feed=published" in status.output
    assert invoke(tmp_path, "slot", "cancel", slot_id, "--tenant", "demo").exit_code == 0
    with Store(tmp_path / "db.sqlite3") as store:
        assert store.get_slot("demo", slot_id).cancelled
        assert len(store.deliveries("demo")) == 1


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


def test_resolve_unknown_audits_without_resend(tmp_path, slot, tenant, now, offline_http):
    demo(tmp_path)
    with Store(tmp_path / "db.sqlite3") as store:
        store.migrate()
        store.register(tenant)
        store.add_slot(slot)
        delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
        store.checkpoint(delivery, Result(state=State.UNKNOWN, error="timeout"))
    assert delivery.id in invoke(tmp_path, "status", "--tenant", tenant.slug).output
    args = ("resolve", delivery.id, "--tenant", tenant.slug, "--outcome", "published",
            "--evidence", "review-42")
    assert invoke(tmp_path, *args).exit_code == 1
    assert invoke(tmp_path, *args[:5], "accepted", *args[6:]).exit_code == 2
    args += ("--external-id", "r1", "--external-id", "r2")
    result = invoke(tmp_path, *args)
    assert result.exit_code == 0, result.output
    assert invoke(tmp_path, *args).exit_code == 1
    with Store(tmp_path / "db.sqlite3") as store:
        tick(store, tenant, clock=lambda: now)
        assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED
        assert [p.external_id for p in store.parts(tenant.slug, delivery.id)] == ["r1", "r2"]
        events = store.db.execute("SELECT details FROM event_log WHERE event='manual_resolution' AND delivery_id=?",
                                  (delivery.id,)).fetchall()
        assert len(events) == 1
        assert json.loads(events[0][0]) == {"from": "unknown", "to": "published", "evidence": "review-42",
                                          "external_ids": ["r1", "r2"]}
    assert not offline_http.calls


def test_status_flags_release_url_without_printing_it(tmp_path, slot, tenant, now):
    demo(tmp_path)
    with Store(tmp_path / "db.sqlite3") as store:
        store.migrate()
        store.register(tenant)
        store.add_slot(slot)
        delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
        url = "https://social.test/r1"
        store.checkpoint(delivery, Result(state=State.UNKNOWN, error="timeout", external_ids={"release_url": url}))
    status = invoke(tmp_path, "status", "--tenant", tenant.slug)
    assert "release_url=recorded" in status.output and url not in status.output
    assert "timeout" in status.output
    result = invoke(tmp_path, "resolve", delivery.id, "--tenant", tenant.slug,
                    "--outcome", "failed", "--evidence", "review-42")
    assert result.exit_code == 1 and "partial" in result.output
