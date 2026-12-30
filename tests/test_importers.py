from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from typer.testing import CliRunner
import pytest
import yaml

from content_factory.cli import app
from content_factory.config import load_tenant
from content_factory.importers.autopost import read_autopost
from content_factory.importers.yourhelp import read_yourhelp
from content_factory.library.catalog import available_assets
from content_factory.models import ActivePublisher, Asset, State
from content_factory.scheduler import tick
from content_factory.storage import Store, Via

RUNNER = CliRunner()
NOW = datetime(2026, 12, 14, 8, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[1]


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_journal(path, rows):
    path.write_text("".join((json.dumps(row) if not isinstance(row, str) else row) + "\n" for row in rows),
                    encoding="utf-8")
    return path


@pytest.mark.parametrize("for_match", [False, True])
@pytest.mark.parametrize("invalid", [0, "0", -1, "bad", True])
def test_yourhelp_provisional_telegram_ids_are_not_publication_evidence(tmp_path, for_match, invalid):
    row = {"id": "p1", "at": "2026-12-10T12:00", "kind": "photos", "channels": ["tgcamp"],
           "caption": "Synthetic", "urls": ["https://example.test/a.jpg"]}
    plan = write_json(tmp_path / "slots.json", [row])
    write_json(tmp_path / "slots-state.json", {"p1": {"status": "posted", "ts": "2026-12-10T12:01+02:00",
               "successful_channels": ["tgcamp"], "result": {"tgcamp": {"message_ids": [71, invalid]}}}})
    report = read_yourhelp(plan, now=NOW, for_match=for_match)
    entry, = report.entries
    assert entry.receipts["tgcamp"].state == State.UNKNOWN
    assert entry.receipts["tgcamp"].fields["message_ids"] == [71]


@pytest.mark.parametrize("status", ["progress", "confirmed"])
def test_yourhelp_mixed_telegram_progress_preserves_known_ids(tmp_path, status):
    row = {"id": "p1", "at": "2026-12-10T12:00", "kind": "photos", "channels": ["tgcamp", "fb"],
           "caption": "Synthetic", "urls": ["https://example.test/a.jpg"]}
    plan = write_json(tmp_path / "slots.json", [row])
    write_journal(tmp_path / "posted.jsonl", [
        {"id": "p1", "ts": "2026-12-10T12:01+02:00", "ch": "tgcamp", "event": status,
         "progress": {"message_ids": [71, 0]}},
        {"id": "p1", "ts": "2026-12-10T12:02+02:00", "ch": "fb", "event": "confirmed",
         "result": {"fb": {"post_id": "fb-71"}}},
    ])
    entry, = read_yourhelp(plan, now=NOW, for_match=True).entries
    assert entry.receipts["tgcamp"].state == State.UNKNOWN
    assert entry.receipts["tgcamp"].fields["message_ids"] == [71]
    assert entry.receipts["fb"].state == State.PUBLISHED


@pytest.mark.parametrize("for_match", [False, True])
def test_yourhelp_invalid_state_ids_do_not_replace_valid_journal_ids(tmp_path, for_match):
    row = {"id": "p1", "at": "2026-12-10T12:00", "kind": "photos", "channels": ["tgcamp"],
           "caption": "Synthetic", "urls": ["https://example.test/a.jpg"]}
    plan = write_json(tmp_path / "slots.json", [row])
    write_json(tmp_path / "slots-state.json", {"p1": {"status": "posted", "ts": "2026-12-10T12:02+02:00",
               "result": {"tgcamp": {"message_ids": [0]}}}})
    write_journal(tmp_path / "posted.jsonl", [
        {"id": "p1", "ts": "2026-12-10T12:01+02:00", "ch": "tgcamp", "event": "confirmed",
         "result": {"tgcamp": {"message_ids": [41]}}},
    ])
    entry, = read_yourhelp(plan, now=NOW, for_match=for_match).entries
    assert entry.receipts["tgcamp"].state == State.PUBLISHED
    assert entry.receipts["tgcamp"].fields["message_ids"] == [41]


def make_tenant(root, slug, fixture):
    config = yaml.safe_load((ROOT / "tenants/wwg/tenant.yaml").read_text())
    config.update(slug=slug, name=slug, kind="charity")
    config.pop("facts_ref")
    config.pop("facts_version")
    config["schedule"].pop("per_channel_caps")
    types = {"fb": "fb_page", "ig": "ig", "gbp": "gmb", "tgcamp": "tg_channel"}
    config["channels"] = [
        {"id": f"{slug}-{token}", "type": types[token], "publisher": "dry", "external_id": f"dry-{slug}-{token}",
         "secret_ref": "TEST_SECRET", "capabilities": ["post", "story", "reel"],
         "active_publisher": f"legacy_{fixture}"}
        for token in ("fb", "ig", "gbp" if fixture == "autopost" else "tgcamp")
    ]
    directory = root / slug
    directory.mkdir(parents=True)
    (directory / "tenant.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (directory / "policy.md").write_text("Fixture policy", encoding="utf-8")


def invoke(tmp_path, importer, source, tenant, *args):
    result = RUNNER.invoke(app, ["--tenants-root", str(tmp_path / "tenants"), "import", importer,
                                 "--tenant", tenant, "--source", str(source), "--db",
                                 str(tmp_path / "db" / "factory.sqlite3"), *args])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def snapshot(store):
    return list(store.db.iterdump())


def test_yourhelp_import_is_read_only_until_apply_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    sent = {"id": "sent", "at": "2026-12-10T12:00", "kind": "photos", "channels": ["fb", "ig", "tgcamp"],
            "urls": ["https://example.test/used.jpg"], "caption": "Sent"}
    future = {"id": "future", "at": "2026-12-15T12:00", "kind": "reel", "channels": ["ig"],
              "file": "media/absent.mp4", "urls": [], "caption": "Future"}
    source = write_json(tmp_path / "slots.json", [sent, future, future | {"id": "bad", "channels": [{}]},
                                                 sent | {"id": "past"}, future | {"id": "manual", "ask": True}])
    state = write_json(tmp_path / "slots-state.json", {
        "sent": {"status": "posted", "ts": "2026-12-10T12:03:00+02:00", "result": {
            "fb": {"post_id": "page_post", "url": "https://example.test/post"},
            "tgcamp": {"chat_id": -123, "message_ids": [10, 11]}},
            "delivery": {"channels": {"ig": {"status": "exhausted", "progress": {}}}}}
    })
    originals = {path: path.read_bytes() for path in (source, state)}
    summary = invoke(tmp_path, "yourhelp", source, "yourhelp")
    assert "total=5 published=1 planned=1 skipped=3" in summary
    assert "invalid channels" in summary and "held for manual approval" in summary
    assert not (tmp_path / "db").exists()

    make_tenant(tmp_path / "tenants", "yourhelp", "yourhelp")
    make_tenant(tmp_path / "tenants", "other", "yourhelp")
    db = tmp_path / "db" / "factory.sqlite3"
    assert "added=2 existing=0" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    assert "added=2 existing=0" in invoke(tmp_path, "yourhelp", source, "other", "--apply")
    with Store(db) as store:
        before = snapshot(store)
        slots = store.slots("yourhelp")
        historical, future_slot = slots
        assert historical.at.isoformat() == "2026-12-10T10:03:00+00:00"
        assert set(historical.channel_ids) == {"yourhelp-fb", "yourhelp-tgcamp"}
        deliveries = {delivery.channel_id: delivery for delivery in store.deliveries("yourhelp", historical.id)}
        assert all(delivery.state == State.PUBLISHED for delivery in deliveries.values())
        fb = deliveries["yourhelp-fb"]
        assert [(part.external_id, part.url) for part in store.parts("yourhelp", fb.id)] == [
            ("page_post", "https://example.test/post")]
        tg = deliveries["yourhelp-tgcamp"]
        assert [part.external_id for part in store.parts("yourhelp", tg.id)] == ["10", "11"]
        assert not store.deliveries("yourhelp", future_slot.id)
        assert not store.approvals("yourhelp", historical.id)
        approval, = store.approvals("yourhelp", future_slot.id)
        assert (approval.actor, approval.via) == ("import:yourhelp", Via.IMPORT)
        assert future_slot.approved_version is None
        assert json.loads(store.db.execute(
            "SELECT details FROM event_log WHERE tenant_slug=? AND event='legacy_approval_imported'",
            ("yourhelp",)).fetchone()[0]) == {
                "actor": "import:yourhelp", "via": "import", "reason": "legacy approval"}
        assert store.media(future_slot)[0].source == str(tmp_path / "media/absent.mp4")
        # The plan page dates a shadow plan's snapshot from this row (B3).
        run, = store.db.execute("SELECT details FROM event_log WHERE tenant_slug=? AND event='legacy_import_run'",
                                ("yourhelp",))
        assert json.loads(run[0]) == {"importer": "yourhelp", "total": 5, "published": 1, "planned": 1,
                                      "skipped": 3, "added": 2, "existing": 0}
        assert {slot.id for slot in slots}.isdisjoint(slot.id for slot in store.slots("other"))
        assert not list(store.db.execute("PRAGMA foreign_key_check"))
    assert "added=0 existing=2" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(db) as store:
        assert snapshot(store) == before
        # The curator must also exclude existing or subsequently registered library assets at the same address.
        old = Asset(tenant_slug="yourhelp", source=sent["urls"][0], kind="photo")
        other = Asset(tenant_slug="other", source=sent["urls"][0], kind="photo")
        store.add_asset(old)
        store.add_asset(other)
        assert old.id not in {asset.id for asset in available_assets(store, "yourhelp")}
        assert other.id not in {asset.id for asset in available_assets(store, "other")}
        # The same address in a tenant without an imported history remains available.
        fresh = Asset(tenant_slug="yourhelp", source="https://example.test/new.jpg", kind="photo")
        store.add_asset(fresh)
        assert fresh.id in {asset.id for asset in available_assets(store, "yourhelp")}
    assert {path: path.read_bytes() for path in originals} == originals
    assert not (tmp_path / ".slots.lock").exists()


def test_yourhelp_reel_gives_every_channel_what_legacy_would_send(tmp_path, monkeypatch):
    """A real plan row: slots.publish_channel uploads `file` to Facebook and Telegram and gives Instagram the URL."""
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    make_tenant(tmp_path / "tenants", "yourhelp", "yourhelp")
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels/r1.mp4").write_bytes(b"synthetic video")
    url = "https://example.test/r1.mp4"
    source = write_json(tmp_path / "slots.json", [
        {"id": "r1", "at": "2026-12-15T12:00", "kind": "reel", "channels": ["fb", "ig", "tgcamp"],
         "file": "reels/r1.mp4", "urls": [url], "caption": "Shared words", "tg_caption": "Telegram words"}])
    invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        slot, = store.slots("yourhelp")
        sent = {channel["config"]["id"]: (channel["text"], [item.get("source", item["sha256"]) for item in channel["media"]])
                for channel in store.payload(slot)["channels"]}
    digest = hashlib.sha256(b"synthetic video").hexdigest()
    assert sent == {"yourhelp-fb": ("Shared words", [digest]), "yourhelp-ig": ("Shared words", [url]),
                    "yourhelp-tgcamp": ("Telegram words", [digest])}
    # A later plan with other words does not touch the imported slot, its channels' content included.
    row = json.loads(source.read_text())[0]
    write_json(source, [{**row, "tg_caption": "Later words", "urls": ["https://example.test/later.mp4"]}])
    assert "added=0 existing=1" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        assert store.slots("yourhelp") == [slot]


def test_yourhelp_refresh_pending_takes_text_and_media_from_the_plan(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    make_tenant(tmp_path / "tenants", "yourhelp", "yourhelp")
    one, two, three = (f"https://example.test/{n}.jpg" for n in range(3))
    row = {"at": "2026-12-15T12:00", "kind": "photos", "channels": ["fb", "tgcamp"], "urls": [one],
           "caption": "Shared words", "tg_caption": "Telegram words"}
    names = ("changed", "same", "delivered", "cancelled", "other kind", "moved")
    source = write_json(tmp_path / "slots.json", [row | {"id": name} for name in names])
    assert "added=6" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    db = tmp_path / "db/factory.sqlite3"
    with Store(db) as store:
        ids = {json.loads(details)["legacy_id"]: slot_id for slot_id, details in store.db.execute(
            "SELECT slot_id, details FROM event_log WHERE event='legacy_slot_imported'")}
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher='factory'")
            store.db.execute("UPDATE slot SET approved_version=1, approved_hash='synthetic'")
        store.begin_delivery(store.get_slot("yourhelp", ids["delivered"]), "yourhelp-fb")
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher='legacy_yourhelp'")
        store.cancel("yourhelp", ids["cancelled"])
        before = {name: store.get_slot("yourhelp", ident) for name, ident in ids.items()}
        assert before["changed"].approved_version == 1
    new = row | {"caption": "Later shared", "tg_caption": "Later telegram", "urls": [two, one], "tg_urls": [three]}
    write_json(source, [new | {"id": "changed"}, row | {"id": "same"}, new | {"id": "delivered"},
                        new | {"id": "cancelled"}, new | {"id": "other kind", "kind": "story"},
                        new | {"id": "moved", "at": "2026-12-15T13:00"}, row | {"id": "new"}])
    refused = RUNNER.invoke(app, ["--tenants-root", str(tmp_path / "tenants"), "import", "yourhelp", "--tenant",
                                  "yourhelp", "--source", str(source), "--db", str(db), "--refresh-pending"])
    assert refused.exit_code == 1 and "--apply" in refused.output, refused.output

    output = invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply", "--refresh-pending")
    assert "added=1 existing=6 refreshed=2" in output, output
    for name, reason in (("delivered", "delivery"), ("cancelled", "cancelled"), ("other kind", "kind"),
                         ("moved", "time")):
        assert any(ids[name] in line and reason in line for line in output.splitlines()), (name, output)
    assert ids["changed"] not in output and ids["same"] not in output and "Later" not in output
    with Store(db) as store:
        after = {name: store.get_slot("yourhelp", ident) for name, ident in ids.items()}
        for name in ("same", "delivered", "cancelled", "other kind"):
            assert after[name] == before[name], name
        for name in ("changed", "moved"):
            slot = after[name]
            assert (slot.version, slot.approved_version, slot.at) == (2, None, before[name].at)
            sent = {}
            for channel in slot.channel_ids:
                own = slot.for_channel(channel)
                sent[channel] = (own.caption, [asset.source for asset in store.media(own)])
            assert sent == {"yourhelp-fb": ("Later shared", [two, one]), "yourhelp-tgcamp": ("Later telegram", [three])}
        events = store.db.execute(
            "SELECT slot_id, details FROM event_log WHERE event='legacy_slot_refreshed'").fetchall()
        assert {event[0] for event in events} == {ids["changed"], ids["moved"]}
        assert not any("Later" in event[1] for event in events)
        assert not list(store.db.execute("PRAGMA foreign_key_check"))
        # A slot with a channel the factory owns belongs to the factory: the plan no longer changes it.
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-tgcamp'")
    write_json(source, [row | {"id": "changed"}])
    output = invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply", "--refresh-pending")
    assert "refreshed=0" in output, output
    assert any(ids["changed"] in line and "owned by factory" in line for line in output.splitlines()), output
    with Store(db) as store:
        assert store.get_slot("yourhelp", ids["changed"]) == after["changed"]


def test_yourhelp_history_keeps_what_each_channel_got(tmp_path):
    source = write_json(tmp_path / "slots.json", [
        {"id": "h1", "at": "2026-12-01T12:00", "kind": "reel", "channels": ["fb", "tgcamp"], "file": "reels/r1.mp4",
         "urls": ["https://example.test/r1.mp4"], "caption": "Shared words", "tg_caption": "Telegram words"}])
    write_json(tmp_path / "slots-state.json", {"h1": {
        "status": "posted", "ts": "2026-12-01T12:01:00+02:00", "result": {"fb": {"post_id": "1_2"}, "tgcamp": {"message_id": 7}}}})
    write_journal(tmp_path / "posted.jsonl", [])
    entry, = read_yourhelp(source, now=NOW).entries
    assert set(entry.receipts) == {"fb", "tgcamp"} and entry.media == [str(tmp_path / "reels/r1.mp4")]
    assert entry.contents == {"tgcamp": ("Telegram words", None)}


def test_yourhelp_media_root_replaces_the_directory_of_a_copied_plan(tmp_path):
    shutil.copytree(ROOT / "tenants/yourhelp", tmp_path / "tenants/yourhelp")
    source = write_json(tmp_path / "slots.json", [
        {"id": "next", "at": "2099-01-01T12:00", "kind": "reel", "channels": ["tgcamp"], "file": "reels/new.mp4"}])
    refused = RUNNER.invoke(app, ["--tenants-root", str(tmp_path / "tenants"), "import", "yourhelp", "--tenant",
                                  "yourhelp", "--source", str(source), "--media-root", "legacy"])
    assert refused.exit_code == 1 and "media root must be an absolute path" in refused.output
    assert "added=1" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--media-root", "/legacy/plan", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        slot, = store.slots("yourhelp")
        assert [asset.source for asset in store.media(slot)] == ["/legacy/plan/reels/new.mp4"]


def test_yourhelp_auto_planned_import_has_no_approval_audit(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    shutil.copytree(ROOT / "tenants/yourhelp", tmp_path / "tenants/yourhelp")
    source = write_json(tmp_path / "slots.json", [
        {"id": "next", "at": "2026-12-15T12:00", "kind": "photos", "channels": ["fb", "ig"]},
    ])

    assert "published=0 planned=1 skipped=0" in invoke(tmp_path, "yourhelp", source, "yourhelp")
    assert "added=1 existing=0" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    assert "added=0 existing=1" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        slot, = store.slots("yourhelp")
        assert slot.approved_version is None
        assert not store.approvals("yourhelp", slot.id)
        assert not store.deliveries("yourhelp", slot.id)
        assert not store.db.execute("SELECT 1 FROM event_log WHERE event='legacy_approval_imported'").fetchone()


def test_yourhelp_auto_planned_kind_requiring_approval_imports_with_audit(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    config_path = tmp_path / "tenants/yourhelp/tenant.yaml"
    shutil.copytree(ROOT / "tenants/yourhelp", config_path.parent)
    config = yaml.safe_load(config_path.read_text())
    config["approval"]["require_for_kinds"] = ["post"]
    config_path.write_text(yaml.safe_dump(config))
    source = write_json(tmp_path / "slots.json", [
        {"id": "next", "at": "2026-12-15T12:00", "kind": "photos", "channels": ["fb"]},
    ])

    assert "published=0 planned=1 skipped=0" in invoke(tmp_path, "yourhelp", source, "yourhelp")
    assert "added=1 existing=0" in invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        slot, = store.slots("yourhelp")
        approval, = store.db.execute("SELECT actor, via FROM approval WHERE slot_id=?", (slot.id,)).fetchall()
        assert tuple(approval) == ("import:yourhelp", Via.IMPORT)
        assert store.db.execute("SELECT 1 FROM event_log WHERE event='legacy_approval_imported'").fetchone()


def test_autopost_auto_charity_planned_import_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_autopost", partial(read_autopost, now=NOW))
    make_tenant(tmp_path / "tenants", "fixture", "autopost")
    config_path = tmp_path / "tenants/fixture/tenant.yaml"
    config = yaml.safe_load(config_path.read_text())
    assert config["kind"] == "charity"
    config["approval"] = {"mode": "auto"}
    config_path.write_text(yaml.safe_dump(config))
    plan = write_json(tmp_path / "slots.json", [
        {"id": "future", "kind": "photos", "channels": ["fb"], "at": "2026-12-15T11:00",
         "files": ["media/carousel.jpg"]},
    ])

    for args in ((), ("--apply",)):
        output = invoke(tmp_path, "autopost", plan, "fixture", *args)
        assert "total=1 published=0 planned=0 skipped=1" in output
        assert "planned import needs a tenant approval policy for this kind" in output
    db = tmp_path / "db/factory.sqlite3"
    if db.exists():
        with Store(db) as store:
            assert not store.slots("fixture")


def test_cutover_to_factory_is_refused_while_imported_planned_slots_wait(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    shutil.copytree(ROOT / "tenants/yourhelp", tmp_path / "tenants/yourhelp")
    source = write_json(tmp_path / "slots.json", [
        {"id": "a", "at": "2099-01-01T12:00", "kind": "photos", "channels": ["fb"]},
        {"id": "b", "at": "2099-01-02T12:00", "kind": "photos", "channels": ["fb", "ig"]},
    ])
    invoke(tmp_path, "yourhelp", source, "yourhelp", "--apply")
    with Store(tmp_path / "db/factory.sqlite3") as store:
        with pytest.raises(ValueError, match=r"2 imported planned slots"):
            store.set_active_publisher("yourhelp", "yourhelp-fb", ActivePublisher.FACTORY,
                                       expected=ActivePublisher.LEGACY_YOURHELP)
        assert store.active_publisher("yourhelp", "yourhelp-fb") == ActivePublisher.LEGACY_YOURHELP
        # A tgcamp transfer also requires the coordinated legacy locks and a next slot.
        with pytest.raises(ValueError, match="requires the legacy root and next slot"):
            store.set_active_publisher("yourhelp", "yourhelp-tgcamp", ActivePublisher.FACTORY,
                                       expected=ActivePublisher.LEGACY_YOURHELP)
        # A cancelled imported slot no longer holds the channel.
        for slot in store.slots("yourhelp"):
            store.cancel("yourhelp", slot.id)
        store.set_active_publisher("yourhelp", "yourhelp-fb", ActivePublisher.FACTORY,
                                   expected=ActivePublisher.LEGACY_YOURHELP)
        assert store.active_publisher("yourhelp", "yourhelp-fb") == ActivePublisher.FACTORY


def test_yourhelp_auto_planned_commerce_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    config_path = tmp_path / "tenants/yourhelp/tenant.yaml"
    shutil.copytree(ROOT / "tenants/yourhelp", config_path.parent)
    config = yaml.safe_load(config_path.read_text())
    config.update(kind="commerce", facts_ref="facts.json", facts_version="2026-12-15")
    config_path.write_text(yaml.safe_dump(config))
    source = write_json(tmp_path / "slots.json", [
        {"id": "next", "at": "2026-12-15T12:00", "kind": "photos", "channels": ["fb"]},
    ])
    db = tmp_path / "db/factory.sqlite3"

    for args in ((), ("--apply",)):
        result = RUNNER.invoke(app, ["--tenants-root", str(tmp_path / "tenants"), "import", "yourhelp", "--tenant",
                                     "yourhelp", "--source", str(source), "--db", str(db), *args])
        assert result.exit_code == 1
        assert "commerce tenants require approval.mode=manual" in result.output
    assert not db.exists()


def test_autopost_import_combines_journal_plan_and_partial_receipts(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_autopost", partial(read_autopost, now=NOW))
    shutil.copytree(ROOT / "tenants/wwg", tmp_path / "tenants/wwg")
    sent = {"id": "published", "kind": "photos", "channels": ["fb", "ig", "gbp"], "at": "2026-12-10T11:00",
            "files": ["media/carousel.jpg"], "channel_files": {"gbp": ["media/google.jpg"]}}
    plan = write_json(tmp_path / "slots.json", [sent, sent | {"id": "next", "at": "2026-12-15T11:00"}])
    posted = {"id": "published", "ts": "2026-12-10T11:06-06:00", "kind": "photos",
              "result": {"ig": {"media_id": "123"}, "gbp": {"name": "locations/123/posts/456", "state": "PROCESSING"}}}
    followup = posted | {"result": {"ig": {"media_id": "123", "url": "https://example.test/ig"}}}
    journal = write_journal(tmp_path / "posted.jsonl", [posted, followup, "{bad json"])
    for source in (journal, plan):
        output = invoke(tmp_path, "autopost", source, "wwg")
        assert "total=5 published=1 planned=1 skipped=3" in output
        assert "plan entry covered by journal" in output and "journal follow-up" in output
    assert not (tmp_path / "db").exists()
    assert "added=2 existing=0" in invoke(tmp_path, "autopost", journal, "wwg", "--apply")
    assert "added=0 existing=2" in invoke(tmp_path, "autopost", plan, "wwg", "--apply")
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        past, future = store.slots("wwg")
        assert past.at.isoformat() == "2026-12-10T17:06:00+00:00"
        assert [asset.source for asset in store.media(past)] == [
            str(tmp_path / "media/carousel.jpg"), str(tmp_path / "media/google.jpg")]
        deliveries = {delivery.channel_id: delivery for delivery in store.deliveries("wwg", past.id)}
        assert set(deliveries) == {"wwg-ig", "wwg-gbp"}
        assert deliveries["wwg-ig"].state == State.PUBLISHED
        assert store.parts("wwg", deliveries["wwg-ig"].id)[0].url == "https://example.test/ig"
        gbp = deliveries["wwg-gbp"]
        assert gbp.state == State.UNKNOWN and gbp.external_ids["state"] == "PROCESSING"
        assert store.parts("wwg", gbp.id)[0].external_id == "locations/123/posts/456"
        assert future.at.isoformat() == "2026-12-15T17:00:00+00:00"
        config = load_tenant(tmp_path / "tenants/wwg/tenant.yaml")
        assert config.kind == "commerce"
        approval, = store.approvals("wwg", future.id)
        assert (approval.actor, approval.via) == ("import:autopost", Via.IMPORT)
        assert approval.nonce is None
        assert future.approved_version is None
        # A matching cached approval still needs an authorizing row.
        with store.db:
            store.db.execute("UPDATE slot SET approved_version=?, approved_hash=? WHERE tenant_slug=? AND id=?",
                             (approval.slot_version, approval.content_hash, "wwg", future.id))
        assert store.check_approval(store.get_slot("wwg", future.id)).approved_version is None

        def unexpected_publisher(*args):
            raise AssertionError("archived delivery reached the publisher")

        outcome = tick(store, config, clock=lambda: NOW, factory=unexpected_publisher)
        assert outcome.reconciled == 0 and outcome.published == 0


def test_yourhelp_journal_only_archives_public_progress(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_yourhelp", partial(read_yourhelp, now=NOW))
    make_tenant(tmp_path / "tenants", "yourhelp", "yourhelp")
    sent = {"id": "partial", "kind": "photos", "channels": ["fb", "ig", "tgcamp"], "at": "2026-12-10T12:00",
            "urls": ["https://example.test/used.jpg"], "caption": "Sent"}
    broken = sent | {"id": "bad", "at": "2026-12-15T12:00", "urls": ["https://["]}
    plan = write_json(tmp_path / "slots.json", [sent, broken])
    event = {"id": "partial", "ts": "2026-12-10T12:05:00+02:00", "kind": "photos", "event": "progress"}
    write_journal(tmp_path / "posted.jsonl", [
        event | {"ch": "tgcamp", "progress": {"message_ids": [123]}},
        event | {"ch": "ig", "progress": {"media_id": "456"}},
        event | {"ch": []},
    ])
    assert "total=2 published=1 planned=0 skipped=1" in invoke(tmp_path, "yourhelp", plan, "yourhelp")
    assert "total=2 published=1 planned=0 skipped=1 added=1" in invoke(
        tmp_path, "yourhelp", plan, "yourhelp", "--apply")
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        archive = {d.channel_id: d for d in store.deliveries("yourhelp")}
        assert set(archive) == {"yourhelp-ig", "yourhelp-tgcamp"}
        instagram, telegram = archive["yourhelp-ig"], archive["yourhelp-tgcamp"]
        assert instagram.state == State.PUBLISHED
        assert telegram.state == State.UNKNOWN
        assert store.parts("yourhelp", instagram.id)[0].external_id == "456"
        assert store.parts("yourhelp", telegram.id)[0].external_id == "123"


def test_planned_import_skips_factory_channels_but_keeps_history(tmp_path, monkeypatch):
    monkeypatch.setattr("content_factory.cli.read_autopost", partial(read_autopost, now=NOW))
    config_dir = tmp_path / "tenants/wwg"
    shutil.copytree(ROOT / "tenants/wwg", config_dir)
    tenant_yaml = config_dir / "tenant.yaml"
    raw = yaml.safe_load(tenant_yaml.read_text())
    next(channel for channel in raw["channels"] if channel["id"] == "wwg-ig")["active_publisher"] = "factory"
    tenant_yaml.write_text(yaml.safe_dump(raw))
    config = load_tenant(tenant_yaml)
    future = {"id": "future", "kind": "photos", "channels": ["fb"], "at": "2026-12-15T11:00",
              "files": ["media/carousel.jpg"]}
    plan = write_json(tmp_path / "slots.json", [
        future, future | {"id": "mixed", "channels": ["fb", "ig"]},
        future | {"id": "factory-only", "channels": ["ig"]},
    ])
    write_journal(tmp_path / "posted.jsonl", [
        {"id": "past", "ts": "2026-12-10T11:06-06:00", "kind": "photos", "result": {"ig": {"media_id": "123"}}},
    ])
    preview = invoke(tmp_path, "autopost", plan, "wwg")
    assert "total=4 published=1 planned=1 skipped=2" in preview
    assert "skipped 2: planned import requires legacy-owned channels" in preview
    assert "channel owners from YAML" in preview
    assert not (tmp_path / "db").exists()
    # The DB owner wins after cutover, even though the YAML still lists legacy_autopost for Facebook.
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        store.migrate()
        store.register(config)
        store.set_active_publisher("wwg", "wwg-fb", ActivePublisher.FACTORY,
                                   expected=ActivePublisher.LEGACY_AUTOPOST)
    db_dir = tmp_path / "db"
    before = {path.name: path.read_bytes() for path in db_dir.iterdir()}
    preview = invoke(tmp_path, "autopost", plan, "wwg")
    assert "total=4 published=1 planned=0 skipped=3" in preview
    assert "skipped 3: planned import requires legacy-owned channels" in preview
    assert "channel owners from database" in preview
    assert {path.name: path.read_bytes() for path in db_dir.iterdir()} == before
    applied = invoke(tmp_path, "autopost", plan, "wwg", "--apply")
    assert "total=4 published=1 planned=0 skipped=3 added=1" in applied
    assert "skipped 3: planned import requires legacy-owned channels" in applied
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        historical, = store.slots("wwg")
        delivery, = store.deliveries("wwg", historical.id)
        assert (delivery.channel_id, delivery.state) == ("wwg-ig", State.PUBLISHED)
        assert not store.approvals("wwg", historical.id)


@pytest.mark.parametrize("published", [0, 1])
def test_missing_tenant_warns_even_without_planned_slots(tmp_path, published):
    rows = [{"id": "past", "ts": "2026-12-10T11:06-06:00", "kind": "photos",
             "result": {"ig": {"media_id": "123"}}}] if published else []
    journal = write_journal(tmp_path / "posted.jsonl", rows)
    preview = invoke(tmp_path, "autopost", journal, "wwg")
    assert f"total={published} published={published} planned=0 skipped=0" in preview
    assert "warning: tenant.yaml unavailable; --apply will refuse" in preview
    result = RUNNER.invoke(app, ["--tenants-root", str(tmp_path / "tenants"), "import", "autopost",
                                 "--tenant", "wwg", "--source", str(journal), "--apply", "--db",
                                 str(tmp_path / "db" / "factory.sqlite3")])
    assert result.exit_code == 1
    assert "Error:" in result.output and "tenant.yaml" in result.output
    assert not (tmp_path / "db").exists()


@pytest.mark.parametrize(("importer", "other"), [("yourhelp", "autopost"), ("autopost", "yourhelp")])
def test_planned_import_requires_its_own_legacy_owner(tmp_path, monkeypatch, importer, other):
    reader = read_yourhelp if importer == "yourhelp" else read_autopost
    monkeypatch.setattr(f"content_factory.cli.read_{importer}", partial(reader, now=NOW))
    make_tenant(tmp_path / "tenants", "fixture", other)
    future = {"id": "future", "kind": "photos", "channels": ["fb"], "at": "2026-12-15T11:00",
              "files": ["media/carousel.jpg"], "urls": ["https://example.test/photo.jpg"]}
    plan = write_json(tmp_path / "slots.json", [future])
    for args in ((), ("--apply",)):
        output = invoke(tmp_path, importer, plan, "fixture", *args)
        assert "total=1 published=0 planned=0 skipped=1" in output
        assert f"skipped 1: planned import requires legacy-owned channels for {importer}" in output
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        assert not store.slots("fixture")


@pytest.mark.parametrize("legacy_id", ["WWG-1113-livingroom", "WWG-1118-playroom", "WWG-1117-stovetop"])
def test_autopost_history_keeps_only_receipted_channel_files(tmp_path, legacy_id):
    channel_files = {channel: [f"{channel}.jpg"] for channel in ("fb", "ig", "gbp")}
    plan = write_json(tmp_path / "slots.json", [
        {"id": legacy_id, "kind": "photos", "channels": list(channel_files),
         "at": "2026-12-10T11:00", "files": ["original.jpg"], "channel_files": channel_files},
    ])
    write_journal(tmp_path / "posted.jsonl", [
        {"id": legacy_id, "ts": "2026-12-10T11:06-06:00", "kind": "photos",
         "result": {"fb": {"post_id": "123"}, "gbp": {"name": "locations/123/posts/456", "state": "PROCESSING"}}},
    ])
    entry, = read_autopost(plan, now=NOW).entries
    assert entry.channels == ["fb", "gbp"]
    assert entry.media == [str(tmp_path / path) for path in ("fb.jpg", "gbp.jpg")]
    assert entry.variants["channel_files"] == {channel: channel_files[channel] for channel in ("fb", "gbp")}


@pytest.mark.parametrize(("results", "urls"), [
    ({"fb": {"post_id": "123"}}, ["https://example.test/social.jpg"]),
    ({"tgcamp": {"message_ids": [123]}}, ["https://example.test/telegram.jpg"]),
])
def test_yourhelp_history_keeps_only_receipted_channel_urls(tmp_path, results, urls):
    plan = write_json(tmp_path / "slots.json", [
        {"id": "partial", "kind": "photos", "channels": ["fb", "tgcamp"], "at": "2026-12-10T12:00",
         "urls": ["https://example.test/social.jpg"], "tg_urls": ["https://example.test/telegram.jpg"]},
    ])
    write_journal(tmp_path / "posted.jsonl", [
        {"id": "partial", "ts": "2026-12-10T12:01+02:00", "result": results},
    ])
    entry, = read_yourhelp(plan, now=NOW).entries
    assert entry.channels == list(results)
    assert entry.media == urls
    assert ("tg_urls" in entry.variants) == ("tgcamp" in results)


def test_container_only_receipt_is_archived_as_unknown(tmp_path):
    make_tenant(tmp_path / "tenants", "yourhelp", "yourhelp")
    plan = write_json(tmp_path / "slots.json", [
        {"id": "container", "kind": "photos", "channels": ["ig"], "at": "2026-12-10T12:00",
         "urls": ["https://example.test/photo.jpg"]},
    ])
    write_json(tmp_path / "slots-state.json", {
        "container": {"status": "posted", "result": {"ig": {"container": "123"}}},
    })
    assert "total=1 published=1 planned=0 skipped=0 added=1" in invoke(
        tmp_path, "yourhelp", plan, "yourhelp", "--apply")
    with Store(tmp_path / "db" / "factory.sqlite3") as store:
        receipt, = store.deliveries("yourhelp")
        assert receipt.state == State.UNKNOWN
        assert receipt.external_ids == {"container": "123"}
        assert not store.parts("yourhelp", receipt.id)


def run_refresh(tmp_path, snapshot, out_db):
    """scripts/shadow_yh_refresh.sh in a throwaway repo root: the real script, sources and tenants, the test's
    Python behind .venv/bin/python, and a Shabbat guard that answers "not in the window" (exit 1, no stderr)."""
    repo = tmp_path / "repo"
    if not repo.exists():
        (repo / "scripts").mkdir(parents=True)
        for script in ("shadow_yh_refresh.sh", "shadow_yh_verify.py"):
            shutil.copy2(ROOT / "scripts" / script, repo / "scripts")
        (repo / "src").symlink_to(ROOT / "src")
        (repo / "tenants").symlink_to(ROOT / "tenants")
        python = repo / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
        guard = tmp_path / "home/www/server-root/scripts/lib/shabbat.py"
        guard.parent.mkdir(parents=True)
        guard.write_text("raise SystemExit(1)\n")
    return subprocess.run(["bash", str(repo / "scripts/shadow_yh_refresh.sh"), str(snapshot), str(out_db)],
                          env={**os.environ, "HOME": str(tmp_path / "home")}, capture_output=True, text=True,
                          timeout=120)


def write_snapshot(directory, published):
    directory.mkdir(parents=True, exist_ok=True)
    ids = ["p1", "p2", "p3"]
    write_json(directory / "slots.json", [
        {"id": legacy_id, "kind": "photos", "channels": ["fb"], "at": "2026-12-10T12:00",
         "urls": [f"https://example.test/{legacy_id}.jpg"], "caption": legacy_id} for legacy_id in ids])
    receipts = {legacy_id: {"fb": {"post_id": f"post-{legacy_id}", "url": f"https://example.test/{legacy_id}"}}
                for legacy_id in ids[:published]}
    write_json(directory / "slots-state.json", {
        legacy_id: {"status": "posted", "ts": "2026-12-10T12:03:00+02:00", "result": result}
        for legacy_id, result in receipts.items()})
    write_journal(directory / "posted.jsonl", [
        {"id": legacy_id, "ts": "2026-12-10T12:03+02:00", "result": result} for legacy_id, result in receipts.items()])
    return directory


def published_slots(db):
    with Store(db) as store:
        return len({delivery.slot_id for delivery in store.deliveries("yourhelp") if delivery.state == State.PUBLISHED})


def test_shadow_refresh_never_replaces_a_working_db_with_an_empty_or_shorter_snapshot(tmp_path):
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    first = run_refresh(tmp_path, write_snapshot(tmp_path / "full", 3), out_db)
    assert first.returncode == 0, first.stderr
    assert published_slots(out_db) == 3
    working = out_db.read_bytes()

    for name in ("posted.jsonl", "slots-state.json"):
        empty = write_snapshot(tmp_path / f"empty-{name}", 3)
        (empty / name).write_bytes(b"")
        refused = run_refresh(tmp_path, empty, out_db)
        assert refused.returncode == 1 and refused.stderr == "empty snapshot\n", refused.stderr
        assert out_db.read_bytes() == working

    truncated = run_refresh(tmp_path, write_snapshot(tmp_path / "truncated", 2), out_db)
    assert truncated.returncode == 1, truncated.stderr
    assert truncated.stderr == "fewer published posts\n"
    assert out_db.read_bytes() == working

    same = run_refresh(tmp_path, write_snapshot(tmp_path / "same", 3), out_db)
    assert same.returncode == 0, same.stderr
    assert published_slots(out_db) == 3
    # no scratch or sidecars left; the lock file stays so that parallel refreshes serialize on one inode
    assert sorted(path.name for path in out_db.parent.iterdir()) == ["shadow.sqlite3", "shadow.sqlite3.refresh.lock"]


def test_shadow_refresh_refuses_while_another_refresh_holds_the_lock(tmp_path):
    import fcntl
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    first = run_refresh(tmp_path, write_snapshot(tmp_path / "full", 3), out_db)
    assert first.returncode == 0, first.stderr
    working = out_db.read_bytes()
    with open(f"{out_db}.refresh.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = run_refresh(tmp_path, write_snapshot(tmp_path / "newer", 3), out_db)
        assert busy.returncode == 1 and busy.stderr == "another refresh holds the lock\n", busy.stderr
    assert out_db.read_bytes() == working


def test_import_run_is_recorded_after_an_earlier_run_saved_slots_but_not_its_record(tmp_path):
    # Review B3 (Sol P2): a run that saved its slots and failed before the run record must not leave the plan without a
    # snapshot time; re-applying after that stays a no-op.
    out_db = tmp_path / "shadow/shadow.sqlite3"
    out_db.parent.mkdir()
    snap = write_snapshot(tmp_path / "snap", 3)
    first = run_refresh(tmp_path, snap, out_db)
    assert first.returncode == 0, first.stderr
    with Store(out_db) as store, store.db:
        store.db.execute("DELETE FROM event_log WHERE event='legacy_import_run'")
    def runs():
        with Store(out_db) as store:
            return store.db.execute("SELECT count(*) FROM event_log WHERE event='legacy_import_run'").fetchone()[0]
    def apply():
        result = subprocess.run([sys.executable, "-m", "content_factory.cli", "--tenants-root", str(ROOT / "tenants"),
                                 "import", "yourhelp", "--tenant", "yourhelp", "--source", str(snap / "slots.json"),
                                 "--state", str(snap / "slots-state.json"), "--journal", str(snap / "posted.jsonl"),
                                 "--db", str(out_db), "--apply"], capture_output=True, text=True,
                                env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
        assert result.returncode == 0, result.stderr
        return result.stdout
    assert "added=0" in apply() and runs() == 1
    assert "added=0" in apply() and runs() == 1
