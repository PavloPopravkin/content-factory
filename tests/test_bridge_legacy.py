"""Offline contract tests for the factory-to-autopost bridge."""
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
from zoneinfo import ZoneInfo

import pytest
import yaml

from content_factory.config import Channel, ShabbatLocation, load_tenant
from content_factory.models import ActivePublisher, Asset, Kind, Slot
from content_factory.publishers import bridge_legacy as bridge
from content_factory.storage import Via


@pytest.fixture
def tenant():
    config = load_tenant(Path(__file__).parents[1] / "examples/tenants/demo/tenant.yaml")
    config.slug = "wwg"
    config.timezone = "America/Chicago"
    config.shabbat_locations = [ShabbatLocation(name="Chicago", lat=41.8781, lon=-87.6298, tz=config.timezone)]
    config.schedule.hours = ("09:00", "19:00")
    config.schedule.blackout = []
    config.schedule.min_gap_minutes = 0
    config.schedule.daily_caps = {kind: 100 for kind in Kind}
    config.approval.mode = "manual"
    config.approval.require_for_kinds = []
    # Config has no gbp channel type yet; the bridge receives its explicit map.
    config.channels = [Channel(id=f"wwg-{name}", type=kind, publisher="dry", external_id=name,
                               secret_ref="TEST_SECRET", capabilities=["post", "carousel", "reel", "story"],
                               active_publisher=owner)
                       for name, kind, owner in [("fb", "fb_page", "legacy_autopost"),
                                                  ("ig", "ig", "legacy_autopost"),
                                                  ("gbp", "tg_channel", "legacy_autopost"),
                                                  ("tg", "tg_channel", "factory")]]
    return config


@pytest.fixture
def now():
    return datetime(2026, 11, 9, 9, tzinfo=timezone.utc)


@pytest.fixture
def target(tmp_path):
    directory = tmp_path / "runtime"
    directory.mkdir()
    return directory


@pytest.fixture
def make(store, tenant, tmp_path, approver):
    def create(sid="one", *, kinds=("photo",), channels=("wwg-fb", "wwg-ig"),
               caption="Hello, світ!", at=None, approve=True, kind="post", remote=False):
        assets = []
        for i, media_kind in enumerate(kinds):
            source = tmp_path / f"{sid}-{i}.{'MP4' if media_kind == 'video' else 'JPG'}"
            source.write_bytes(f"{sid} bytes {i}".encode())
            asset = Asset(tenant_slug=tenant.slug, source=f"https://media.test/{sid}.jpg" if remote else str(source),
                          kind=media_kind)
            store.add_asset(asset)
            assets.append(asset)
        slot = Slot(id=sid, tenant_slug=tenant.slug, at=at or datetime(2026, 11, 9, 16, tzinfo=timezone.utc),
                    kind=kind, channel_ids=list(channels), caption=caption, media_ids=[a.id for a in assets])
        store.add_slot(slot)
        if approve:
            store.approve(tenant.slug, sid, actor=approver, via=Via.CLI)
        return store.get_slot(tenant.slug, sid), store.media(slot)
    return create


def run(store, tenant, target, now, *, apply=False, **kwargs):
    return bridge.export(store, tenant, target, now=now, apply=apply,
                         channel_map={"wwg-gbp": "gbp"}, **kwargs)


def read(target, name="slots.json", default=None):
    path = target / name
    return json.loads(path.read_text()) if path.exists() else default


def write(target, name, value):
    (target / name).write_text(json.dumps(value, ensure_ascii=False, indent=4))


def snapshot(target):
    return {str(p.relative_to(target)): (p.read_bytes() if p.is_file() else None)
            for p in target.rglob("*")}


def events(store):
    return [dict(r) for r in store.db.execute("SELECT * FROM event_log ORDER BY rowid")]


def assert_skip(plan, sid, text):
    assert sid not in [s.get("id") for s in plan.slots if isinstance(s, dict)]
    assert any(d.slot_id == sid and d.action in {"skip", "withdraw"} and text.lower() in d.reason.lower()
               for d in plan.decisions), plan.decisions


