"""Postiz adapter: draft-upsert -> durable mapping -> promote -> reconcile (PLAN F1 T1.9, H07, C02)."""
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest
from typer.testing import CliRunner

from content_factory import cli, scheduler
from content_factory.config import Channel
from content_factory.models import Asset, Kind, Slot, State
from content_factory.publishers.base import (PolicyBlocked, PublishDeferred, PublishRejected, UnknownResult,
                                            UnsupportedOperation)
from content_factory.publishers.postiz import PROVIDERS, DraftMoved, DraftRef, PostizPublisher, fingerprint, minute
from content_factory.scheduler import mirror_drafts, tick
from content_factory.storage import Store
from postiz_fake import FakePostiz

SLOT_MINUTE = "2026-10-25T10:00:00.000Z"


def setup(slot, tenant, *assets, channel_type="ig"):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    channel.type = channel_type
    channel.external_id = "int-1"
    slot.media_ids = [a.id for a in assets]
    return channel


@pytest.fixture
def fake(respx_mock, now):
    # The Postiz clock is later than the slot: a call that rewrites the date would be visible.
    return FakePostiz(respx_mock, {"int-1": "instagram"}, now + timedelta(minutes=7))


def pub(client, **kwargs):
    kwargs.setdefault("gate", lambda: None)
    kwargs.setdefault("checkpoint", lambda result: None)  # explicit: an adapter without a journal refuses to publish
    kwargs.setdefault("link_post", lambda slot, channel, post_id, paths: None)  # isolated publisher tests
    return PostizPublisher(client, "fake-key", "https://postiz.test", **kwargs)


def publish(client, delivery, slot, channel, media=(), **kwargs):
    adapter = pub(client, **kwargs)
    return adapter, adapter.publish(delivery, slot, channel, list(media))


# -- the protocol ------------------------------------------------------------------------------------------

def test_inline_publish_is_draft_update_then_status_promote(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant, photo)
    _, result = publish(client, delivery, slot, channel, [photo])
    assert result.state == State.ACCEPTED
    post_id = delivery.external_ids["post_id"]
    assert [(c.method, c.path) for c in fake.calls] == [
        ("POST", "/upload-from-url"), ("POST", "/posts"), ("POST", "/posts"), ("GET", "/posts"),
        ("PUT", f"/posts/{post_id}/status")]
    draft, update = (c.body for c in fake.requests("POST", "/posts"))
    assert draft["type"] == "draft" and "id" not in draft["posts"][0]["value"][0]
    assert update["type"] == "update" and update["posts"][0]["value"][0]["id"] == post_id
    assert draft["date"] == update["date"] == SLOT_MINUTE
    assert draft["posts"][0]["settings"] == {"__type": "instagram", "post_type": "post"}
    assert draft["posts"][0]["value"][0]["image"] == [{"id": "m1", "path": "https://postiz.test/uploads/m1.jpg"}]
    assert fake.requests("PUT", ".*")[0].body == {"status": "schedule"}
    assert fake.requests("PUT", ".*")[0].request.headers["Authorization"] == "fake-key"
    assert fake.workflows == [post_id] and fake.posts[post_id]["state"] == "QUEUE"
    assert delivery.external_ids["stage"] == "promoted" and delivery.state == State.ACCEPTED


def test_characterisation_a_postiz_request_keeps_its_timeout(fake, client, delivery, slot, tenant, photo):
    publish(client, delivery, slot, setup(slot, tenant, photo), [photo])
    assert fake.calls and all(set(c.request.extensions["timeout"].values()) == {30} for c in fake.calls)


def test_adapter_never_sends_a_workflow_starting_post_type(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter, _ = publish(client, delivery, slot, channel)
    assert set(fake.post_types()) <= {"draft", "update"}
    for kind in ("now", "schedule"):
        with pytest.raises(ValueError, match="before the mapping is durable"):
            adapter._body(kind, SLOT_MINUTE, channel, "x", [], {})
    with pytest.raises(ValueError):
        adapter._body("update", SLOT_MINUTE, channel, "x", [], {})  # update without the id of a draft
    with pytest.raises(ValueError):
        adapter._body("draft", SLOT_MINUTE, channel, "x", [], {}, post_id="p1")


def test_promote_keeps_date_content_and_fingerprint(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant, photo)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [photo], note=lambda ids: None)
    before = dict(fake.posts[ref.post_id])
    assert before["state"] == "DRAFT" and before["publishDate"] == SLOT_MINUTE
    adapter.lookup_draft = lambda s, c: ref
    result = adapter.publish(delivery, slot, channel, [photo])
    after = fake.posts[ref.post_id]
    assert result.state == State.ACCEPTED and after["state"] == "QUEUE"
    # Postiz now is 10:07; type=now would have moved the date there and changed the approved hash.
    assert after["publishDate"] == before["publishDate"] == SLOT_MINUTE
    # The re-sync before promote re-uploads the slot's media (new ids); everything else is byte-identical.
    assert ({k: v for k, v in after.items() if k not in ("state", "image")}
            == {k: v for k, v in before.items() if k not in ("state", "image")})
    assert len(after["image"]) == 1 and after["image"] != before["image"]
    assert fingerprint(after) == fingerprint(before) == ref.fingerprint
    assert ref.fingerprint == delivery.external_ids["fingerprint"]
    # Postiz sanitized the text: the fingerprint is of what Postiz holds, not of the caption we sent.
    assert after["content"] == "<p>Hello</p>"


