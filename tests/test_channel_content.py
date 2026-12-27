"""A channel's own text and media inside one slot (migration 020): storage, approval, publishing, card, admin, bridge."""
from datetime import timedelta
import json
from pathlib import Path
import re
import shutil
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from adminkit import Clock, login, seed, settings
from postiz_fake import FakePostiz
from content_factory.admin.app import create_app
from content_factory.bot.cards import render
from content_factory.models import ActivePublisher, Asset, ChannelContent, Result, Slot
from content_factory.publishers import bridge_legacy
from content_factory.publishers.dry import DryPublisher
from content_factory.scheduler import tick
from content_factory.storage import ApprovalError, Store, payload_hash

TG, FB, IG = "demo-feed", "demo-fb", "demo-ig"


@pytest.fixture
def tenant(tenant):
    first = tenant.channels[0]
    tenant.channels += [first.model_copy(update={"id": FB, "type": "fb_page", "external_id": "page-1"}),
                        first.model_copy(update={"id": IG, "type": "ig", "external_id": "int-1"})]
    return tenant


@pytest.fixture
def files(store, tenant, tmp_path):
    assets = []
    for name in ("one", "two", "three"):
        path = tmp_path / f"{name}.jpg"
        path.write_bytes(name.encode())
        assets.append(Asset(id=name, tenant_slug=tenant.slug, source=str(path), kind="photo"))
        store.add_asset(assets[-1])
    return assets


@pytest.fixture
def own(store, tenant, now, files):
    """Facebook inherits everything, Telegram has its own words and one file, Instagram only its own order."""
    slot = Slot(id="own", tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[FB, IG, TG], caption="Shared words",
                media_ids=["one", "two"], channel_content={
                    TG: ChannelContent(caption="Telegram words", media_ids=["three"]),
                    IG: ChannelContent(media_ids=["two", "one"])})
    store.add_slot(slot)
    return store.get_slot(tenant.slug, slot.id)


def sent_by(store, slot):
    names = {a.sha256: a.id for a in store.media(slot)}
    return {c["config"]["id"]: (c["text"], [names[m["sha256"]] for m in c["media"]])
            for c in store.payload(slot)["channels"]}


def sql(store, statement, *values):
    with store.db:
        store.db.execute(statement, values)


def test_every_channel_gets_its_own_content_and_inherits_the_rest(store, own):
    assert sent_by(store, own) == {FB: ("Shared words", ["one", "two"]), IG: ("Shared words", ["two", "one"]),
                                   TG: ("Telegram words", ["three"])}
    assert [a.id for a in store.media(own)] == own.all_media_ids and set(own.all_media_ids) == {"one", "two", "three"}
    with pytest.raises(ValueError, match="no channel"):
        own.for_channel("stranger")


def test_empty_text_and_empty_media_are_explicit(store, tenant, now, files):
    slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[FB, TG], caption="Shared", media_ids=["one"],
                channel_content={TG: ChannelContent(caption="", media_ids=[])})
    store.add_slot(slot)
    stored = store.get_slot(tenant.slug, slot.id)
    assert stored.model_dump() == slot.model_dump() and sent_by(store, stored)[TG] == ("", [])
    store.checkpoint(store.begin_delivery(stored, TG, at=now), Result(state="published"))
    assert store.delivered_asset_ids(tenant.slug) == set()


def test_content_needs_a_value_unique_media_and_a_channel_of_the_slot(tenant, now):
    with pytest.raises(ValidationError, match="own caption or media"):
        ChannelContent()
    with pytest.raises(ValidationError, match="unique"):
        ChannelContent(media_ids=["one", "one"])
    with pytest.raises(ValidationError, match="outside channel_ids"):
        Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[FB], channel_content={TG: {"caption": "x"}})


def test_schema_refuses_an_empty_row_and_a_foreign_channel_or_asset(store, tenant, own):
    row = "INSERT INTO slot_channel_content VALUES(?,?,?,?,?)"
    for values in [(tenant.slug, "own", FB, None, 0), (tenant.slug, "own", "stranger", "x", 0)]:
        with pytest.raises(sqlite3.IntegrityError):
            sql(store, row, *values)
    for channel, asset in [(TG, "missing"), (FB, "one")]:  # Facebook has no content row to hang a list on
        with pytest.raises(sqlite3.IntegrityError):
            sql(store, "INSERT INTO slot_channel_asset VALUES(?,?,?,?,?)", tenant.slug, "own", channel, asset, 5)