def test_real_engine_contract(store, tenant, target, make, now, monkeypatch):
    path = Path("/Users/pavlopopravkin/www/server-root/scripts/autopost/engine.py")
    if not path.is_file() or os.environ.get("CF_NO_ENGINE"):
        pytest.skip("legacy engine unavailable or explicitly disabled")
    spec = importlib.util.spec_from_file_location("cf_test_legacy_engine", path)
    engine = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(path.parent))
    spec.loader.exec_module(engine)
    monkeypatch.setattr(engine, "in_shabbat", lambda moment: False)
    make("photos", channels=("wwg-fb", "wwg-ig", "wwg-gbp"), kinds=("photo", "photo"))
    make("reel", kind="reel", kinds=("video",))
    make("story", kind="story")
    result = run(store, tenant, target, now, apply=True)
    t = object.__new__(engine.Tenant)
    t.name, t.tz, t.run = "wwg", ZoneInfo(tenant.timezone), target
    t.conf = {"require_approval": True, "channels": ["fb", "ig", "gbp"],
              "hours": [9, 19], "timezone": tenant.timezone}
    for attr, filename in [("plan_path", "slots.json"), ("state_path", "state.json"),
                           ("approvals_path", "approvals.json"), ("previews_path", "previews.json"),
                           ("posted", "posted.jsonl")]:
        setattr(t, attr, target / filename)
    assert t.plan() == result.slots
    assert len(t.plan()) == 3
    assert engine.problems(t, t.plan(), t.state()) == []
    for slot in t.plan():
        assert t.approved(slot)
        assert bridge.legacy_fingerprint(slot) == t.fingerprint(slot)
        for relative in slot["files"]:
            assert engine.media_path(t, relative).is_file()


def test_handwritten_legacy_json_has_no_semantic_diff(store, tenant, target, make, now):
    slot, assets = make("literal")
    asset = assets[0]
    relative = f"media/cf/{asset.sha256}.jpg"
    dest = target / relative
    dest.parent.mkdir(parents=True)
    dest.write_bytes(Path(asset.source).read_bytes())
    # Literal legacy format, deliberately not produced by the bridge.
    literal = {"caption": "Hello, світ!", "files": [relative], "channels": ["fb", "ig"],
               "kind": "photos", "at": "2026-11-09T10:00", "id": "literal",
               "cf": {"hash": slot.approved_hash, "version": 1, "slot": "literal", "tenant": "wwg"}}
    fingerprint = hashlib.sha256(json.dumps({"at": "2026-11-09T10:00", "kind": "photos",
        "channels": ["fb", "ig"], "files": [relative], "caption": "Hello, світ!",
        "ig_caption": None, "gbp_summary": None}, sort_keys=True).encode()).hexdigest()
    write(target, "slots.json", [literal])
    write(target, "approvals.json", {"literal": fingerprint})
    before = snapshot(target)
    assert run(store, tenant, target, now).diff() == ""
    assert snapshot(target) == before


def test_dry_run_has_no_effects(store, tenant, target, make, now):
    make()
    before, logged = snapshot(target), events(store)
    plan = run(store, tenant, target, now)
    assert "slots.json (current)" in plan.diff()
    assert "slots.json (after export)" in plan.diff()
    assert "approvals.json (after export)" in plan.diff()
    assert "+ copy media/cf/" in plan.diff()
    assert snapshot(target) == before
    assert events(store) == logged


def test_cli_dry_run_and_apply(store, tenant, target, make, now, tmp_path, capsys, monkeypatch):
    make()
    config = tmp_path / "tenant.yaml"
    config.write_text(yaml.safe_dump(tenant.model_dump(mode="json", by_alias=True)))
    (tmp_path / tenant.policy_file).write_text("Only supplied facts.")
    legacy = tmp_path / "legacy.json"
    write(tmp_path, "legacy.json", {"timezone": tenant.timezone, "channels": ["fb", "ig", "gbp"], "hours": [9, 19]})
    real_export = bridge.export
    monkeypatch.setattr(bridge, "export", lambda *a, **kw: real_export(*a, **kw, now=now))
    args = ["--db", str(store.path), "--tenant", str(tmp_path), "--target", str(target),
            "--legacy-config", str(legacy), "--map", "wwg-gbp=gbp"]
    before = snapshot(target)
    assert bridge.main(args) == 0
    captured = capsys.readouterr()
    assert "slots.json (after export)" in captured.out
    assert "one: export" in captured.err
    assert snapshot(target) == before
    assert bridge.main(args + ["--apply"]) == 0
    assert len(read(target)) == 1
    capsys.readouterr()
    assert bridge.main(args) == 0
    assert "no changes" in capsys.readouterr().err
    assert bridge.main(args + ["--map", "broken"]) == 1
    assert "invalid channel map" in capsys.readouterr().err