def test_premirrored_draft_is_promoted_not_recreated(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    adapter.lookup_draft = lambda s, c: ref
    adapter.publish(delivery, slot, channel, [])
    # draft + update from upsert_draft, then publish re-syncs the same post (update) and promotes it: no new post
    assert fake.post_types() == ["draft", "update", "update"]
    assert [c.path for c in fake.requests("PUT", ".*")] == [f"/posts/{ref.post_id}/status"]
    assert delivery.external_ids["post_id"] == ref.post_id and len(fake.posts) == 1


def test_upsert_resyncs_an_existing_draft_in_place(fake, client, slot, tenant):
    channel = setup(slot, tenant)
    adapter = pub(client)
    first = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    slot.caption = "Edited before approval"
    again = adapter.upsert_draft(slot, channel, [], note=lambda ids: None, existing=first)
    assert again.post_id == first.post_id and again.fingerprint != first.fingerprint
    assert fake.post_types() == ["draft", "update", "update"] and len(fake.posts) == 1
    assert fake.posts[first.post_id]["state"] == "DRAFT" and fake.workflows == []


@pytest.mark.parametrize("state", ["QUEUE", "PUBLISHED", "ERROR"])
def test_upsert_never_touches_a_post_that_is_not_a_draft(fake, client, slot, tenant, state):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    fake.edit(ref.post_id, state=state)
    writes = len(fake.requests("POST", "/posts"))
    with pytest.raises(PublishRejected, match="not DRAFT"):
        adapter.upsert_draft(slot, channel, [], note=lambda ids: None, existing=ref)
    assert len(fake.requests("POST", "/posts")) == writes


def test_upsert_refuses_an_id_this_organisation_cannot_see(fake, client, slot, tenant):
    # POST /posts upserts by id without an organisation filter (posts.repository.ts:698): never send a foreign id.
    channel = setup(slot, tenant)
    with pytest.raises(PublishRejected, match="not found"):
        pub(client).upsert_draft(slot, channel, [], note=lambda ids: None,
                                 existing=DraftRef("someone-elses-post", SLOT_MINUTE, "0" * 64))
    assert fake.requests("POST", "/posts") == []


def test_local_upload_keeps_mime(fake, client, delivery, slot, tenant, video, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"fake-video")
    video.source = str(path)
    channel = setup(slot, tenant, video)
    publish(client, delivery, slot, channel, [video])
    upload = fake.requests("POST", "/upload")[0].request
    assert b"Content-Type: video/mp4" in upload.content and b"fake-video" in upload.content


# -- the mapping is durable before the workflow can start --------------------------------------------------

def enable_postiz(tenant, monkeypatch, channel_type="ig"):
    channel = tenant.channels[0]
    channel.publisher, channel.type, channel.external_id = "postiz", channel_type, "int-1"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    return channel


def test_mapping_is_committed_before_the_workflow_starts(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    store.register(tenant)  # tick re-registers the config; hash the plan as the tick will see it
    store.add_slot(slot)
    approved_hash = store.content_hash(slot)
    seen = []

    def at_workflow_start(post):
        with Store(store.path) as other:  # an independent connection sees only committed rows
            row = other.deliveries(tenant.slug)[0]
        seen.append((row.external_ids.get("post_id") == post["id"], row.external_ids.get("stage"), row.state))

    fake.on_workflow_start = at_workflow_start
    # The guard (P1) admits only posts the factory's journal maps to a delivery.
    def guard(post):
        return any(d.external_ids.get("post_id") == post["id"] for d in store.deliveries(tenant.slug))
    fake.guard = guard
    assert tick(store, tenant, clock=lambda: now, client=client).accepted == 1
    assert seen == [(True, "promoting", State.SUBMITTING)]
    assert store.content_hash(store.get_slot(tenant.slug, slot.id)) == approved_hash  # promote never edits the plan
    post_id = store.deliveries(tenant.slug)[0].external_ids["post_id"]
    fake.run_workflow(post_id)
    assert fake.guard_denials == []
    tick(store, tenant, clock=lambda: now, client=client)
    assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED


@pytest.mark.parametrize("fails_on", [{"post_id": None}, {"stage": "promoting"}])
def test_failed_journal_write_stops_before_promote(fake, client, delivery, slot, tenant, fails_on):
    channel = setup(slot, tenant)
    (key, value), = fails_on.items()

    def checkpoint(result):  # fail while journaling the draft id or the promotion stage
        if key in result.external_ids and value in (None, result.external_ids[key]):
            raise OSError("disk full")

    adapter = pub(client, checkpoint=checkpoint)
    with pytest.raises(OSError):
        adapter.publish(delivery, slot, channel, [])
    assert fake.requests("PUT", ".*") == [] and fake.workflows == []
    assert all(p["state"] == "DRAFT" for p in fake.posts.values())


def test_publish_needs_policy_mapping(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    with pytest.raises(PolicyBlocked, match="durable policy mapping"):
        pub(client, link_post=None).publish(delivery, slot, channel, [])
    assert fake.calls == []


# -- refusals before promote are proven non-effects --------------------------------------------------------

def failed_without_promote(fake, result, text):
    assert result.state == State.FAILED and text in result.error
    assert fake.requests("PUT", ".*") == [] and fake.workflows == []
    assert all(p["state"] == "DRAFT" for p in fake.posts.values())


def test_server_validation_runs_before_promote(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    slot.caption = "x" * 2000  # a DRAFT create skips the length check; the state-neutral update does not
    _, result = publish(client, delivery, slot, channel)
    failed_without_promote(fake, result, "HTTP 400")
    assert fake.post_types() == ["draft", "update"]


def test_unknown_integration_is_rejected_by_the_server(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    channel.external_id = "someone-elses-integration"
    _, result = publish(client, delivery, slot, channel)
    failed_without_promote(fake, result, "HTTP 400")
    assert fake.posts == {}


def test_integration_of_another_provider_is_refused(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    fake.integrations["int-1"] = "facebook"
    _, result = publish(client, delivery, slot, channel)
    failed_without_promote(fake, result, "expects 'instagram'")


@pytest.mark.parametrize("edit,text", [
    ({"content": "<p>edited in the UI</p>"}, "changed after it was recorded"),
    ({"settings": json.dumps({"__type": "instagram", "post_type": "story"})}, "changed after it was recorded"),
    ({"publishDate": "2026-10-25T10:30:00.000Z"}, "differs from the slot time"),
])
def test_tampered_mirror_is_not_promoted(fake, client, delivery, slot, tenant, edit, text):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    fake.edit(ref.post_id, **edit)
    adapter.lookup_draft = lambda s, c: ref
    result = adapter.publish(delivery, slot, channel, [])
    assert result.state == State.FAILED and text in result.error
    assert fake.requests("PUT", ".*") == [] and fake.workflows == []


def test_missing_mirror_is_recreated_and_promoted(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter = pub(client)
    adapter.lookup_draft = lambda s, c: DraftRef("gone", SLOT_MINUTE, "0" * 64)
    result = adapter.publish(delivery, slot, channel, [])
    post_id, = fake.posts
    assert result.state == State.ACCEPTED and delivery.external_ids["post_id"] == post_id
    assert fake.post_types() == ["draft", "update"] and fake.workflows == [post_id]


# -- a mirrored draft is rewritten from the plan before promote (cross-family review of T1.9) --------------

def test_stale_mirror_is_resynced_to_the_approved_caption(fake, store, tenant, slot, now, client, monkeypatch, approver):
    channel = enable_postiz(tenant, monkeypatch)
    tenant.approval.mode = "manual"
    store.register(tenant)
    slot.caption = "Old, never approved caption"
    store.add_slot(slot)
    mirror = pub(client).upsert_draft(slot, channel, [], note=lambda ids: None)
    store.revise(tenant.slug, slot.id, caption="Only this new caption was approved", at=now)
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)

    def factory(c, http, gate, checkpoint):
        adapter = PostizPublisher(http, "fake-key", "https://postiz.test", gate=gate, checkpoint=checkpoint)
        adapter.lookup_draft = lambda s, ch: mirror
        return adapter

    assert tick(store, tenant, clock=lambda: now, client=client, factory=factory).accepted == 1
    # The gate approved the new caption; the PUT must start a workflow for exactly that text.
    assert fake.posts[mirror.post_id]["content"] == "<p>Only this new caption was approved</p>"
    assert fake.workflows == [mirror.post_id] and len(fake.posts) == 1


def test_mirror_media_is_rewritten_from_the_slot_before_promote(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant, photo)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [photo], note=lambda ids: None)
    # GET /posts does not return media (posts.repository.ts), so the fingerprint cannot see this swap.
    fake.edit(ref.post_id, image=[{"id": "unapproved", "path": "https://media.test/other.jpg"}])
    adapter.lookup_draft = lambda s, c: ref
    assert adapter.publish(delivery, slot, channel, [photo]).state == State.ACCEPTED
    images = fake.posts[ref.post_id]["image"]
    assert len(images) == 1 and images[0]["id"] != "unapproved" and images[0]["path"].startswith("https://postiz.test/")


def test_media_added_to_the_slot_after_mirroring_reaches_the_draft(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    slot.media_ids = [photo.id]
    adapter.lookup_draft = lambda s, c: ref
    assert adapter.publish(delivery, slot, channel, [photo]).state == State.ACCEPTED
    assert len(fake.posts[ref.post_id]["image"]) == 1


@pytest.mark.parametrize("state", ["QUEUE", "PUBLISHED", "ERROR"])
def test_mirror_already_moved_out_of_draft_is_unknown_and_its_id_is_journaled(fake, client, delivery, slot, tenant, state):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    fake.edit(ref.post_id, state=state, releaseId="already-live")
    adapter.lookup_draft = lambda s, c: ref
    writes = len(fake.requests("POST", "/posts"))
    with pytest.raises(UnknownResult, match=state):  # another route may have a public effect: never "failed"
        adapter.publish(delivery, slot, channel, [])
    assert delivery.external_ids["post_id"] == ref.post_id and delivery.external_ids["stage"] == "draft"
    assert fake.requests("PUT", ".*") == [] and len(fake.requests("POST", "/posts")) == writes


def test_published_mirror_is_reconciled_with_its_release(fake, store, tenant, slot, now, client, monkeypatch):
    channel = enable_postiz(tenant, monkeypatch)
    store.add_slot(slot)
    mirror = pub(client).upsert_draft(slot, channel, [], note=lambda ids: None)
    fake.edit(mirror.post_id, state="PUBLISHED", releaseId="already-live", releaseURL="https://social.test/x")

    def factory(c, http, gate, checkpoint):
        adapter = PostizPublisher(http, "fake-key", "https://postiz.test", gate=gate, checkpoint=checkpoint)
        adapter.lookup_draft = lambda s, ch: mirror
        return adapter

    assert tick(store, tenant, clock=lambda: now, client=client, factory=factory).unknown == 1
    found = store.deliveries(tenant.slug)[0]
    assert found.state == State.UNKNOWN and found.external_ids["post_id"] == mirror.post_id
    tick(store, tenant, clock=lambda: now, client=client, factory=factory)  # reconcile reads the post
    final = store.deliveries(tenant.slug)[0]
    assert final.state == State.PUBLISHED
    assert [part.external_id for part in store.parts(tenant.slug, final.id)] == ["already-live"]
    assert fake.requests("PUT", ".*") == []


def test_draft_moved_is_a_refusal_when_mirroring_standalone(fake, client, slot, tenant):
    channel = setup(slot, tenant)
    adapter = pub(client)
    ref = adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    fake.edit(ref.post_id, state="QUEUE")
    with pytest.raises(DraftMoved) as caught:
        adapter.upsert_draft(slot, channel, [], note=lambda ids: None, existing=ref)
    assert isinstance(caught.value, PublishRejected) and caught.value.state == "QUEUE"


@pytest.mark.parametrize("case", ["foreign_tenant", "reordered", "extra", "foreign_channel"])
def test_upsert_checks_slot_channel_and_media_before_any_request(fake, client, slot, tenant, photo, case):
    channel = setup(slot, tenant, photo)
    media = [photo]
    if case == "foreign_tenant":
        media = [photo.model_copy(update={"tenant_slug": "other-tenant"})]
    elif case == "reordered":
        second = photo.model_copy(update={"id": "second"})
        slot.media_ids = [photo.id, second.id]
        media = [second, photo]
    elif case == "extra":
        media = [photo, photo.model_copy(update={"id": "second"})]
    else:
        slot.channel_ids = ["another-channel"]
    with pytest.raises(PublishRejected, match="context mismatch"):
        pub(client).upsert_draft(slot, channel, media, note=lambda ids: None)
    assert fake.calls == []


def test_publish_without_a_journal_checkpoint_is_refused(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter = PostizPublisher(client, "fake-key", "https://postiz.test", gate=lambda: None)
    with pytest.raises(PolicyBlocked, match="journal"):
        adapter.publish(delivery, slot, channel, [])
    assert fake.calls == [] and fake.workflows == []


def test_window_opening_between_draft_and_promote_stops_the_promote(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)

    def gate():  # the shabbat window begins after the draft was verified, before the PUT
        if fake.requests("GET", "/posts"):
            raise PolicyBlocked("shabbat window opened")

    _, result = publish(client, delivery, slot, channel, gate=gate)
    failed_without_promote(fake, result, "shabbat window opened")
    assert fake.post_types() == ["draft", "update"]


def test_gate_blocking_from_the_start_sends_nothing(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)

    def gate():
        raise PolicyBlocked("shabbat window")

    _, result = publish(client, delivery, slot, channel, gate=gate)
    assert result.state == State.FAILED and fake.calls == []


def test_gate_evaluation_error_is_a_denial(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)

    def gate():
        raise RuntimeError("shabbat evaluation crashed")

    adapter = pub(client, gate=gate)
    with pytest.raises(RuntimeError):  # never swallowed into an allow
        adapter.publish(delivery, slot, channel, [])
    assert fake.calls == []


def test_writes_without_a_gate_are_refused(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter = PostizPublisher(client, "fake-key", "https://postiz.test")
    with pytest.raises(PolicyBlocked, match="gate"):
        adapter.publish(delivery, slot, channel, [])
    with pytest.raises(PolicyBlocked, match="gate"):
        adapter.upsert_draft(slot, channel, [], note=lambda ids: None)
    assert fake.calls == []


@pytest.mark.parametrize("stage", ["promoting", "promoted"])
def test_a_delivery_that_requested_promote_is_never_promoted_again(fake, client, delivery, slot, tenant, stage):
    channel = setup(slot, tenant)
    delivery.external_ids = {"post_id": "p1", "stage": stage}
    with pytest.raises(PublishRejected, match="never resend"):
        pub(client).publish(delivery, slot, channel, [])
    assert fake.calls == []


def test_rate_budget_is_reserved_before_any_request(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant, photo)
    order = []
    adapter = pub(client)
    adapter.reserve_post = lambda: order.append(len(fake.calls))
    adapter.publish(delivery, slot, channel, [photo])
    assert order == [0]


# -- the promote call: only a lost or garbled reply is unknown ---------------------------------------------

def test_promote_rate_limit_is_deferrable_and_publishes_nothing(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    fake.fail("PUT", "/status", response=httpx.Response(429, headers={"Retry-After": "45"}, json={}))
    with pytest.raises(PublishDeferred):
        pub(client).publish(delivery, slot, channel, [])
    assert fake.workflows == [] and all(p["state"] == "DRAFT" for p in fake.posts.values())


def test_promote_definitive_rejection_is_failed(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    fake.fail("PUT", "/status", response=httpx.Response(400, json={"msg": "Post not found"}))
    _, result = publish(client, delivery, slot, channel)
    assert result.state == State.FAILED and fake.workflows == []


@pytest.mark.parametrize("kind", ["timeout_before", "timeout_after", "5xx_after", "garbage_body"])
def test_promote_with_lost_or_garbled_reply_is_unknown(fake, client, delivery, slot, tenant, kind):
    channel = setup(slot, tenant)
    if kind == "timeout_before":
        fake.fail("PUT", "/status", exc=httpx.ReadTimeout("lost"))
    elif kind == "timeout_after":
        fake.fail("PUT", "/status", exc=httpx.ReadTimeout("lost"), after_effect=True)
    elif kind == "5xx_after":
        fake.fail("PUT", "/status", response=httpx.Response(502, json={}), after_effect=True)
    else:
        fake.fail("PUT", "/status", response=httpx.Response(200, json={"id": "other", "state": "QUEUE"}),
                  after_effect=True)
    with pytest.raises(UnknownResult):
        pub(client).publish(delivery, slot, channel, [])
    assert delivery.external_ids["stage"] == "promoting"  # journaled before the call, so recovery can tell


def test_lost_promote_reply_is_reconciled_by_reading_and_never_resent(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    store.add_slot(slot)
    fake.fail("PUT", "/status", response=httpx.Response(502, json={}), after_effect=True)
    assert tick(store, tenant, clock=lambda: now, client=client).unknown == 1
    for _ in range(2):  # the next tick reads Postiz and finds the QUEUE post the lost reply left behind
        tick(store, tenant, clock=lambda: now, client=client)
    delivery = store.deliveries(tenant.slug)[0]
    assert delivery.state == State.ACCEPTED and len(fake.requests("PUT", ".*")) == 1
    fake.run_workflow(delivery.external_ids["post_id"])
    tick(store, tenant, clock=lambda: now, client=client)
    assert store.deliveries(tenant.slug)[0].state == State.PUBLISHED
    assert len(fake.requests("PUT", ".*")) == 1 and fake.post_types() == ["draft", "update"]


# -- ERROR without an explicit guard deny is unknown -------------------------------------------------------

def promoted(fake, client, delivery, slot, tenant, **kwargs):
    channel = setup(slot, tenant)
    adapter, result = publish(client, delivery, slot, channel, **kwargs)
    assert result.state == State.ACCEPTED
    return adapter, delivery.external_ids["post_id"]


def test_error_without_guard_deny_is_unknown(fake, client, delivery, slot, tenant):
    adapter, post_id = promoted(fake, client, delivery, slot, tenant)
    fake.run_workflow(post_id, "error")  # markUnconfirmed: sent, not confirmed
    result = adapter.reconcile(delivery)
    assert result.state == State.UNKNOWN and "without an explicit guard deny" in result.error


def test_guard_denial_that_the_journal_cannot_prove_is_unknown(fake, client, delivery, slot, tenant):
    adapter, post_id = promoted(fake, client, delivery, slot, tenant)
    fake.guard = lambda post: False  # e.g. the factory was unreachable: Postiz denied, no Attempt row exists
    fake.run_workflow(post_id)
    assert fake.guard_denials == [post_id]
    assert adapter.reconcile(delivery).state == State.UNKNOWN


def test_error_with_a_proven_guard_deny_is_failed(fake, client, delivery, slot, tenant):
    adapter, post_id = promoted(fake, client, delivery, slot, tenant)
    fake.guard = lambda post: False
    fake.run_workflow(post_id)
    adapter.guard_denied = lambda pid: pid in fake.guard_denials  # stand-in for the Attempt journal (T1.5)
    result = adapter.reconcile(delivery)
    assert result.state == State.FAILED and "guard denied" in result.error


@pytest.mark.parametrize("denied", [False, True])
def test_error_after_the_post_went_live_is_unknown_and_keeps_the_id(fake, client, delivery, slot, tenant, denied):
    adapter, post_id = promoted(fake, client, delivery, slot, tenant)
    fake.run_workflow(post_id, "error_live")
    adapter.guard_denied = lambda pid: denied
    result = adapter.reconcile(delivery)
    assert result.state == State.UNKNOWN and result.external_ids == {"release_id": f"rel-{post_id}"}
    assert result.parts[0].external_id == f"rel-{post_id}"


def test_error_is_never_retried_by_the_scheduler(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).accepted == 1
    fake.run_workflow(store.deliveries(tenant.slug)[0].external_ids["post_id"], "error")
    writes = len(fake.requests("POST", "/posts")) + len(fake.requests("PUT", ".*"))
    for _ in range(3):
        tick(store, tenant, clock=lambda: now + timedelta(hours=1), client=client)
    delivery = store.deliveries(tenant.slug)[0]
    assert delivery.state == State.UNKNOWN and delivery.attempts == 1
    assert len(fake.requests("POST", "/posts")) + len(fake.requests("PUT", ".*")) == writes


# -- reconcile --------------------------------------------------------------------------------------------

def mirrored(fake, post_id, state, date=SLOT_MINUTE, **extra):
    fake.posts[post_id] = {"id": post_id, "state": state, "publishDate": date, "content": "<p>x</p>", "settings": "{}",
                           "integration": {"id": "int-1", "providerIdentifier": "instagram"}, "releaseId": None,
                           "releaseURL": None, "error": None, **extra}


def test_reconcile_published_with_release(fake, client, delivery):
    mirrored(fake, "p1", "PUBLISHED", releaseId="social1", releaseURL="https://social.test/1")
    delivery.external_ids = {"post_id": "p1", "publish_date": SLOT_MINUTE, "stage": "promoted"}
    result = pub(client).reconcile(delivery)
    assert result.state == State.PUBLISHED and result.parts[0].external_id == "social1"
    assert result.external_ids == {"release_id": "social1"}


def test_reconcile_looks_around_the_draft_date_not_the_creation_time(fake, client, delivery, now):
    mirrored(fake, "p1", "QUEUE", date="2026-11-20T10:00:00.000Z")
    delivery.created_at = now
    delivery.external_ids = {"post_id": "p1", "publish_date": "2026-11-20T10:00:00.000Z", "stage": "promoted"}
    assert pub(client).reconcile(delivery).state == State.ACCEPTED
    assert fake.calls[0].params["startDate"].startswith("2026-11-19")


@pytest.mark.parametrize("stage,remote,expected", [
    ("draft", "DRAFT", State.FAILED),        # promote was never requested: nothing public can exist
    ("verified", "DRAFT", State.FAILED),
    ("promoting", "DRAFT", State.UNKNOWN),   # the PUT may have been sent and not applied yet
    ("promoted", "DRAFT", State.UNKNOWN),
    (None, "DRAFT", State.UNKNOWN),
    ("draft", "QUEUE", State.UNKNOWN),       # queued by another route (UI), not by our promote
    ("verified", "QUEUE", State.UNKNOWN),
    ("promoting", "QUEUE", State.ACCEPTED),  # our promote took effect
    ("promoted", "QUEUE", State.ACCEPTED),
    (None, "QUEUE", State.ACCEPTED),         # delivery made before the draft protocol
    ("promoted", "PENDING", State.ACCEPTED),
    ("promoted", "future-state", State.UNKNOWN),
])
def test_reconcile_uses_the_journal_stage(fake, client, delivery, stage, remote, expected):
    mirrored(fake, "p1", remote)
    delivery.external_ids = {"post_id": "p1", "publish_date": SLOT_MINUTE, **({"stage": stage} if stage else {})}
    assert pub(client).reconcile(delivery).state == expected


@pytest.mark.parametrize("posts", [[], [{"id": "p1", "state": "PUBLISHED"}]])
def test_missing_release_is_unknown(respx_mock, client, delivery, posts):
    delivery.external_ids = {"post_id": "p1"}
    respx_mock.get("https://postiz.test/api/public/v1/posts").respond(200, json={"posts": posts})
    assert pub(client).reconcile(delivery).state == State.UNKNOWN


def test_lost_post_id_does_not_query_or_resend(fake, client, delivery):
    assert pub(client).reconcile(delivery).state == State.UNKNOWN
    assert fake.calls == []


# -- create failures before the mapping exists -------------------------------------------------------------

@pytest.mark.parametrize("failure", ["timeout", "error", "malformed"])
def test_create_failures(fake, client, delivery, slot, tenant, failure):
    channel = setup(slot, tenant)
    if failure == "timeout":
        fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"))
    elif failure == "error":
        fake.fail("POST", "/posts", response=httpx.Response(422, json={"error": "invalid"}))
    else:
        fake.fail("POST", "/posts", response=httpx.Response(200, json={"id": "wrong-shape"}))
    adapter = pub(client)
    if failure == "error":
        result = adapter.publish(delivery, slot, channel, [])
        assert result.state == State.FAILED
    else:
        with pytest.raises(UnknownResult):
            adapter.publish(delivery, slot, channel, [])
    assert fake.workflows == [] and fake.requests("PUT", ".*") == []


def test_delete_is_explicitly_unsupported(client, delivery):
    adapter = pub(client)
    with pytest.raises(UnsupportedOperation, match="cannot delete"):
        adapter.delete(adapter.part(delivery, "post", "social1"))


@pytest.mark.parametrize("channel_type,kind,settings", [
    ("fb_page", "reel", {}), ("yt", "post", {}), ("tiktok", "post", {"content_posting_method": "UPLOAD"}),
])
def test_provider_settings_fail_fast(fake, client, delivery, slot, tenant, channel_type, kind, settings):
    channel = setup(slot, tenant, channel_type=channel_type)
    channel.settings = settings
    slot.kind = kind
    with pytest.raises(PublishRejected):
        pub(client).publish(delivery, slot, channel, [])
    assert fake.calls == []


# -- Google Business Profile -------------------------------------------------------------------------------

def test_gmb_is_a_postiz_provider_and_a_channel_type():
    assert PROVIDERS["gmb"] == "gmb"
    channel = Channel.model_validate({"id": "gbp", "type": "gmb", "publisher": "postiz", "external_id": "int-gbp",
                                      "secret_ref": "KEY", "capabilities": ["post"], "active_publisher": "factory"})
    assert channel.type == "gmb"


def test_gmb_publishes_one_photo_through_the_same_protocol(fake, client, delivery, slot, tenant, photo):
    channel = setup(slot, tenant, photo, channel_type="gmb")
    channel.settings = {"topicType": "STANDARD", "callToActionType": "LEARN_MORE", "callToActionUrl": "https://wwg.test"}
    fake.integrations["int-1"] = "gmb"
    _, result = publish(client, delivery, slot, channel, [photo])
    assert result.state == State.ACCEPTED and fake.post_types() == ["draft", "update"]
    assert fake.requests("POST", "/posts")[0].body["posts"][0]["settings"] == {
        "__type": "gmb", "topicType": "STANDARD", "callToActionType": "LEARN_MORE", "callToActionUrl": "https://wwg.test"}


@pytest.mark.parametrize("case", ["two_images", "video", "story", "reel", "event_without_title"])
def test_gmb_rules_fail_fast(fake, client, delivery, slot, tenant, photo, video, case):
    media = {"two_images": [photo, photo.model_copy(update={"id": "second"})], "video": [video]}.get(case, [])
    channel = setup(slot, tenant, *media, channel_type="gmb")
    if case in ("story", "reel"):
        slot.kind = Kind(case)
    if case == "event_without_title":
        channel.settings = {"topicType": "EVENT"}
    with pytest.raises(PublishRejected):
        pub(client).publish(delivery, slot, channel, media)
    assert fake.calls == []


def test_minute_is_utc_minute_precision(now):
    assert minute(now.replace(second=45, microsecond=999)) == SLOT_MINUTE
    assert minute(now.astimezone(timezone(timedelta(hours=3)))) == SLOT_MINUTE


def test_scheduler_mirrors_a_planned_slot_then_promotes_the_same_post(
    fake, store, tenant, slot, now, tmp_path, client, monkeypatch, approver,
):
    enable_postiz(tenant, monkeypatch)
    tenant.approval.mode = "manual"
    path = tmp_path / "intake.jpg"
    path.write_bytes(b"photo from the bot")
    asset = Asset(tenant_slug=tenant.slug, source=str(path), kind="photo")
    store.add_asset(asset)
    slot.media_ids = [asset.id]
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    tick(store, tenant, clock=lambda: now, client=client, mirror=True)
    post_id, = fake.posts
    assert fake.posts[post_id]["state"] == "DRAFT"
    assert fake.posts[post_id]["publishDate"] == minute(slot.at)
    assert json.loads(fake.posts[post_id]["settings"])["__factory"] == {
        "tenant_slug": tenant.slug, "slot_id": slot.id, "channel_id": slot.channel_ids[0],
    }
    assert len(fake.posts[post_id]["image"]) == 1
    upload, = fake.requests("POST", "/upload")
    assert b"photo from the bot" in upload.request.content
    assert fake.workflows == [] and store.deliveries(tenant.slug) == []

    calls = len(fake.calls)
    tick(store, tenant, clock=lambda: slot.at, client=client)
    assert len(fake.calls) == calls
    assert store.deliveries(tenant.slug) == []
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    assert tick(store, tenant, clock=lambda: slot.at, client=client).accepted == 1
    assert fake.workflows == [post_id]
    assert list(fake.posts) == [post_id]
    assert "__factory" not in json.loads(fake.posts[post_id]["settings"])


def test_mirror_updates_then_deletes_the_same_draft(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    def sync(minutes=0):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync().synced == 1
    post_id, = fake.posts
    moved = now + timedelta(days=3)
    store.revise(tenant.slug, slot.id, caption="Updated caption", at=moved)
    assert sync(3).synced == 1
    assert list(fake.posts) == [post_id]
    assert fake.posts[post_id]["content"] == "<p>Updated caption</p>"
    assert fake.posts[post_id]["publishDate"] == minute(moved)
    assert fake.posts[post_id]["state"] == "DRAFT"
    assert sync(3).synced == 0

    store.cancel(tenant.slug, slot.id)
    # The next pass can confirm an earlier delete whose reply was lost.
    fake.fail("DELETE", f"/posts/{post_id}", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert sync(6).failed == 1
    assert fake.posts == {}
    assert sync(9).removed == 1
    assert sync(9).removed == 0
    assert len(fake.requests("DELETE", ".*")) == 1
    assert fake.workflows == [] and store.deliveries(tenant.slug) == []


def test_mirror_never_recreates_a_draft_after_a_lost_create_reply(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    result = mirror_drafts(store, tenant, clock=lambda: now, client=client)
    assert result.failed == 1 and result.synced == 0
    post_id, = fake.posts
    result = mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client)
    assert result.synced == 1 and list(fake.posts) == [post_id]
    assert fake.post_types().count("draft") == 1
    assert fake.workflows == [] and store.deliveries(tenant.slug) == []


def test_mirror_recovers_when_draft_read_fails_after_write(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("GET", "/posts", response=httpx.Response(503))
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).synced == 1
    assert fake.post_types().count("draft") == 1 and list(fake.posts) == [post_id]
    assert fake.workflows == [] and store.deliveries(tenant.slug) == []


def test_cancel_removes_a_draft_moved_by_an_update_whose_reply_was_lost(
    fake, store, tenant, slot, now, client, monkeypatch,
):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).synced == 1
    post_id, = fake.posts
    moved = now + timedelta(days=3)
    store.revise(tenant.slug, slot.id, caption="Moved draft", at=moved)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert sync(3).failed == 1
    assert fake.posts[post_id]["publishDate"] == minute(moved)
    store.cancel(tenant.slug, slot.id)
    assert sync(6).removed == 1
    assert fake.posts == {} and fake.workflows == [] and store.deliveries(tenant.slug) == []


def draft_row(store, slot):
    return store.db.execute("SELECT * FROM postiz_draft WHERE tenant_slug=? AND slot_id=?",
                            (slot.tenant_slug, slot.id)).fetchone()


@pytest.mark.parametrize("refusal", ["gate", 400, 429])
def test_refused_mirror_update_keeps_the_fingerprint_check(fake, store, tenant, slot, now, client, monkeypatch,
                                                          refusal):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(days=14)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    store.revise(tenant.slug, slot.id, caption="Revised", at=slot.at + timedelta(hours=1))

    def clock():
        if refusal == "gate" and draft_row(store, slot)["pending_date"]:
            return now + timedelta(days=6)  # Saturday at the last gate, before the update goes out.
        return now + timedelta(minutes=3)

    if refusal != "gate":
        fake.fail("POST", "/posts", response=httpx.Response(refusal))
    result = mirror_drafts(store, tenant, clock=clock, client=client)
    assert (result.failed if refusal == 400 else result.deferred) == 1
    assert draft_row(store, slot)["pending_date"] is None
    fake.edit(post_id, content="External edit")
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(days=7), client=client).failed == 1
    assert fake.posts[post_id]["content"] == "External edit"


def test_refusal_after_an_uncertain_update_still_protects_manual_edits(fake, store, tenant, slot, now, client,
                                                                      monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).synced == 1
    post_id, = fake.posts
    store.revise(tenant.slug, slot.id, caption="Revised", at=slot.at)
    for when, status in [(2, 500), (4, 400)]:
        fake.fail("POST", "/posts", response=httpx.Response(status))
        assert sync(when).failed == 1
    fake.edit(post_id, content="External edit")
    assert sync(40).failed == 1
    assert fake.posts[post_id]["content"] == "External edit"


@pytest.mark.parametrize("edited", [False, True])
def test_lost_mirror_move_allows_only_the_date_change(fake, store, tenant, slot, now, client, monkeypatch, edited):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    moved = store.revise(tenant.slug, slot.id, caption=None, at=slot.at + timedelta(days=3))
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).failed == 1
    assert fake.posts[post_id]["publishDate"] == minute(moved.at)
    if edited:
        fake.edit(post_id, content="External edit")
    report = mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=4), client=client)
    if edited:
        assert report.failed == 1 and fake.posts[post_id]["content"] == "External edit"
    else:
        assert report.synced == 1 and draft_row(store, slot)["pending_date"] is None


@pytest.mark.parametrize("lost_create", [False, True])
def test_first_mirror_read_protects_the_draft_while_waiting_for_budget(
    fake, store, tenant, slot, now, client, monkeypatch, lost_create,
):
    enable_postiz(tenant, monkeypatch)
    monkeypatch.setenv("CF_POSTIZ_API_LIMIT", "10")  # one write per six minutes
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    if lost_create:
        fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    else:
        fake.fail("GET", "/posts", response=httpx.Response(503))
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).deferred == 1
    fake.edit(post_id, content="External edit")
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=7), client=client).failed == 1
    assert fake.post_types() == ["draft"] and fake.posts[post_id]["content"] == "External edit"


@pytest.mark.parametrize("lost_create", [False, True])
@pytest.mark.parametrize("caption,edited", [
    ("Hello", "External edit"),
    ("Donate today", '<p>Donate <a href="https://link.test">today</a></p>'),
    ("Now here", "<p>Nowhere</p>"),
])
def test_editor_change_before_the_first_mirror_read_is_preserved_until_due(
    fake, store, tenant, slot, now, client, monkeypatch, lost_create, caption, edited,
):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    slot.caption = caption
    store.add_slot(slot)
    if lost_create:
        fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    else:
        fake.fail("GET", "/posts", response=httpx.Response(503))
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    fake.edit(post_id, content=edited)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).failed == 1
    assert fake.post_types() == ["draft"] and fake.posts[post_id]["content"] == edited
    assert draft_row(store, slot)["post_id"] == post_id and not fake.workflows

    due = slot.at
    report = tick(store, tenant, clock=lambda: due, decision_clock=lambda: due, client=client)
    assert report.accepted == 1 and len(fake.workflows) == 1
    assert fake.post_types() == ["draft", "update"] and fake.posts[post_id]["content"] == f"<p>{slot.caption}</p>"


def test_old_mirror_cannot_adopt_matching_current_text_without_sent_evidence(fake, store, tenant, slot, now,
                                                                            client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    with store.db:
        store.db.execute("UPDATE postiz_draft SET fingerprint=NULL WHERE slot_id=?", (slot.id,))
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).failed == 1
    assert draft_row(store, slot)["post_id"] == post_id and draft_row(store, slot)["fingerprint"] is None
    assert fake.post_types() == ["draft"]


def test_lost_create_compares_the_sent_caption_after_the_plan_changes(fake, store, tenant, slot, now,
                                                                 client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    store.revise(tenant.slug, slot.id, caption="Revised plan", at=slot.at)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).synced == 1
    assert fake.post_types() == ["draft", "update"] and fake.posts[post_id]["content"] == "<p>Revised plan</p>"


@pytest.mark.parametrize("move", [False, True])
def test_lost_reply_to_our_own_update_does_not_stop_the_mirror(fake, store, tenant, slot, now, client, monkeypatch,
                                                               move):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=5)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    store.revise(tenant.slug, slot.id, caption=None if move else "New factory text & more",
                 at=slot.at + timedelta(hours=1) if move else slot.at)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=5), client=client).failed == 1
    fake.fail("POST", "/posts", response=httpx.Response(503))  # a second fault must not orphan the evidence
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=30), client=client).failed == 1
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(hours=2), client=client).synced == 1
    fake.edit(post_id, content="External edit")
    store.revise(tenant.slug, slot.id, caption="Third text", at=store.get_slot(tenant.slug, slot.id).at)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(hours=4), client=client).failed == 1
    assert fake.posts[post_id]["content"] == "External edit"


