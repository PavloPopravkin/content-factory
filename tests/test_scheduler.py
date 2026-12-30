from datetime import datetime, timedelta, timezone

import httpx
import pytest

from content_factory import shabbat
from content_factory.config import WeeklyBlackout
from content_factory.models import ChannelContent, Kind, Result, State
from content_factory.publishers.dry import DryPublisher
from content_factory.scheduler import publisher_for, tick
from content_factory.storage import LockedError, Store
from postiz_fake import FakePostiz

TG = "https://api.telegram.org/botfake-token"


def telegram(tenant, monkeypatch):
    tenant.channels[0].publisher = "telegram"
    monkeypatch.setenv(tenant.channels[0].secret_ref, "fake-token")


def test_dry_tick_idempotent(store, tenant, slot, now, client):
    store.add_slot(slot)
    first = tick(store, tenant, clock=lambda: now, client=client)
    assert first.published == 1
    assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED
    assert len(store.parts(tenant.slug, store.deliveries(tenant.slug)[0].id)) == 1
    second = tick(store, tenant, clock=lambda: now, client=client)
    assert second.published == 0 and second.skipped == 1
    assert store.deliveries(tenant.slug)[0].attempts == 1


def test_unapproved_revision_then_approval(store, tenant, slot, now, client, approver):
    tenant.approval.mode = "manual"
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).blocked == 1
    assert store.deliveries(tenant.slug) == []
    store.approve(tenant.slug, slot.id, actor=approver, via="cli")
    revised = store.revise(tenant.slug, slot.id, caption="changed", at=now)
    assert tick(store, tenant, clock=lambda: now, client=client).blocked == 1
    store.approve(tenant.slug, slot.id, actor=approver, via="cli")
    assert tick(store, tenant, clock=lambda: now, client=client).published == 1
    assert store.get_slot(tenant.slug, slot.id).approved_version == revised.version


def test_cancelled_and_future_ignored(store, tenant, slot, now, client):
    slot.at = now + timedelta(minutes=1)
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).published == 0
    store.cancel(tenant.slug, slot.id)
    assert tick(store, tenant, clock=lambda: now + timedelta(hours=1), client=client).published == 0
    assert not store.deliveries(tenant.slug)


def test_cap_does_not_block_same_slot_second_channel(store, tenant, slot, now, client):
    second = tenant.channels[0].model_copy(update={"id": "second"})
    tenant.channels.append(second)
    tenant.schedule.daily_caps[Kind.POST] = 1
    store.register(tenant)
    slot.channel_ids.append(second.id)
    store.add_slot(slot)
    report = tick(store, tenant, clock=lambda: now, client=client)
    assert report.published == 2 and report.blocked == 0
    extra = slot.model_copy(update={"id": "extra-slot", "channel_ids": [second.id]})
    store.add_slot(extra)
    assert tick(store, tenant, clock=lambda: now, client=client).blocked == 1


def test_backlog_respects_real_time_gap(store, tenant, slot, now, client):
    tenant.schedule.min_gap_minutes = 30
    slot.at = now - timedelta(hours=2)
    later = slot.model_copy(update={"id": "later", "at": slot.at + timedelta(hours=1)})
    store.add_slot(slot)
    store.add_slot(later)
    first = tick(store, tenant, clock=lambda: now, client=client)
    assert first.published == 1 and first.blocked == 1
    assert tick(store, tenant, clock=lambda: now + timedelta(minutes=30), client=client).published == 1


def test_real_time_gap_counts_a_later_attempt_in_another_slot(store, tenant, slot, now, client):
    second = tenant.channels[0].model_copy(update={"id": "second"})
    tenant.channels.append(second)
    tenant.schedule.min_gap_minutes = 30
    store.register(tenant)
    slot.channel_ids.append(second.id)
    store.add_slot(slot)
    store.checkpoint(store.begin_delivery(slot, slot.channel_ids[0], at=now), Result(state=State.PUBLISHED))
    retry_at = now + timedelta(minutes=30)
    store.defer(store.begin_delivery(slot, second.id, at=now), at=retry_at, error="rate limit")
    later = slot.model_copy(update={"id": "later", "at": retry_at, "channel_ids": [second.id]})
    store.add_slot(later)

    report = tick(store, tenant, clock=lambda: retry_at, client=client)
    assert (report.published, report.blocked) == (1, 1)
    assert store.deliveries(tenant.slug, later.id) == []
    assert tick(store, tenant, clock=lambda: retry_at + timedelta(minutes=30), client=client).published == 1