def test_channel_ownership_and_mapping(store, tenant, target, make, now):
    make("mixed", channels=("wwg-fb", "wwg-tg", "wwg-ig"))
    make("factory", channels=("wwg-tg",))
    store.set_active_publisher(tenant.slug, "wwg-gbp", ActivePublisher.LEGACY_YOURHELP,
                               expected=ActivePublisher.LEGACY_AUTOPOST)
    make("yourhelp", channels=("wwg-gbp",))
    plan = run(store, tenant, target, now)
    assert [s["id"] for s in plan.slots] == ["mixed"]
    assert plan.slots[0]["channels"] == ["fb", "ig"]
    store.set_active_publisher(tenant.slug, "wwg-gbp", ActivePublisher.LEGACY_AUTOPOST,
                               expected=ActivePublisher.LEGACY_YOURHELP)
    plan = bridge.plan_export(store, tenant, target, now=now)
    assert_skip(plan, "yourhelp", "no legacy token")
    assert_skip(bridge.plan_export(store, tenant, target, now=now, channel_map={"wwg-gbp": "bad"}),
                "yourhelp", "allowed set")


@pytest.mark.parametrize("change", ["unapproved", "revise", "bytes", "cancel", "miss", "journal"])
def test_withdraw_invalid_approval_and_cancel(store, tenant, target, make, now, change):
    slot, assets = make(approve=change != "unapproved")
    if change == "unapproved":
        assert_skip(run(store, tenant, target, now), "one", "approval")
        return
    run(store, tenant, target, now, apply=True)
    if change == "revise":
        store.revise(tenant.slug, slot.id, caption="Edited", at=slot.at)
    elif change == "bytes":
        Path(assets[0].source).write_bytes(b"new bytes")
    elif change == "cancel":
        store.cancel(tenant.slug, slot.id)
    elif change == "miss":
        store.miss(slot)
    else:
        with store.db:
            store.db.execute("DELETE FROM approval WHERE tenant_slug=? AND slot_id=?", (tenant.slug, slot.id))
    cached = store.get_slot(tenant.slug, slot.id)
    plan = run(store, tenant, target, now, apply=True)
    assert read(target) == []
    assert "one" not in read(target, "approvals.json")
    assert any(d.action == "withdraw" and d.slot_id == "one" for d in plan.decisions)
    assert store.get_slot(tenant.slug, slot.id) == cached
    assert store.deliveries(tenant.slug) == []
    assert any(e["event"] == "bridge_withdraw" for e in events(store))


def test_auto_approval_exemption_and_required_kind(store, tenant, target, make, now):
    tenant.approval.mode = "auto"
    tenant.approval.require_for_kinds = [Kind.REEL]
    store.register(tenant)
    make("auto", approve=False)
    make("requires", kind="reel", kinds=("video",), approve=False)
    plan = run(store, tenant, target, now, apply=True)
    assert [s["id"] for s in plan.slots] == ["auto"]
    assert plan.approvals["auto"] == bridge.legacy_fingerprint(plan.slots[0])
    assert_skip(plan, "requires", "approval")


def test_foreign_frozen_and_collision_preserved(store, tenant, target, make, now):
    make("foreign")
    make("frozen")
    make("other-tenant")
    make("fresh")
    owned = {"id": "frozen", "at": "2020-01-01T10:00", "kind": "photos", "channels": ["fb"],
             "files": ["media/old.jpg"], "caption": "frozen content", "cf": {"tenant": "wwg"}}
    foreign = {"id": "foreign", "caption": "leave verbatim"}
    other = {"id": "other-tenant", "cf": {"tenant": "another"}, "extra": [1, 2]}
    malformed = {"id": "opaque", "cf": {"tenant": "wwg"}}
    before = [foreign, 42, owned, other, malformed]
    approvals = {"foreign": "foreign-fp", "frozen": "old-fp", "other-tenant": "other-fp", "unused": "keep"}
    write(target, "slots.json", before)
    write(target, "approvals.json", approvals)
    write(target, "state.json", {"frozen": {"status": "publishing"}})
    state_bytes = (target / "state.json").read_bytes()
    plan = run(store, tenant, target, now, apply=True)
    assert plan.slots[:5] == before
    assert plan.slots[5]["id"] == "fresh"
    assert {k: plan.approvals[k] for k in approvals} == approvals
    assert (target / "state.json").read_bytes() == state_bytes
    assert any(d.slot_id == "foreign" and d.reason == "id used by a foreign slot" for d in plan.decisions)
    assert any(d.slot_id == "frozen" and d.action == "frozen" for d in plan.decisions)
    assert len(list((target / "media/cf").iterdir())) == 1