def test_own_lost_update_is_recognised_for_a_suffixed_integration(respx_mock, store, tenant, slot, now, client,
                                                                  monkeypatch):
    fake = FakePostiz(respx_mock, {"int-1": "instagram-standalone"}, now)
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=5)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    store.revise(tenant.slug, slot.id, caption="New factory text", at=slot.at)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=5), client=client).failed == 1
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=30), client=client).synced == 1


def test_due_slot_publishes_the_plan_after_a_lost_update_and_an_edit(fake, store, tenant, slot, now, client,
                                                                     monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    store.revise(tenant.slug, slot.id, caption="Approved plan text", at=slot.at)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=5), client=client).failed == 1
    fake.edit(post_id, content="External edit")
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(hours=1), client=client).failed == 1
    due = slot.at
    report = tick(store, tenant, clock=lambda: due, decision_clock=lambda: due, client=client)
    assert report.failed == 0 and "Approved plan text" in fake.posts[post_id]["content"]
    assert fake.workflows == [post_id]


def test_refused_first_mirror_update_protects_the_new_draft(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.max_length = 1  # create succeeds, update is refused
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    fake.edit(post_id, content="External edit")
    fake.max_length = 1500
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=18), client=client).failed == 1
    assert fake.posts[post_id]["content"] == "External edit"