def test_blackout_at_actual_time_not_old_schedule(store, tenant, slot, client):
    tenant.schedule.blackout = [WeeklyBlackout.model_validate({"type": "weekly", "from": "fri 15:00", "to": "sat 21:00"})]
    slot.at = datetime.fromisoformat("2026-10-23T14:00:00+03:00")
    store.add_slot(slot)
    now = datetime.fromisoformat("2026-10-23T16:00:00+03:00")
    assert tick(store, tenant, clock=lambda: now, client=client).blocked == 1
    assert not store.deliveries(tenant.slug)


def test_timeout_is_unknown_and_never_auto_retried(respx_mock, store, tenant, slot, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    store.add_slot(slot)
    send = respx_mock.post(TG + "/sendMessage").mock(side_effect=httpx.ReadTimeout("lost"))
    assert tick(store, tenant, clock=lambda: now, client=client).unknown == 1
    [original] = store.deliveries(tenant.slug)
    assert original.state == State.UNKNOWN and "ReadTimeout" in original.error
    for _ in range(2):
        report = tick(store, tenant, clock=lambda: now, client=client)
        assert report.skipped == 1 and report.reconciled == 0
    assert store.deliveries(tenant.slug) == [original]
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE delivery_id=? AND event='unknown'",
                            (original.id,)).fetchone()[0] == 1
    assert send.call_count == 1


def test_committed_before_external_call(respx_mock, store, tenant, slot, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    store.add_slot(slot)
    def response(request):
        with Store(store.path) as observer:
            deliveries = observer.deliveries(tenant.slug)
            assert len(deliveries) == 1 and deliveries[0].state == State.SUBMITTING
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    respx_mock.post(TG + "/sendMessage").mock(side_effect=response)
    assert tick(store, tenant, clock=lambda: now, client=client).published == 1


def test_partial_album_retains_caption_message(respx_mock, store, tenant, slot, photo, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    second = photo.model_copy(update={"id": "second"})
    for asset in (photo, second):
        store.add_asset(asset)
    slot.media_ids = [photo.id, second.id]
    slot.caption = "x" * 1025
    store.add_slot(slot)
    text = respx_mock.post(TG + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 41}})
    album = respx_mock.post(TG + "/sendMediaGroup").mock(side_effect=httpx.ReadTimeout("lost"))
    assert tick(store, tenant, clock=lambda: now, client=client).unknown == 1
    delivery = store.deliveries(tenant.slug)[0]
    assert [p.external_id for p in store.parts(tenant.slug, delivery.id)] == ["41"]
    assert delivery.external_ids["message_ids"] == ["41"]
    tick(store, tenant, clock=lambda: now, client=client)
    assert text.call_count == album.call_count == 1


def test_recheck_blackout_between_meta_steps(respx_mock, store, tenant, slot, photo, client, monkeypatch):
    channel = tenant.channels[0]
    channel.publisher, channel.type, channel.external_id = "meta", "fb_page", "page"
    monkeypatch.setenv(channel.secret_ref, "fake-token")
    tenant.schedule.blackout = [WeeklyBlackout.model_validate({"type": "weekly", "from": "fri 15:00", "to": "sat 21:00"})]
    moment = [datetime.fromisoformat("2026-10-23T14:59:59+03:00")]
    slot.at = moment[0] - timedelta(minutes=1)
    slot.media_ids = [photo.id]
    store.add_asset(photo)
    store.add_slot(slot)
    def response(request):
        moment[0] += timedelta(seconds=2)
        return httpx.Response(200, json={"id": "uploaded-photo"})
    respx_mock.post("https://graph.facebook.com/v25.0/page/photos").mock(side_effect=response)
    report = tick(store, tenant, clock=lambda: moment[0], client=client)
    assert report.unknown == 1
    assert len(respx_mock.calls) == 1
    delivery = store.deliveries(tenant.slug)[0]
    assert delivery.external_ids["photo_uploads"] == ["uploaded-photo"]
    assert "blackout" in delivery.error