def test_frozen_id_without_plan_entry_and_unapproved_collision(store, tenant, target, make, now):
    make("frozen")
    make("collision", approve=False)
    foreign = {"id": "collision", "caption": "opaque foreign entry"}
    write(target, "slots.json", [foreign])
    write(target, "state.json", {"frozen": {"status": "posted"}})
    write(target, "approvals.json", {"frozen": "frozen approval", "collision": "foreign approval"})
    before = snapshot(target)
    for apply in (False, True):
        plan = run(store, tenant, target, now, apply=apply)
        assert any(d.slot_id == "frozen" and d.action == "frozen" for d in plan.decisions)
        assert any(d.slot_id == "collision" and d.action == "skip"
                   and d.reason == "id used by a foreign slot" for d in plan.decisions)
        assert plan.diff() == ""
    assert {k: v for k, v in snapshot(target).items() if k != ".plan.lock"} == before


def test_immutable_media_copy_and_idempotency(store, tenant, target, make, now):
    _, assets = make()
    first = run(store, tenant, target, now, apply=True)
    path = target / f"media/cf/{assets[0].sha256}.jpg"
    assert path.read_bytes() == Path(assets[0].source).read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert first.slots[0]["files"] == [str(path.relative_to(target))]
    before = {p: p.stat().st_mtime_ns for p in target.rglob("*") if p.is_file()}
    count = len(events(store))
    assert run(store, tenant, target, now).diff() == ""
    assert run(store, tenant, target, now, apply=True).diff() == ""
    assert {p: p.stat().st_mtime_ns for p in before} == before
    assert len(events(store)) == count


def test_immutable_path_conflict(store, tenant, target, make, now):
    _, assets = make()
    path = target / f"media/cf/{assets[0].sha256}.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"other bytes")
    plan = run(store, tenant, target, now, apply=True)
    assert_skip(plan, "one", "immutable media path holds other bytes")
    assert path.read_bytes() == b"other bytes"


def test_remote_media_is_skipped(store, tenant, target, make, now):
    make(remote=True)
    assert_skip(run(store, tenant, target, now, apply=True), "one", "http(s)")
    assert not (target / "media").exists()


@pytest.mark.parametrize("failure", ["changed", "unpinned", "missing"])
def test_source_verification_without_required_approval(store, tenant, target, make, now, failure):
    tenant.approval.mode = "auto"
    store.register(tenant)
    _, assets = make(approve=False)
    asset = assets[0]
    if failure == "changed":
        Path(asset.source).write_bytes(b"changed")
    elif failure == "missing":
        Path(asset.source).unlink()
    else:
        asset.sha256 = None
        with store.db:
            store.db.execute("UPDATE asset SET data=? WHERE id=?", (asset.model_dump_json(), asset.id))
    plan = run(store, tenant, target, now, apply=True)
    assert not plan.slots
    assert not (target / "media").exists()


@pytest.mark.parametrize("offset, code", [(10, "in_window"), (-30, "send_deadline")])
def test_slot_shabbat_and_video_deadline(store, tenant, target, make, now, offset, code):
    tenant.schedule.hours = ("00:00", "24:00")
    store.register(tenant)
    window = bridge.shabbat.check(now, tenant.shabbat_locations).window
    make(kind="reel", kinds=("video",), at=window.start + timedelta(minutes=offset))
    assert_skip(run(store, tenant, target, now), "one", code)