@pytest.mark.parametrize("fault", [{"response": httpx.Response(503)}, {"exc": httpx.ConnectError("refused")}])
def test_mirror_fence_clears_only_after_search_and_due_publish_can_create_inline(
    fake, store, tenant, slot, now, client, monkeypatch, fault,
):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", **fault)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    assert draft_row(store, slot)["post_id"] is None
    fake.fail("GET", "/posts", response=httpx.Response(503))
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).failed == 1
    assert draft_row(store, slot)["post_id"] is None

    calls = len(fake.calls)
    assert tick(store, tenant, clock=lambda: slot.at, client=client).deferred == 1
    assert len(fake.calls) == calls and store.deliveries(tenant.slug) == []
    event = store.db.execute("SELECT details FROM event_log WHERE tenant_slug=? AND slot_id=? AND event=?",
                             (tenant.slug, slot.id, "postiz_draft_fence_deferred")).fetchone()
    assert json.loads(event["details"]) == {"channel_id": slot.channel_ids[0],
                                           "reason": "Postiz draft fence awaits mirror recovery"}
    recovered = tick(store, tenant, clock=lambda: slot.at, client=client, mirror=True)
    assert recovered.deferred == recovered.mirror.deferred == 1
    assert draft_row(store, slot) is None
    assert fake.post_types() == ["draft"] and fake.workflows == []

    report = tick(store, tenant, clock=lambda: slot.at + timedelta(minutes=3), client=client)
    assert report.accepted == 1 and len(fake.workflows) == 1
    assert draft_row(store, slot) is None  # the inline publish did not create a mirror record