def test_recheck_cancellation_between_requests(respx_mock, store, tenant, slot, photo, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    store.add_asset(photo)
    slot.media_ids = [photo.id]
    slot.caption = "x" * 1025
    store.add_slot(slot)
    def response(request):
        store.cancel(tenant.slug, slot.id)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    respx_mock.post(TG + "/sendMessage").mock(side_effect=response)
    assert tick(store, tenant, clock=lambda: now, client=client).unknown == 1
    assert len(respx_mock.calls) == 1


def test_crash_fence_recovered_unknown_without_publish(store, tenant, slot, now, client):
    store.add_slot(slot)
    store.begin_delivery(slot, slot.channel_ids[0], at=now)
    report = tick(store, tenant, clock=lambda: now, client=client)
    assert report.published == 0
    assert store.deliveries(tenant.slug)[0].state == State.UNKNOWN


@pytest.mark.parametrize("state", [State.ACCEPTED, State.UNKNOWN])
def test_tenant_named_legacy_reconciles_factory_delivery(store, tenant, slot, now, client, state):
    tenant.slug = "legacy"
    slot.tenant_slug = tenant.slug
    store.register(tenant)
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
    store.checkpoint(delivery, Result(state=state, external_ids={"dry_id": delivery.delivery_key}))
    report = tick(store, tenant, clock=lambda: now, client=client)
    assert report.reconciled == 1 and report.published == 0
    assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED


def test_accepted_reconciles_without_post(respx_mock, store, tenant, slot, now, client, monkeypatch):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    store.add_slot(slot)
    fake = FakePostiz(respx_mock, {channel.external_id: "telegram"}, now)
    assert tick(store, tenant, clock=lambda: now, client=client).accepted == 1
    assert tick(store, tenant, clock=lambda: now, client=client).reconciled == 1
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE event='accepted'").fetchone()[0] == 1
    fake.run_workflow(store.deliveries(tenant.slug)[0].external_ids["post_id"])
    report = tick(store, tenant, clock=lambda: now, client=client)
    # Reconcile only reads: the draft was created once and promoted once.
    assert report.reconciled == 1 and fake.post_types() == ["draft", "update"] and len(fake.requests("PUT", ".*")) == 1
    assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED


def test_reconcile_never_turns_read_error_into_failed(respx_mock, store, tenant, slot, now, client, monkeypatch):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
    store.checkpoint(delivery, Result(state=State.ACCEPTED, external_ids={"post_id": "p1"}))
    respx_mock.get("https://postiz.test/api/public/v1/posts").respond(401, json={})
    tick(store, tenant, clock=lambda: now, client=client)
    assert store.deliveries(tenant.slug)[0].state == State.ACCEPTED


def test_missing_secret_preflight_no_fence(store, tenant, slot, now, client, monkeypatch):
    tenant.channels[0].publisher = "telegram"
    monkeypatch.delenv(tenant.channels[0].secret_ref, raising=False)
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).failed == 1
    assert store.deliveries(tenant.slug) == []


MB = 1024 ** 2


@pytest.mark.parametrize("caption,sizes,why", [
    ("x" * 16385, [], "text is over 16384 characters"),
    ("", [], "message is empty"),
    ("Hello", [1] * 11, "album requires 2-10 items"),
    ("Hello", [10 * MB + 1], "photo is over 10 MB"),
    ("Hello", [9 * MB] * 6, "together over 50 MB"),
], ids=["text", "empty", "album", "photo", "together"])
def test_a_post_telegram_cannot_take_stops_before_the_fence_and_leaves_once_it_is_fixed(
        respx_mock, store, tenant, slot, photo, now, client, monkeypatch, tmp_path, caption, sizes, why):
    telegram(tenant, monkeypatch)
    provider = respx_mock.route(host="api.telegram.org").respond(200, json={"ok": True, "result": {"message_id": 1}})
    store.add_asset(photo)
    for n, size in enumerate(sizes):
        path = tmp_path / f"{n}.jpg"
        with path.open("wb") as sparse:
            sparse.truncate(size)
        asset = photo.model_copy(update={"id": f"file-{n}", "source": str(path)})
        store.add_asset(asset)
        slot.media_ids.append(asset.id)
    slot.caption = caption
    store.add_slot(slot)
    for _ in range(2):  # a refusal before the fence is asked again by every tick
        assert tick(store, tenant, clock=lambda: now, client=client).failed == 1
    assert store.deliveries(tenant.slug) == [] and provider.call_count == 0
    events = store.db.execute("SELECT details FROM event_log WHERE event='preflight_failed' AND slot_id=?", (slot.id,)).fetchall()
    assert len(events) == 2 and all(why in row[0] for row in events)
    store.revise(tenant.slug, slot.id, caption="Hello", at=now, channel_content={
        slot.channel_ids[0]: ChannelContent(media_ids=[photo.id])})
    assert tick(store, tenant, clock=lambda: now, client=client).published == 1 and provider.call_count == 1