@pytest.mark.parametrize("gate", ["window", "bad_tz", "raise"])
def test_gate_allows_withdrawals_only(store, tenant, target, make, now, approver, monkeypatch, gate):
    make("keep")
    changed, _ = make("changed")
    run(store, tenant, target, now, apply=True)
    before = snapshot(target)
    store.revise(tenant.slug, changed.id, caption="new approved content", at=changed.at)
    store.approve(tenant.slug, changed.id, actor=approver, via=Via.CLI)
    make("new")
    if gate == "window":
        gate_now = datetime(2026, 11, 6, 18, tzinfo=timezone.utc)
        assert not bridge.shabbat.check(gate_now, tenant.shabbat_locations).allowed
    elif gate == "bad_tz":
        gate_now = now
        tenant.shabbat_locations[0].tz = "Nope/Zone"
    else:
        gate_now = now
        real_check = bridge.shabbat.check
        def fail_gate(at, locations, media=None):
            if media is None:
                raise RuntimeError("gate broken")
            return real_check(at, locations, media=media)
        monkeypatch.setattr(bridge.shabbat, "check", fail_gate)
    dry = run(store, tenant, target, gate_now)
    assert not dry.additions_allowed
    assert dry.restriction
    assert dry.media_copies == []
    assert snapshot(target) == before
    plan = run(store, tenant, target, gate_now, apply=True)
    # A bad location denies slot checks too, so even an identical entry is withdrawn.
    assert [s["id"] for s in plan.slots] == ([] if gate == "bad_tz" else ["keep"])
    assert set(snapshot(target)) <= set(before)
    assert {k: v for k, v in snapshot(target).items() if k.startswith("media/")} == {
        k: v for k, v in before.items() if k.startswith("media/")}


def test_shabbat_exception_denies_slot_and_gate(store, tenant, target, make, now, monkeypatch):
    make()
    def broken(*args, **kwargs):
        raise RuntimeError("calculation failed")
    monkeypatch.setattr(bridge.shabbat, "check", broken)
    plan = run(store, tenant, target, now, apply=True)
    assert not plan.additions_allowed
    assert_skip(plan, "one", "RuntimeError")
    assert not (target / "media").exists()


@pytest.mark.parametrize("at, local", [("2026-10-26T15:12:59+00:00", "2026-10-26T10:12"),
                                      ("2026-11-09T16:12:59+00:00", "2026-11-09T10:12")])
def test_timezone_conversion(store, tenant, target, make, now, at, local):
    make(at=datetime.fromisoformat(at))
    plan = run(store, tenant, target, now)
    assert plan.slots[0]["at"] == local


def test_dst_fold_and_naive_now(store, tenant, target, make, now):
    tenant.schedule.hours = ("00:00", "24:00")
    store.register(tenant)
    make(at=datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc))
    assert_skip(run(store, tenant, target, now), "one", "DST fold")
    with pytest.raises(ValueError, match="timezone-aware"):
        run(store, tenant, target, datetime(2026, 11, 9))


@pytest.mark.parametrize("kwargs, reason", [
    ({"kind": "reel", "kinds": ("video", "video")}, "exactly one video"),
    ({"kinds": ("video",)}, "photo assets"),
    ({"kind": "reel", "kinds": ("video",), "channels": ("wwg-gbp",)}, "gbp"),
    ({"caption": " \n "}, "blank"),
    ({"kinds": ("photo",) * 11}, "1-10 files"),
    ({"kind": "story", "kinds": ("photo", "photo")}, "exactly one asset"),
    ({"kinds": ()}, "1-10 files"),
    ({"channels": ("wwg-gbp",), "caption": "x" * 1501}, "gbp"),
    ({"channels": ("wwg-gbp",), "caption": "{link}"}, "gbp"),
    ({"sid": "bad.id"}, "invalid legacy slot id"),
])
def test_engine_checks_mirrored(store, tenant, target, make, now, kwargs, reason):
    slot, _ = make(**kwargs)
    assert_skip(run(store, tenant, target, now, apply=True), slot.id, reason)
    assert not (target / "media").exists()


def test_legacy_config_checks(store, tenant, target, make, now, tmp_path):
    make()
    path = tmp_path / "config.json"
    write(tmp_path, "config.json", {"timezone": tenant.timezone, "channels": ["fb", "ig"], "hours": [11, 19]})
    conf = bridge.LegacyConfig.load(path)
    assert_skip(run(store, tenant, target, now, legacy=conf), "one", "legacy hours")
    assert_skip(run(store, tenant, target, now,
                    legacy=bridge.LegacyConfig(tenant.timezone, ["fb"], (9, 19))), "one", "allowed set")
    with pytest.raises(ValueError, match="timezone"):
        run(store, tenant, target, now, legacy=bridge.LegacyConfig("UTC", ["fb", "ig"], (9, 19)))
    path.write_text("{}")
    with pytest.raises(ValueError, match="invalid legacy config"):
        bridge.LegacyConfig.load(path)