def test_clearing_draft_fence_keeps_the_create_backoff(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", response=httpx.Response(500), times=2)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).failed == 1
    assert sync(2).deferred == 1 and draft_row(store, slot) is None
    assert sync(4).failed == 1
    assert sync(6).deferred == 1 and draft_row(store, slot) is None  # The search still runs promptly.
    calls = len(fake.calls)
    assert sync(8).deferred == 1 and len(fake.calls) == calls  # Only the next write waits four minutes.
    assert sync(10).synced == 1
    assert store.db.execute("SELECT write_failures FROM postiz_mirror_work").fetchone()[0] == 0


def test_duplicate_factory_labels_leave_the_fence_paused(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    original, = fake.posts.values()
    fake.posts["duplicate"] = {**original, "id": "duplicate"}
    messages = []
    report = tick(store, tenant, clock=lambda: slot.at, client=client, mirror=True, emit=messages.append)
    assert report.deferred == report.mirror.failed == 1
    assert any("multiple Postiz posts" in msg for msg in messages)
    assert draft_row(store, slot)["post_id"] is None
    assert store.deliveries(tenant.slug) == [] and fake.workflows == []
    assert fake.post_types() == ["draft"]


def test_publish_rewrite_then_verify_rate_limit_retries_same_mirror(
    fake, store, tenant, slot, now, client, monkeypatch, approver,
):
    enable_postiz(tenant, monkeypatch)
    tenant.approval.mode = "manual"
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    old_digest = draft_row(store, slot)["fingerprint"]
    slot = store.revise(tenant.slug, slot.id, caption="Approved after mirror was written",
                        at=slot.at + timedelta(minutes=10))
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    route = fake._route

    def rate_limit_check(method, path, body):
        response = route(method, path, body)
        if method == "POST" and path == "/posts" and body["type"] == "update":
            fake.fail("GET", "/posts", response=httpx.Response(429, headers={"Retry-After": "60"}))
            fake._route = route
        return response

    fake._route = rate_limit_check
    assert tick(store, tenant, clock=lambda: slot.at, client=client).deferred == 1
    assert draft_row(store, slot)["fingerprint"] != old_digest
    assert draft_row(store, slot)["publish_date"] == minute(slot.at)
    assert fake.workflows == []
    report = tick(store, tenant, clock=lambda: slot.at + timedelta(minutes=3), client=client)
    assert report.accepted == 1
    assert fake.workflows == [post_id] and list(fake.posts) == [post_id]
    assert draft_row(store, slot)["fingerprint"] == fingerprint(fake.posts[post_id])
    assert fake.posts[post_id]["content"] == "<p>Approved after mirror was written</p>"


def test_mirror_checks_unchanged_draft_then_recreates_if_deleted(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).synced == 1
    original, = fake.posts
    calls = len(fake.calls)
    assert sync(3).synced == 0
    assert [(call.method, call.path) for call in fake.calls[calls:]] == [("GET", "/posts")]
    del fake.posts[original]
    assert sync(6).synced == 1
    replacement, = fake.posts
    assert replacement != original and draft_row(store, slot)["post_id"] == replacement
    assert fake.workflows == []
    assert tick(store, tenant, clock=lambda: slot.at, client=client).accepted == 1
    assert fake.workflows == [replacement]


def test_mirror_backs_off_and_reuses_uploaded_media_after_rejection(fake, store, tenant, slot, photo, now, client,
                                                                 monkeypatch):
    enable_postiz(tenant, monkeypatch)
    store.add_asset(photo)
    slot.at, slot.caption, slot.media_ids = now + timedelta(hours=1), "x" * 1600, [photo.id]
    store.add_slot(slot)
    later = Slot(tenant_slug=tenant.slug, at=now + timedelta(hours=5), kind="post",
                 channel_ids=slot.channel_ids, caption="Later")
    store.add_slot(later)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).failed == 1
    assert sync(3).synced == 1 and draft_row(store, later)["slot_hash"]
    assert sync(6).failed == 0
    # After the persisted deadline, a new pass reaches Postiz again, reusing the completed upload.
    assert sync(18).failed == 1
    assert sync(21).failed == 0
    assert len(fake.requests("POST", "/upload-from-url")) == 1


def test_standalone_mirror_preserves_next_token_for_due_publish(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    for hours in (5, 6):
        store.add_slot(Slot(tenant_slug=tenant.slug, at=now + timedelta(hours=hours), kind="post",
                            channel_ids=slot.channel_ids, caption="Future"))
    assert mirror_drafts(store, tenant, clock=lambda: now - timedelta(seconds=30), client=client).synced == 1
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: now, client=client).deferred == 1
    calls = len(fake.calls)
    report = mirror_drafts(store, tenant, clock=lambda: now + timedelta(seconds=95), client=client)
    assert report.synced == 0 and report.deferred > 0
    assert [(call.method, call.path) for call in fake.calls[calls:]] == [("GET", "/posts")]
    assert tick(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).accepted == 1
    assert len(fake.workflows) == 1


def test_mirror_handles_fences_edits_and_cancellations_before_existence_checks(
    fake, store, tenant, slot, now, client, monkeypatch, approver,
):
    enable_postiz(tenant, monkeypatch)
    tenant.approval.mode = "manual"
    healthy, edited, cancelled = [
        Slot(tenant_slug=tenant.slug, at=now + timedelta(days=days), kind="post",
             channel_ids=slot.channel_ids, caption=caption)
        for days, caption in [(2, "Healthy"), (4, "Edit me"), (6, "Cancel me")]
    ]
    for i, item in enumerate((healthy, edited, cancelled)):
        store.add_slot(item)
        assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2 * i), client=client).synced == 1

    slot.at = now + timedelta(minutes=9)
    store.add_slot(slot)
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    fake.fail("POST", "/posts", response=httpx.Response(500))
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=6), client=client).failed == 1
    assert draft_row(store, slot)["post_id"] is None
    store.revise(tenant.slug, edited.id, caption="Edited", at=edited.at)
    cancelled_id = draft_row(store, cancelled)["post_id"]
    store.cancel(tenant.slug, cancelled.id)

    before = len(fake.calls)
    report = mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=8), client=client)
    calls = fake.calls[before:]
    assert report.synced == report.removed == 1
    assert draft_row(store, slot) is None
    assert any(call.method == "DELETE" and call.path == f"/posts/{cancelled_id}" for call in calls[:-1])
    assert any(call.method == "POST" and call.body["type"] == "update" for call in calls[:-1])
    assert calls[-1].method == "GET" and calls[-1].params["startDate"] == (healthy.at - timedelta(days=1)).isoformat()
    assert fake.workflows == []
    # The edit used the available token. Publication needs only the normal refill, even with live drafts.
    report = tick(store, tenant, clock=lambda: slot.at + timedelta(minutes=1), client=client)
    assert report.accepted == 1 and len(fake.workflows) == 1