def test_a_long_send_does_not_make_the_next_slot_missed(respx_mock, store, tenant, slot, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    moment = [now]
    slot.at = now - timedelta(minutes=1)  # sent first
    neighbour = slot.model_copy(update={"id": "neighbour", "at": now, "caption": "Second"})
    store.add_slot(slot)
    store.add_slot(neighbour)

    def response(request):
        moment[0] += timedelta(minutes=tenant.schedule.max_lateness_minutes + 1)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    send = respx_mock.post(TG + "/sendMessage").mock(side_effect=response)
    report = tick(store, tenant, clock=lambda: moment[0], client=client)
    assert (report.published, report.missed, send.call_count) == (2, 0, 2)
    assert not store.get_slot(tenant.slug, neighbour.id).missed


def test_a_slot_in_time_at_the_start_of_the_tick_is_sent_whole(respx_mock, store, tenant, slot, photo, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    moment = [now]
    store.add_asset(photo)
    slot.media_ids, slot.caption = [photo.id], "x" * 1025
    store.add_slot(slot)

    def response(request):  # the text outlasts the lateness of its own slot
        moment[0] += timedelta(minutes=tenant.schedule.max_lateness_minutes + 1)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    respx_mock.post(TG + "/sendMessage").mock(side_effect=response)
    media = respx_mock.post(TG + "/sendPhoto").respond(200, json={"ok": True, "result": {"message_id": 2}})
    assert tick(store, tenant, clock=lambda: moment[0], client=client).published == 1 and media.call_count == 1


def test_characterisation_a_slot_already_late_at_the_start_of_the_tick_is_missed(store, tenant, slot, now, client):
    store.add_slot(slot)
    late = now + timedelta(minutes=tenant.schedule.max_lateness_minutes, seconds=1)
    assert tick(store, tenant, clock=lambda: late, client=client).missed == 1
    assert store.deliveries(tenant.slug) == []


def test_tick_does_not_mark_a_concurrently_rescheduled_slot_missed(store, tenant, slot, now, client,
                                                                  approver, monkeypatch):
    store.add_slot(slot)
    late = now + timedelta(minutes=tenant.schedule.max_lateness_minutes, seconds=1)
    rescheduled = late + timedelta(days=1)
    miss = store.miss

    def move_before_miss(candidate):
        with Store(store.path) as other:
            other.revise(tenant.slug, slot.id, caption=None, at=rescheduled)
            other.approve(tenant.slug, slot.id, actor=approver, via="cli", at=late)
        return miss(candidate)

    monkeypatch.setattr(store, "miss", move_before_miss)
    assert tick(store, tenant, clock=lambda: late, client=client).missed == 0
    current = store.get_slot(tenant.slug, slot.id)
    assert (current.at, current.version, current.approved_version, current.missed) == (rescheduled, 2, 2, False)
    assert store.db.execute("SELECT 1 FROM event_log WHERE event='slot_missed'").fetchone() is None


def test_other_tenant_history_not_counted(store, tenant, slot, now, client):
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    store.register(other)
    other_slot = slot.model_copy(update={"id": "other-slot", "tenant_slug": other.slug})
    store.add_slot(other_slot)
    assert tick(store, other, clock=lambda: now, client=client).published == 1
    tenant.schedule.daily_caps[Kind.POST] = 1
    tenant.schedule.min_gap_minutes = 60
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).published == 1


def test_tick_file_lock(store, tenant, slot, now, client):
    store.add_slot(slot)
    with store.lock():
        with pytest.raises(LockedError):
            tick(store, tenant, clock=lambda: now, client=client)


def test_unexpected_exception_leaves_durable_unknown(store, tenant, slot, now, client):
    class Broken(DryPublisher):
        def publish(self, *args):
            raise RuntimeError("unexpected")
    def factory(channel, session, gate, checkpoint):
        return Broken(session, gate=gate, checkpoint=checkpoint)
    store.add_slot(slot)
    with pytest.raises(RuntimeError, match="unexpected"):
        tick(store, tenant, clock=lambda: now, client=client, factory=factory)
    assert store.deliveries(tenant.slug)[0].state == State.UNKNOWN


def test_definitive_rejection_is_failed_and_not_retried(respx_mock, store, tenant, slot, now, client, monkeypatch):
    telegram(tenant, monkeypatch)
    store.add_slot(slot)
    rejected = respx_mock.post(TG + "/sendMessage").respond(403, json={"ok": False})
    assert tick(store, tenant, clock=lambda: now, client=client).failed == 1
    tick(store, tenant, clock=lambda: now, client=client)
    assert rejected.call_count == 1 and store.deliveries(tenant.slug)[0].state == State.FAILED


def test_reconciliation_obeys_blackout(respx_mock, store, tenant, slot, client, monkeypatch):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    tenant.schedule.blackout = [WeeklyBlackout.model_validate({"type": "weekly", "from": "fri 15:00", "to": "sat 21:00"})]
    slot.at = datetime.fromisoformat("2026-10-22T10:00:00+03:00")
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=slot.at)
    store.checkpoint(delivery, Result(state=State.ACCEPTED, external_ids={"post_id": "p1"}))
    report = tick(store, tenant, clock=lambda: datetime.fromisoformat("2026-10-23T16:00:00+03:00"), client=client)
    assert report.reconciled == 0 and len(respx_mock.calls) == 0
    assert store.deliveries(tenant.slug)[0].state == State.ACCEPTED