def test_journal_precedes_write_failure(store, tenant, target, make, now, monkeypatch):
    make()
    replace = bridge.os.replace
    def fail_approval(src, dest):
        if Path(dest).name == "approvals.json":
            logged = [e for e in events(store) if e["event"] == "bridge_export"]
            assert len(logged) == 1
            details = json.loads(logged[0]["details"])
            assert details["target"] == str(target)
            assert details["legacy_fingerprint"]
            assert details["files"][0].startswith("media/cf/")
            raise OSError("simulated disk failure")
        return replace(src, dest)
    monkeypatch.setattr(bridge.os, "replace", fail_approval)
    with pytest.raises(OSError, match="simulated disk failure"):
        run(store, tenant, target, now, apply=True)
    assert not (target / "slots.json").exists()


def test_lock_reread_and_write_order(store, tenant, target, make, now, monkeypatch):
    make()
    flock, replace = bridge.fcntl.flock, bridge.os.replace
    calls, locked = [], False
    def tracked_lock(fd, operation):
        nonlocal locked
        assert Path(fd.name) == target / ".plan.lock"
        if operation == fcntl.LOCK_EX:
            assert any(e["event"] == "bridge_export" for e in events(store))
            # Model an engine publishing the slot between planning and lock acquisition.
            write(target, "state.json", {"one": {"status": "publishing"}})
            locked = True
        else:
            assert operation == fcntl.LOCK_UN
            locked = False
        return flock(fd, operation)
    def tracked_replace(src, dest):
        if Path(dest).name in {"slots.json", "approvals.json"}:
            assert locked
            calls.append(Path(dest).name)
        return replace(src, dest)
    monkeypatch.setattr(bridge.fcntl, "flock", tracked_lock)
    monkeypatch.setattr(bridge.os, "replace", tracked_replace)
    plan = run(store, tenant, target, now, apply=True)
    assert not plan.slots
    assert any(d.action == "frozen" for d in plan.decisions)
    assert calls == []
    (target / "state.json").unlink()
    # This second run verifies the write order with real lock ownership asserted.
    def plain_lock(fd, operation):
        nonlocal locked
        flock(fd, operation)
        locked = operation == fcntl.LOCK_EX
    monkeypatch.setattr(bridge.fcntl, "flock", plain_lock)
    run(store, tenant, target, now, apply=True)
    assert calls == ["approvals.json", "slots.json"]


def test_copy_race_drops_slot_and_withdraws(store, tenant, target, make, now, monkeypatch):
    slot, assets = make()
    run(store, tenant, target, now, apply=True)
    original = bridge._copy
    def changed_source(target, media):
        # Force a fresh copy, then change bytes after the read-only plan was computed.
        destination = target / media.relative
        destination.unlink()
        Path(assets[0].source).write_bytes(b"changed during apply")
        return original(target, media)
    monkeypatch.setattr(bridge, "_copy", changed_source)
    plan = run(store, tenant, target, now, apply=True)
    assert_skip(plan, slot.id, "media changed since approval")
    assert read(target) == []
    assert read(target, "approvals.json") == {}
    assert list((target / "media/cf").iterdir()) == []
    assert any(e["event"] == "bridge_withdraw" for e in events(store))


@pytest.mark.parametrize("filename", ["slots.json", "approvals.json", "state.json"])
def test_invalid_json_never_overwritten(store, tenant, target, make, now, filename):
    make()
    (target / filename).write_text("{invalid")
    before, logged = snapshot(target), events(store)
    with pytest.raises(ValueError, match=filename):
        run(store, tenant, target, now, apply=True)
    assert snapshot(target) == before
    assert events(store) == logged


def test_target_must_exist(store, tenant, tmp_path, now):
    with pytest.raises(ValueError, match="existing directory"):
        run(store, tenant, tmp_path / "missing", now)


def test_policy_exception_fails_closed(store, tenant, target, make, now, monkeypatch):
    make()
    def broken(*args):
        raise RuntimeError("policy bug")
    monkeypatch.setattr(bridge.planner, "admit", broken)
    assert_skip(run(store, tenant, target, now), "one", "policy evaluation failed")