def test_due_slot_recreates_deleted_mirror_and_journals_replacement_on_retry(fake, store, tenant, slot, now,
                                                                               client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(minutes=10)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    original, = fake.posts
    del fake.posts[original]
    route = fake._route

    def limit_update(method, path, body):
        if method == "POST" and path == "/posts" and body["type"] == "update":
            fake._route = route
            return httpx.Response(429, headers={"Retry-After": "60"})
        return route(method, path, body)

    fake._route = limit_update
    assert tick(store, tenant, clock=lambda: slot.at, client=client).deferred == 1
    replacement, = fake.posts
    assert original != replacement and draft_row(store, slot)["post_id"] == replacement
    assert fake.posts[replacement]["state"] == "DRAFT" and fake.workflows == []
    assert tick(store, tenant, clock=lambda: slot.at + timedelta(minutes=2), client=client).accepted == 1
    assert list(fake.posts) == fake.workflows == [replacement]
    assert fake.post_types().count("draft") == 2  # the deleted draft and its replacement


@pytest.mark.parametrize("rate_limited_read", [False, True])
def test_idle_reads_leave_token_for_a_new_slot_on_the_next_pass(
    fake, store, tenant, slot, now, client, monkeypatch, rate_limited_read,
):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    last_write = store.db.execute("SELECT updated_at FROM publisher_bucket").fetchone()[0]
    calls = len(fake.calls)
    if rate_limited_read:
        fake.fail("GET", "/posts", response=httpx.Response(429, headers={"Retry-After": "240"}))
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).synced == 0
    assert [(call.method, call.path) for call in fake.calls[calls:]] == [("GET", "/posts")]
    assert store.db.execute("SELECT updated_at FROM publisher_bucket").fetchone()[0] == last_write
    fresh = Slot(tenant_slug=tenant.slug, at=slot.at + timedelta(days=1), kind="post",
                 channel_ids=slot.channel_ids, caption="From bot")
    store.add_slot(fresh)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=3), client=client).synced == 1
    assert draft_row(store, fresh)["post_id"] in fake.posts and fake.workflows == []