# --- the platform Shabbat window on the direct publish path ----------------------------------------------------------
# The conftest tenant has `schedule.blackout == []` and the Kyiv place: only the platform window can stop it.

SATURDAY_IN_WINDOW = datetime(2026, 10, 24, 10, tzinfo=timezone.utc)


def use_publisher(tenant, monkeypatch, name):
    channel = tenant.channels[0]
    if name == "dry":
        return
    channel.publisher = name
    if name == "meta":
        channel.type, channel.external_id = "fb_page", "page"
    monkeypatch.setenv(channel.secret_ref, "fake-token")


def window_start(tenant):
    """First denied instant of the window of Friday 2026-10-23, tenant places and platform baseline together."""
    verdict = shabbat.check(datetime(2026, 10, 23, 6, tzinfo=timezone.utc), tenant.shabbat_locations)
    assert verdict.allowed and verdict.window is not None
    return verdict.window.start


class Spy:
    """A factory that counts the adapters built; a denied tick must not build one."""
    def __init__(self):
        self.built, self.lines = [], []

    def __call__(self, channel, session, gate, checkpoint):
        self.built.append(channel.id)
        return publisher_for(channel, session, gate, checkpoint)


@pytest.mark.parametrize("publisher", ["dry", "telegram", "meta"])
def test_shabbat_window_denies_a_direct_publish_without_any_tenant_blackout(
        respx_mock, store, tenant, slot, client, monkeypatch, publisher):
    use_publisher(tenant, monkeypatch, publisher)
    assert tenant.schedule.blackout == [] and tenant.shabbat_locations
    assert shabbat.check(SATURDAY_IN_WINDOW, tenant.shabbat_locations).code == shabbat.Code.IN_WINDOW
    provider = respx_mock.route().respond(200, json={"ok": True, "result": {"message_id": 1}, "id": "1"})
    slot.at = SATURDAY_IN_WINDOW
    store.add_slot(slot)
    spy = Spy()
    report = tick(store, tenant, clock=lambda: SATURDAY_IN_WINDOW, client=client, factory=spy, emit=spy.lines.append)
    assert (report.blocked, report.published, report.failed, report.unknown) == (1, 0, 0, 0)
    assert spy.built == [] and provider.call_count == 0
    assert store.deliveries(tenant.slug) == []
    assert spy.lines == [f"blocked {slot.id}/{slot.channel_ids[0]}: shabbat_window"]


@pytest.mark.parametrize("media,minutes_before_window,reason", [
    (None, 10, None),                  # nothing to upload: lead 0, the window is still ahead
    ("photo", 20, None),               # 15 minute photo lead not reached
    ("photo", 10, "shabbat_deadline"),
    ("video", 70, None),               # 60 minute video lead not reached
    ("video", 50, "shabbat_deadline"),
])
def test_send_lead_of_the_media_applies_before_the_window_opens(
        store, tenant, slot, photo, video, client, media, minutes_before_window, reason):
    moment = window_start(tenant) - timedelta(minutes=minutes_before_window)
    if media:
        asset = {"photo": photo, "video": video}[media]
        store.add_asset(asset)
        slot.media_ids = [asset.id]
    assert shabbat.check(moment, tenant.shabbat_locations, media).allowed is (reason is None)
    slot.at = moment
    store.add_slot(slot)
    spy = Spy()
    report = tick(store, tenant, clock=lambda: moment, client=client, factory=spy, emit=spy.lines.append)
    if reason is None:
        assert (report.published, report.blocked) == (1, 0)
    else:
        assert (report.published, report.blocked) == (0, 1)
        assert spy.built == [] and store.deliveries(tenant.slug) == []
        assert spy.lines == [f"blocked {slot.id}/{slot.channel_ids[0]}: {reason}"]