def test_pure_merge_is_idempotent_and_preserves_inputs():
    entry = {"id": "a", "at": "2026-11-09T10:00", "kind": "photos", "channels": ["fb"],
             "files": ["media/a.jpg"], "caption": "A", "cf": {"tenant": "wwg"}}
    foreign = {"id": "f", "caption": "foreign"}
    initial, approvals = [foreign, entry], {"a": "old", "unrelated": "keep"}
    desired = {"a": (entry, bridge.legacy_fingerprint(entry))}
    before = json.dumps([initial, approvals, desired])
    slots, after, decisions = bridge.merge(desired, initial, approvals, {}, "wwg", True)
    assert json.dumps([initial, approvals, desired]) == before
    assert slots == initial
    assert after["unrelated"] == "keep"
    assert any(d.action == "update" for d in decisions)
    assert bridge.merge(desired, slots, after, {}, "wwg", True)[:2] == (slots, after)
    removed, after, _ = bridge.merge(desired, initial, approvals, {}, "wwg", False)
    assert removed == [foreign]
    assert after == {"unrelated": "keep"}


def test_reordered_owned_entries_stay_in_place(store, tenant, target, make, now):
    make("early", at=datetime(2026, 11, 9, 15, tzinfo=timezone.utc))
    make("late", at=datetime(2026, 11, 10, 15, tzinfo=timezone.utc))
    run(store, tenant, target, now, apply=True)
    slots = read(target)
    assert [s["id"] for s in slots] == ["early", "late"]
    write(target, "slots.json", slots[::-1])
    before = snapshot(target)
    assert run(store, tenant, target, now).diff() == ""
    run(store, tenant, target, now, apply=True)
    assert snapshot(target) == before


def test_two_channels_with_one_token_are_skipped(store, tenant, target, make, now):
    make("double", channels=("wwg-fb", "wwg-ig", "wwg-gbp"))
    plan = bridge.plan_export(store, tenant, target, now=now, channel_map={"wwg-gbp": "fb"})
    assert_skip(plan, "double", "one legacy token")


def test_media_needs_a_plain_extension(store, tenant, target, make, now, tmp_path):
    slot, assets = make("odd")
    odd = tmp_path / "no-extension"
    odd.write_bytes(Path(assets[0].source).read_bytes())
    assets[0].source = str(odd)
    with store.db:
        store.db.execute("UPDATE asset SET data=? WHERE id=?", (assets[0].model_dump_json(), assets[0].id))
    assert_skip(run(store, tenant, target, now), "odd", "extension")


def test_unexpected_error_in_one_slot_does_not_stop_the_others(store, tenant, target, make, now, monkeypatch):
    make("good")
    make("bad")
    real = bridge.planner.admit
    def flaky(slot, *args, **kwargs):
        if slot.id == "bad":
            raise KeyError("boom")
        return real(slot, *args, **kwargs)
    monkeypatch.setattr(bridge.planner, "admit", flaky)
    plan = run(store, tenant, target, now)
    assert [s["id"] for s in plan.slots] == ["good"]
    assert_skip(plan, "bad", "boom")


def test_cli_reports_a_broken_database(tmp_path, tenant, target, capsys):
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"this is not a database" * 100)
    (tmp_path / tenant.policy_file).write_text("Only supplied facts.")
    (tmp_path / "tenant.yaml").write_text(yaml.safe_dump(tenant.model_dump(mode="json", by_alias=True)))
    assert bridge.main(["--db", str(broken), "--tenant", str(tmp_path), "--target", str(target)]) == 1
    assert capsys.readouterr().err.strip()


def test_window_opening_during_apply_turns_it_into_withdrawals_only(store, tenant, target, make, now, monkeypatch):
    make("old")
    run(store, tenant, target, now, apply=True)
    make("new")
    store.cancel(tenant.slug, "old")
    real, gate_calls = bridge._shabbat, []
    def gate(at, config, media):
        if media is None:
            gate_calls.append(at)
            if len(gate_calls) > 1:  # the evaluation under the lock sees the window
                return False, "in_window: simulated opening"
        return real(at, config, media)
    monkeypatch.setattr(bridge, "_shabbat", gate)
    plan = run(store, tenant, target, now, apply=True)
    assert len(gate_calls) == 2
    assert not plan.additions_allowed and "window changed during apply" in plan.restriction
    assert read(target) == []  # "old" withdrawn, "new" not added although its media was already copied
    assert (target / "media/cf").is_dir()
