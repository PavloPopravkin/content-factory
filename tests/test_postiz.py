"""Postiz adapter: draft-upsert -> durable mapping -> promote -> reconcile (PLAN F1 T1.9, H07, C02)."""
from datetime import timedelta, timezone
import json

import httpx
import pytest

from content_factory.config import Channel
from content_factory.models import Asset, Kind, State
from content_factory.publishers.base import (PolicyBlocked, PublishDeferred, PublishRejected, UnknownResult,
                                            UnsupportedOperation)
from content_factory.publishers.postiz import PROVIDERS, DraftMoved, DraftRef, PostizPublisher, fingerprint, minute
from content_factory.scheduler import tick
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


def test_missing_mirror_is_not_promoted(fake, client, delivery, slot, tenant):
    channel = setup(slot, tenant)
    adapter = pub(client)
    adapter.lookup_draft = lambda s, c: DraftRef("gone", SLOT_MINUTE, "0" * 64)
    result = adapter.publish(delivery, slot, channel, [])
    assert result.state == State.FAILED and "not found" in result.error and fake.requests("PUT", ".*") == []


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