@pytest.mark.parametrize("move_days", [-400, 3, 1500])
def test_moved_draft_label_blocks_replacement_in_mirror_and_publish(fake, store, tenant, slot, now, client,
                                                                      monkeypatch, move_days):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(minutes=10)
    store.add_slot(slot)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).synced == 1
    post_id, = fake.posts
    fake.edit(post_id, publishDate=minute(slot.at + timedelta(days=move_days)))
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).failed == 1
    assert tick(store, tenant, clock=lambda: slot.at, client=client).failed == 1
    assert list(fake.posts) == [post_id] and fake.post_types() == ["draft", "update"]
    assert fake.workflows == []


def test_bounded_label_search_recovers_lost_create_with_recurring_posts(fake, store, tenant, slot, now, client,
                                                                      monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", exc=httpx.ReadTimeout("lost"), after_effect=True)
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    post_id, = fake.posts
    assert draft_row(store, slot)["post_id"] is None
    fake.edit(post_id, publishDate=minute(slot.at + timedelta(days=90)))
    # Rescheduling the slot while fenced must keep the original recovery anchor.
    slot = store.revise(tenant.slug, slot.id, caption=slot.caption, at=slot.at + timedelta(days=2000))
    recurring_at = now - timedelta(days=500)
    fake.add_recurring_post("daily", at=recurring_at, integration_id="int-1", interval_in_days=1)
    list_posts = fake._list
    counts = []

    def bounded_list():
        params = fake.calls[-1].params
        start = datetime.fromisoformat(params["startDate"])
        end = datetime.fromisoformat(params["endDate"])
        assert timedelta(0) < end - start <= timedelta(days=400)
        response = list_posts()
        occurrences = [post for post in response.json()["posts"] if post["id"] == "daily"]
        counts.append(len(occurrences))
        assert 0 < len(occurrences) <= 401
        assert all(post["actualDate"] == minute(recurring_at) for post in occurrences)
        return response

    monkeypatch.setattr(fake, "_list", bounded_list)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).failed == 1
    assert 1 <= len(counts) <= 7 and max(counts) > 2
    assert draft_row(store, slot)["post_id"] == post_id and set(fake.posts) == {post_id, "daily"}
    assert fake.post_types() == ["draft"] and fake.workflows == []