def test_rows_and_approvals_from_before_the_migration_stay_valid(tmp_path, tenant, now, approver):
    """The approval was given on schema 019 by code that inserts slot_channel by position."""
    before = tmp_path / "migrations"
    before.mkdir()
    for path in (Path(__file__).parents[1] / "migrations").glob("0[01]?_*.sql"):
        shutil.copy2(path, before)
    with Store(tmp_path / "old.sqlite3") as store:
        store.migrate(before)
        store.register(tenant)
        store.add_approver(tenant.slug, approver)
        old = Slot(id="old", tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[FB, TG], caption="Approved")
        config = {c["config"]["id"]: c["config"] for c in store.payload(old)["channels"]}
        approved = payload_hash({"v": 2, "tenant": tenant.slug, "kind": "post", "when_utc": now.strftime("%Y-%m-%dT%H:%MZ"),
                                 "channels": [{"config": config[c], "text": "Approved", "media": []} for c in (FB, TG)]})

        def insert(slot_id):
            columns = [r[1] for r in store.db.execute("PRAGMA table_info(slot)")]
            values = {"id": slot_id, "tenant_slug": tenant.slug, "at": now.isoformat(), "kind": "post",
                      "caption": "Approved", "version": 1, "approved_version": 1, "cancelled": 0,
                      "approved_hash": approved, "missed": 0}
            assert set(columns) == set(values)
            sql(store, f"INSERT INTO slot({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                *(values[c] for c in columns))
            for channel in (FB, TG):
                sql(store, "INSERT INTO slot_channel VALUES(?,?,?)", tenant.slug, slot_id, channel)

        insert("old")
        rows = [tuple(r) for r in store.db.execute("SELECT * FROM slot_channel")]
        store.migrate()
        assert [tuple(r) for r in store.db.execute("SELECT * FROM slot_channel")] == rows
        insert("after")  # the previous release still writes to the new schema
        for slot_id in ("old", "after"):
            slot = store.get_slot(tenant.slug, slot_id)
            assert slot.channel_content == {} and store.content_hash(slot) == approved
        assert not store.db.execute("PRAGMA foreign_key_check").fetchall()


def test_editing_the_shared_text_keeps_the_channels_own_text(store, tenant, own, now, approver):
    store.approve(tenant.slug, "own", actor=approver, via="cli", at=now)
    store.revise(tenant.slug, "own", caption="Edited words", at=own.at)
    edited = store.get_slot(tenant.slug, "own")
    assert edited.approved_version is None and edited.channel_content == own.channel_content
    assert {c: text for c, (text, _) in sent_by(store, edited).items()} == {
        FB: "Edited words", IG: "Edited words", TG: "Telegram words"}
    card = render(tenant, edited, store.media(edited), "abc123", "en")
    assert "Edited words" in card and "Telegram words" in card and "Shared words" not in card


@pytest.mark.parametrize("content", [{TG: {"caption": "New", "media_ids": ["three"]}},
                                     {TG: {"caption": "Telegram words", "media_ids": ["one"]}}, {}],
                         ids=["text", "media", "back to shared"])
def test_changing_a_channels_content_resets_the_approval_and_the_card(store, tenant, own, now, approver, content):
    card = store.issue_approval_nonce(tenant.slug, "own", expires_at=now + timedelta(hours=1), at=now)
    store.approve(tenant.slug, "own", actor=approver, via="cli", at=now)
    revised = store.revise(tenant.slug, "own", caption=None, at=own.at, channel_content=content)
    stored = store.get_slot(tenant.slug, "own")
    assert stored == revised and stored.version == 2 and stored.approved_hash is None
    assert set(stored.channel_content) == set(content) and stored.caption == "Shared words"
    with pytest.raises(ApprovalError, match="changed since the approval card"):
        store.approve(tenant.slug, "own", actor=approver, via="bot", nonce=card.nonce, at=now)


@pytest.mark.parametrize("statement", [
    f"UPDATE slot_channel_content SET caption='sneaky' WHERE channel_id='{TG}'",
    f"UPDATE slot_channel_asset SET asset_id='one' WHERE channel_id='{TG}'",
    f"UPDATE slot_channel_asset SET position=position+7*(asset_id='two') WHERE channel_id='{IG}'"],
    ids=["text", "media", "order"])
def test_an_edit_past_the_store_resets_the_approval(store, tenant, own, now, approver, statement):
    store.approve(tenant.slug, "own", actor=approver, via="cli", at=now)
    sql(store, statement)
    assert store.check_approval(store.get_slot(tenant.slug, "own")).approved_version is None


def test_revise_rolls_back_whole_when_the_new_list_names_a_missing_asset(store, tenant, own):
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        store.revise(tenant.slug, "own", caption="x", at=own.at, channel_content={TG: {"media_ids": ["missing"]}})
    assert store.get_slot(tenant.slug, "own") == own


def test_only_the_delivered_channels_own_files_count_as_published(store, tenant, own, now):
    delivery = store.begin_delivery(own, FB, at=now)
    store.checkpoint(delivery, Result(state="published"))
    assert store.delivered_asset_ids(tenant.slug) == {"one", "two"}
    delivery = store.begin_delivery(own, TG, at=now)
    store.checkpoint(delivery, Result(state="published"))
    assert store.delivered_asset_ids(tenant.slug) == {"one", "two", "three"}


def test_the_tick_hands_every_publisher_only_its_channels_files(store, tenant, own, now, client):
    seen = {}

    class Spy(DryPublisher):
        def publish(self, delivery, slot, channel, media):
            seen[channel.id] = [a.id for a in media]
            return super().publish(delivery, slot, channel, media)

    tick(store, tenant, clock=lambda: now, client=client, factory=lambda channel, http, gate, checkpoint: Spy(http))
    assert seen == {FB: ["one", "two"], IG: ["two", "one"], TG: ["three"]}


def test_the_send_gate_stops_when_the_channels_text_changed_during_submission(store, tenant, now, client, files):
    slot = Slot(id="race", tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[TG], caption="Shared",
                channel_content={TG: ChannelContent(caption="Telegram words")})
    store.add_slot(slot)
    published = []

    def factory(channel, http, gate, checkpoint):
        def publish(delivery, slot, channel, media):
            sql(store, "UPDATE slot_channel_content SET caption='sneaky' WHERE slot_id='race'")
            gate()
            published.append(channel.id)
            return Result(state="published")
        return SimpleNamespace(preflight=lambda *args: None, publish=publish)

    tick(store, tenant, clock=lambda: now, client=client, factory=factory)
    assert published == []
    assert "slot content changed" in json.dumps([tuple(r) for r in store.db.execute("SELECT * FROM delivery")]
                                                + [tuple(r) for r in store.db.execute("SELECT * FROM event_log")])


def test_the_postiz_mirror_draft_carries_the_channels_own_content(respx_mock, store, tenant, own, now, client, monkeypatch):
    channel = tenant.channel(IG)
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    store.revise(tenant.slug, "own", caption=None, at=own.at,
                 channel_content={IG: ChannelContent(caption="Instagram words", media_ids=["two"])})
    early = now - timedelta(hours=1)
    fake = FakePostiz(respx_mock, {"int-1": "instagram"}, early)
    report = tick(store, tenant, clock=lambda: early, client=client, mirror=True)
    draft, = fake.posts.values()
    assert report.mirror.synced == 1 and draft["state"] == "DRAFT"
    assert "Instagram words" in draft["content"] and len(draft["image"]) == 1


def test_card_names_the_text_and_the_files_of_every_channel(store, tenant, own):
    card = render(tenant, own, store.media(own), "abc123", "en")
    number = {a.id: n for n, a in enumerate(store.media(own), 1)}
    assert "Text Facebook, Instagram:\nShared words" in card and "Text Telegram:\nTelegram words" in card
    assert f"Media Telegram: №{number['three']}" in card
    assert f"Media Instagram: №{number['two']}, №{number['one']}" in card


def test_admin_shows_the_channels_own_text_and_files(tmp_path, tenant):
    path, clock = tmp_path / "admin.sqlite3", Clock()
    tenant.channels = tenant.channels[:1]
    ids = seed(path, tenant)
    with Store(path) as store:
        slot = store.get_slot("demo", ids["demo-awaiting"])
        file = tmp_path / "own.jpg"
        file.write_bytes(b"own file")
        store.add_asset(Asset(id="own-file", tenant_slug="demo", source=str(file), kind="photo"))
        store.revise("demo", slot.id, caption="Shared words", at=slot.at, channel_content={
            slot.channel_ids[0]: ChannelContent(caption="Own <b>words</b>", media_ids=["own-file"])})
    with TestClient(create_app(path, settings(), clock=clock)) as http:
        login(http, clock, "demo-approver")
        for url in (f"/cf/plan/{slot.id}", f"/cf/approvals/{slot.id}", "/cf/plan", "/cf/approvals"):
            page = http.get(url)
            assert page.status_code == 200, url
            assert "Shared words" in page.text and "Own &lt;b&gt;words&lt;/b&gt;" in page.text, url
        sheet = re.sub(r"\s+", " ", http.get(f"/cf/plan/{slot.id}").text)
        assert f"Own text for {slot.channel_ids[0]}" in sheet and f"Media for {slot.channel_ids[0]}: file 1<" in sheet
        assert http.get(f"/cf/media/{slot.id}/own-file").content == b"own file"


@pytest.mark.parametrize("same", [True, False])
def test_the_legacy_bridge_exports_one_common_content_or_refuses(store, tenant, now, files, tmp_path, approver, same):
    for channel in (FB, IG):
        tenant.channel(channel).active_publisher = ActivePublisher.LEGACY_AUTOPOST
    store.register(tenant)
    for channel in (FB, IG):
        sql(store, "UPDATE channel SET active_publisher='legacy_autopost' WHERE id=?", channel)
    words = ChannelContent(caption="Legacy words", media_ids=["two"])
    slot = Slot(id="bridge", tenant_slug=tenant.slug, at=now + timedelta(hours=5), kind="post", channel_ids=[FB, IG, TG],
                caption="Shared", media_ids=["one"], channel_content={FB: words, **({IG: words} if same else {})})
    store.add_slot(slot)
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    target = tmp_path / "runtime"
    target.mkdir()
    plan = bridge_legacy.export(store, tenant, target, now=now, apply=False)
    exported = [s for s in plan.slots if s.get("id") == "bridge"]
    if same:
        assert exported[0]["caption"] == "Legacy words" and len(exported[0]["files"]) == 1
        assert sorted(exported[0]["channels"]) == ["fb", "ig"]
    else:
        assert exported == [] and any("one text and one file list" in d.reason for d in plan.decisions), plan.decisions