def test_an_unreadable_shabbat_window_denies(store, tenant, slot, now, client, monkeypatch):
    monkeypatch.setattr(shabbat, "check", lambda *args, **kwargs: shabbat.Verdict(
        False, shabbat.Code.ERR_BAD_TZ, "unknown tz for Kyiv"))
    store.add_slot(slot)
    spy = Spy()
    report = tick(store, tenant, clock=lambda: now, client=client, factory=spy, emit=spy.lines.append)
    assert (report.blocked, report.published) == (1, 0)
    assert spy.built == [] and store.deliveries(tenant.slug) == []
    assert spy.lines == [f"blocked {slot.id}/{slot.channel_ids[0]}: shabbat_unknown, shabbat_error:error_bad_tz"]


def test_window_opening_between_meta_steps_stops_the_next_request(
        respx_mock, store, tenant, slot, photo, client, monkeypatch):
    use_publisher(tenant, monkeypatch, "meta")
    tenant.schedule.max_lateness_minutes = 240  # only the window may stop the second request
    moment = [window_start(tenant) - timedelta(minutes=40)]
    slot.at = moment[0]
    slot.media_ids = [photo.id]
    store.add_asset(photo)
    store.add_slot(slot)

    def response(request):
        moment[0] += timedelta(minutes=50)  # the upload ends inside the window
        return httpx.Response(200, json={"id": "uploaded-photo"})

    respx_mock.post("https://graph.facebook.com/v25.0/page/photos").mock(side_effect=response)
    report = tick(store, tenant, clock=lambda: moment[0], client=client)
    assert report.unknown == 1
    assert len(respx_mock.calls) == 1
    delivery = store.deliveries(tenant.slug)[0]
    assert delivery.external_ids["photo_uploads"] == ["uploaded-photo"]
    assert "shabbat_window" in delivery.error


# --- time of check vs time of use: the window is asked LAST, after every read of the gate --------------------------
# A gate that takes the clock first and then reads the database, hashes a file or loads the history carries its allow
# across the opening of the window when that read is slow. Each test below makes ONE read slow: it moves the fake
# clock to the first minute of the window, as a lock wait or a large video would.