@pytest.mark.parametrize("action", ["cancel", "miss", "revise"])
def test_in_flight_mirror_failure_cannot_restore_a_reset_pause(fake, store, tenant, slot, now, client, monkeypatch,
                                                             action):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    def sync(minutes):
        return mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).synced == 1
    post_id, = fake.posts
    slot = store.revise(tenant.slug, slot.id, caption="First edit", at=slot.at)
    route = fake._route

    def change_during_write(method, path, body):
        if method == "POST" and path == "/posts":
            fake._route = route
            with Store(store.path) as other:
                if action == "cancel":
                    other.cancel(tenant.slug, slot.id)
                elif action == "miss":
                    other.miss(slot)
                else:
                    other.revise(tenant.slug, slot.id, caption="Latest edit", at=slot.at)
            return httpx.Response(400)
        return route(method, path, body)

    fake._route = change_during_write
    assert sync(2).failed == 1
    result = sync(4)  # The token is back, but the old rejection would have paused writes for 15 minutes.
    if action == "revise":
        assert result.synced == 1 and fake.posts[post_id]["content"] == "<p>Latest edit</p>"
    else:
        assert result.removed == 1 and fake.posts == {}


def test_revision_before_mirror_slot_read_drops_old_backoff(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", response=httpx.Response(400))
    assert mirror_drafts(store, tenant, clock=lambda: now, client=client).failed == 1
    slots = store.slots

    def revise_before_read(slug):
        with Store(store.path) as other:
            other.revise(slug, slot.id, caption="Corrected", at=slot.at)
        return slots(slug)

    monkeypatch.setattr(store, "slots", revise_before_read)
    assert mirror_drafts(store, tenant, clock=lambda: now + timedelta(minutes=2), client=client).synced == 1


def test_failed_edit_yields_to_new_draft_and_backs_off_across_runs(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(days=1)
    store.add_slot(slot)

    def sync(minutes, db=store):
        return mirror_drafts(db, tenant, clock=lambda: now + timedelta(minutes=minutes), client=client)

    assert sync(0).synced == 1
    edited_id = draft_row(store, slot)["post_id"]
    store.revise(tenant.slug, slot.id, caption="Edited", at=slot.at)
    route = fake._route

    def reject_edit(method, path, body):
        if (method == "POST" and path == "/posts" and body["type"] == "update"
                and body["posts"][0]["value"][0].get("id") == edited_id):
            return httpx.Response(500)
        return route(method, path, body)

    monkeypatch.setattr(fake, "_route", reject_edit)
    fresh = Slot(tenant_slug=tenant.slug, at=slot.at + timedelta(days=1), kind="post",
                 channel_ids=slot.channel_ids, caption="Fresh draft")
    store.add_slot(fresh)
    assert sync(2).failed == 1

    def retry_state():
        row = store.db.execute("SELECT write_failures,next_attempt_at FROM postiz_mirror_work "
                               "WHERE tenant_slug=? AND slot_id=?", (tenant.slug, slot.id)).fetchone()
        return row["write_failures"], datetime.fromisoformat(row["next_attempt_at"])

    assert retry_state() == (1, now + timedelta(minutes=4))
    with Store(store.path) as reopened:
        assert sync(4, reopened).synced == 1
    assert draft_row(store, fresh)["post_id"] in fake.posts
    assert sync(6).failed == 1
    assert retry_state() == (2, now + timedelta(minutes=10))
    assert sync(8).failed == 0
    monkeypatch.setattr(fake, "_route", route)
    assert sync(10).synced == 1
    assert retry_state() == (0, now + timedelta(minutes=12))
    assert fake.workflows == []


@pytest.mark.parametrize("shared_key", [True, False])
def test_mirror_prioritizes_other_tenants_only_with_the_same_org_key(fake, store, tenant, slot, now, client,
                                                                          monkeypatch, shared_key):
    enable_postiz(tenant, monkeypatch)
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.postiz_org_id = "other-org"
    other.postiz_api_key_ref = other.channels[0].secret_ref = "POSTIZ_KEY_ALIAS"
    key = "test-key" if shared_key else "independent-test-key"
    monkeypatch.setenv("POSTIZ_KEY_ALIAS", key)
    monkeypatch.setenv(tenant.channels[0].secret_ref, "test-key")
    store.register(other)
    due = Slot(tenant_slug=other.slug, at=now, kind="post", channel_ids=slot.channel_ids, caption="Due")
    slot.at = now + timedelta(hours=2)
    store.add_slot(due)
    store.add_slot(slot)

    mirror = mirror_drafts(store, tenant, clock=lambda: now, client=client)
    assert mirror.synced == (0 if shared_key else 1)
    assert mirror.deferred == (1 if shared_key else 0)
    assert tick(store, other, clock=lambda: now, client=client).accepted == 1
    assert fake.workflows == [store.deliveries(other.slug)[0].external_ids["post_id"]]


def test_missing_other_tenant_key_reserves_budget_and_logs_once(fake, store, tenant, slot, now, client, monkeypatch,
                                                               caplog):
    enable_postiz(tenant, monkeypatch)
    monkeypatch.setattr(scheduler, "_warned_postiz_scopes", set())
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.postiz_org_id = "other-org"
    other.postiz_api_key_ref = other.channels[0].secret_ref = "POSTIZ_KEY_IN_OTHER_PROCESS"
    monkeypatch.delenv(other.postiz_api_key_ref, raising=False)
    store.register(other)
    store.add_slot(Slot(tenant_slug=other.slug, at=now, kind="post", channel_ids=slot.channel_ids, caption="Due"))
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)

    for seconds in (0, 60):
        report = mirror_drafts(store, tenant, clock=lambda: now + timedelta(seconds=seconds), client=client)
        assert report.deferred == 1 and report.synced == 0
    assert fake.calls == []
    warnings = [record for record in caplog.records if "POSTIZ_KEY_IN_OTHER_PROCESS" in record.getMessage()]
    assert len(warnings) == 1 and "reserving budget" in warnings[0].getMessage()
    monkeypatch.setenv(other.postiz_api_key_ref, "test-key")
    assert tick(store, other, clock=lambda: now + timedelta(minutes=1), client=client).accepted == 1


def test_publish_logs_once_per_draft_fence_across_ticks(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(minutes=10)
    store.add_slot(slot)

    def sync(at):
        return mirror_drafts(store, tenant, clock=lambda: at, client=client)

    def fence_events():
        return store.db.execute("SELECT COUNT(*) FROM event_log WHERE tenant_slug=? AND slot_id=? "
                                "AND event='postiz_draft_fence_deferred'", (tenant.slug, slot.id)).fetchone()[0]

    fake.fail("POST", "/posts", response=httpx.Response(500))
    assert sync(now).failed == 1
    assert tick(store, tenant, clock=lambda: slot.at, client=client).deferred == 1
    with Store(store.path) as reopened:
        assert tick(reopened, tenant, clock=lambda: slot.at + timedelta(minutes=1), client=client).deferred == 1
    assert fence_events() == 1
    assert sync(slot.at + timedelta(minutes=2)).deferred == 1
    assert draft_row(store, slot) is None

    slot = store.revise(tenant.slug, slot.id, caption="Rescheduled", at=now + timedelta(minutes=25))
    fake.fail("POST", "/posts", response=httpx.Response(500))
    assert sync(now + timedelta(minutes=14)).failed == 1
    for minutes in (0, 1):
        assert tick(store, tenant, clock=lambda: slot.at + timedelta(minutes=minutes), client=client).deferred == 1
    assert fence_events() == 2 and fake.workflows == []


def test_tick_cli_reports_mirror_failure_and_exits_nonzero(fake, store, tenant, slot, now, client, monkeypatch):
    enable_postiz(tenant, monkeypatch)
    slot.at = now + timedelta(hours=2)
    store.add_slot(slot)
    fake.fail("POST", "/posts", response=httpx.Response(503))
    monkeypatch.setattr(cli, "tenant_config", lambda ctx, slug: tenant)
    monkeypatch.setattr(cli, "run_tick", lambda *args, **kwargs: tick(
        *args, clock=lambda: now, client=client, **kwargs))
    result = CliRunner().invoke(cli.app, ["--db", str(store.path), "tick", "--tenant", tenant.slug, "--mirror-drafts"])
    assert result.exit_code == 1, result.output
    assert "mirror_synced=0 mirror_removed=0 mirror_deferred=0 mirror_failed=1" in result.output
    assert fake.workflows == []