def crossing_read(monkeypatch, moment, at, method, *, when=lambda store: True):
    original = getattr(Store, method)

    def slow(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if when(self):
            moment[0] = at
        return result
    monkeypatch.setattr(Store, method, slow)


def planned_before_window(tenant, slot, store, hours=3):
    start = window_start(tenant)
    moment = [start - timedelta(hours=hours)]
    slot.at = moment[0]
    store.add_slot(slot)
    return moment, start + timedelta(minutes=1)


@pytest.mark.parametrize("publisher,crosses", [("dry", False), ("dry", True), ("telegram", True), ("meta", True)])
def test_window_opening_during_the_selection_reads_writes_no_fence_and_builds_no_adapter(
        respx_mock, store, tenant, slot, client, monkeypatch, publisher, crosses):
    use_publisher(tenant, monkeypatch, publisher)
    provider = respx_mock.route().respond(200, json={"ok": True, "result": {"message_id": 1}, "id": "1"})
    moment, inside = planned_before_window(tenant, slot, store)
    if crosses:
        crossing_read(monkeypatch, moment, inside, "history")
    spy = Spy()
    report = tick(store, tenant, clock=lambda: moment[0], client=client, factory=spy, emit=spy.lines.append)
    if not crosses:
        assert (report.published, report.blocked) == (1, 0)  # the same tick without the slow read publishes
        return
    assert (report.blocked, report.published, report.failed, report.unknown) == (1, 0, 0, 0)
    assert spy.built == [] and provider.call_count == 0
    assert store.deliveries(tenant.slug) == []
    assert spy.lines == [f"blocked {slot.id}/{slot.channel_ids[0]}: shabbat_window"]


def test_window_opening_while_the_slot_is_hashed_writes_no_fence(respx_mock, store, tenant, slot, client, monkeypatch):
    use_publisher(tenant, monkeypatch, "telegram")
    provider = respx_mock.route().respond(200, json={"ok": True, "result": {"message_id": 1}})
    moment, inside = planned_before_window(tenant, slot, store)
    crossing_read(monkeypatch, moment, inside, "content_hash")  # the fingerprint taken after the selection gate
    spy = Spy()
    report = tick(store, tenant, clock=lambda: moment[0], client=client, factory=spy, emit=spy.lines.append)
    assert (report.blocked, report.published, report.failed, report.unknown) == (1, 0, 0, 0)
    assert provider.call_count == 0
    assert store.deliveries(tenant.slug) == []  # refused before the fence, not after it
    assert spy.lines == [f"blocked {slot.id}/{slot.channel_ids[0]}: shabbat_window"]


@pytest.mark.parametrize("publisher", ["telegram", "meta"])  # the outcome belongs to the scheduler, not to an adapter
def test_window_opening_during_a_request_gate_read_sends_nothing(respx_mock, store, tenant, slot, client, monkeypatch, publisher):
    use_publisher(tenant, monkeypatch, publisher)
    provider = respx_mock.route().respond(200, json={"ok": True, "result": {"message_id": 1}})
    moment, inside = planned_before_window(tenant, slot, store)
    # Quick until the fence is written: only the gate of the adapter's own request reads slowly.
    crossing_read(monkeypatch, moment, inside, "history", when=lambda s: bool(s.deliveries(tenant.slug)))
    report = tick(store, tenant, clock=lambda: moment[0], client=client)
    assert report.deferred == 1 and provider.call_count == 0
    [delivery] = store.deliveries(tenant.slug)
    assert delivery.state == State.DEFERRED and "shabbat_window" in delivery.error
    late = slot.at + timedelta(minutes=tenant.schedule.max_lateness_minutes + 1)
    assert tick(store, tenant, clock=lambda: late, client=client).missed == 1 and provider.call_count == 0


def window_opens_during_the_download(respx_mock, store, tenant, slot, photo, monkeypatch, caption):
    """Telegram refuses the photo by its URL 40 minutes before the window, and the window opens while the factory
    downloads the file. Returns the clock, the window and the requests: the sends by URL, the uploads, the downloads."""
    use_publisher(tenant, monkeypatch, "telegram")
    tenant.schedule.max_lateness_minutes = 3000  # the slot is still in time after the window
    monkeypatch.setattr("content_factory.publishers.base.socket.getaddrinfo",
                        lambda host, port, **kwargs: [(2, 1, 6, "", ("93.184.215.14", port))])
    before = window_start(tenant) - timedelta(minutes=40)
    window = shabbat.check(before, tenant.shabbat_locations).window
    moment, by_url, uploads, downloads = [before], [], [], []
    store.add_asset(photo)
    slot.at, slot.media_ids, slot.caption = before, [photo.id], caption
    store.add_slot(slot)

    def send(request):
        if request.headers["Content-Type"].startswith("multipart/"):
            uploads.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
        by_url.append(request)
        return httpx.Response(400, json={"ok": False, "error_code": 400,
                                         "description": "Bad Request: failed to get HTTP URL content"})

    def download(request):
        downloads.append(request)
        moment[0] = max(moment[0], window.start + timedelta(minutes=1))
        return httpx.Response(200, content=b"x")
    respx_mock.post(TG + "/sendPhoto").mock(side_effect=send)
    respx_mock.get(host="93.184.215.14").mock(side_effect=download)
    return moment, window, by_url, uploads, downloads


def test_a_window_that_opens_during_the_download_defers_the_post_until_the_window_ends(
        respx_mock, store, tenant, slot, photo, client, monkeypatch):
    moment, window, by_url, uploads, downloads = window_opens_during_the_download(
        respx_mock, store, tenant, slot, photo, monkeypatch, "short")
    assert tick(store, tenant, clock=lambda: moment[0], client=client).deferred == 1
    [delivery] = store.deliveries(tenant.slug)
    assert delivery.state == State.DEFERRED and "shabbat_window" in delivery.error
    blocked = store.db.execute("SELECT details FROM event_log WHERE event='publish_blocked' AND delivery_id=?",
                               (delivery.id,)).fetchall()
    assert len(blocked) == 1 and "shabbat_window" in blocked[0][0]
    for inside in (window.start + timedelta(minutes=2), window.end - timedelta(minutes=1)):
        moment[0] = inside
        assert tick(store, tenant, clock=lambda: moment[0], client=client).blocked == 1
    assert (len(by_url), len(downloads), len(uploads)) == (1, 1, 0)
    moment[0] = window.end + timedelta(minutes=1)
    assert tick(store, tenant, clock=lambda: moment[0], client=client).published == 1
    tick(store, tenant, clock=lambda: moment[0], client=client)
    assert (len(by_url), len(downloads), len(uploads)) == (2, 2, 1)
    [delivery] = store.deliveries(tenant.slug)
    assert delivery.state == State.PUBLISHED and delivery.attempts == 2


def test_characterisation_a_window_that_opens_during_the_download_after_a_sent_text_ends_unknown(
        respx_mock, store, tenant, slot, photo, client, monkeypatch):
    moment, window, by_url, uploads, downloads = window_opens_during_the_download(
        respx_mock, store, tenant, slot, photo, monkeypatch, "x" * 1025)
    text = respx_mock.post(TG + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    assert tick(store, tenant, clock=lambda: moment[0], client=client).unknown == 1
    moment[0] = window.end + timedelta(minutes=1)
    tick(store, tenant, clock=lambda: moment[0], client=client)
    assert store.deliveries(tenant.slug)[0].state == State.UNKNOWN
    assert (text.call_count, len(by_url), len(downloads), len(uploads)) == (1, 1, 1, 0)


def accepted_postiz_delivery(store, tenant, slot, monkeypatch, at):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    slot.at = at
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=at)
    store.checkpoint(delivery, Result(state=State.ACCEPTED, external_ids={"post_id": "p1"}))


def test_reconciliation_makes_no_provider_read_in_the_window_without_a_tenant_blackout(
        respx_mock, store, tenant, slot, client, monkeypatch):
    assert tenant.schedule.blackout == []
    accepted_postiz_delivery(store, tenant, slot, monkeypatch, SATURDAY_IN_WINDOW - timedelta(days=1))
    report = tick(store, tenant, clock=lambda: SATURDAY_IN_WINDOW, client=client)
    assert report.reconciled == 0 and len(respx_mock.calls) == 0
    assert store.deliveries(tenant.slug)[0].state == State.ACCEPTED


def test_an_unreadable_window_stops_reconciliation(respx_mock, store, tenant, slot, client, monkeypatch):
    accepted_postiz_delivery(store, tenant, slot, monkeypatch, SATURDAY_IN_WINDOW - timedelta(days=3))
    monkeypatch.setattr(shabbat, "check", lambda *args, **kwargs: shabbat.Verdict(
        False, shabbat.Code.ERR_BAD_TZ, "unknown tz for Kyiv"))
    report = tick(store, tenant, clock=lambda: SATURDAY_IN_WINDOW + timedelta(days=3), client=client)
    assert report.reconciled == 0 and len(respx_mock.calls) == 0


@pytest.mark.parametrize("crosses", [False, True])
def test_window_opening_during_the_mirror_reads_creates_no_draft(
        respx_mock, store, tenant, slot, client, monkeypatch, crosses):
    channel = tenant.channels[0]
    channel.publisher, channel.type, channel.external_id = "postiz", "ig", "int-1"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    start = window_start(tenant)
    moment = [start - timedelta(hours=3)]
    slot.at = moment[0] + timedelta(hours=1)  # planned, not due: only the mirror may touch it
    store.add_slot(slot)
    fake = FakePostiz(respx_mock, {"int-1": "instagram"}, moment[0])
    if crosses:
        crossing_read(monkeypatch, moment, start + timedelta(minutes=1), "content_hash")  # the slot hash before the gate
    report = tick(store, tenant, clock=lambda: moment[0], client=client, mirror=True)
    if not crosses:
        assert report.mirror.synced == 1 and [p["state"] for p in fake.posts.values()] == ["DRAFT"]
        return
    assert fake.calls == [] and fake.posts == {}  # not one request of the mirror: no DRAFT created or updated
    assert report.mirror.synced == 0


@pytest.mark.parametrize("nth", range(2, 9))
def test_window_opening_during_a_read_inside_the_mirror_gate_creates_no_draft(
        respx_mock, store, tenant, slot, client, monkeypatch, nth):
    # Review round 2 (Fable): the read that crosses the window is one INSIDE the gate (its owner check), not one before.
    channel = tenant.channels[0]
    channel.publisher, channel.type, channel.external_id = "postiz", "ig", "int-1"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    start = window_start(tenant)
    moment = [start - timedelta(hours=3)]
    slot.at = moment[0] + timedelta(hours=1)
    store.add_slot(slot)
    fake = FakePostiz(respx_mock, {"int-1": "instagram"}, moment[0])
    calls, opened_at = [], []

    def nth_read(_store):
        calls.append(1)
        if len(calls) == nth:
            opened_at.append(len(fake.calls))  # the requests made so far went out before the window opened
            return True
        return False
    crossing_read(monkeypatch, moment, start + timedelta(minutes=1), "active_publisher", when=nth_read)
    tick(store, tenant, clock=lambda: moment[0], client=client, mirror=True)
    # Whatever owner read the window opens on, no DRAFT is written after it.
    after = fake.calls[opened_at[0]:] if opened_at else []
    assert not [c for c in after if c.method in ("POST", "PUT")], (nth, opened_at, [c.method for c in fake.calls])
