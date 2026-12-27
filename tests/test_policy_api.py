"""POST /policy/admit, phase `reserve` (PLAN-PLATFORM 7.5, docs/guard-contract.md): signed with the organisation's
key, fail-closed, recomputes the approved hash from what Postiz will send, one reservation per (post, step).

Rewritten on 2026-12-14 from the one-phase protocol (flat AdmitRequest, `op_id`, shared secret) to the guard
contract: every rule of the old file is kept where it still has a meaning (transport, content, approval, limits,
delivery fence, Shabbat, races, the real adapter), the one-shot rules moved to tests/test_guard_contract.py.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import shutil
import sqlite3

from fastapi.testclient import TestClient
import httpx
import pytest

from content_factory.admission import link_post, postiz_wire_settings
from content_factory.api.policy import create_app, sign_request, sign_response
from content_factory.models import Asset, Result, Slot, State
from content_factory.publishers.postiz import PROVIDERS
from content_factory.scheduler import tick
from content_factory.shabbat import CHICAGO, check as shabbat_check
from content_factory.storage import Store, Via
from guardkit import (KEYS, ORG, ORG_KEY, OTHER_KEY, OTHER_ORG, PHOTO_SHA, POST, SECRET, WED, build_world, rows,
                      second_tenant)
from postiz_fake import FakePostiz


@pytest.fixture
def world(store, tenant, tmp_path):
    return build_world(store, tenant, tmp_path)


# --- the happy path and what it leaves behind -------------------------------------------------------------------

@pytest.mark.parametrize(("creation_method", "entry_path"), [("API", "api"), ("WEB", "ui")])
def test_a_reservation_is_journaled_before_the_guard_can_act(world, creation_method, entry_path):
    response = world.reserve(facts={"creationMethod": creation_method})
    assert response.status_code == 200
    body = response.json()
    assert (body["verdict"], body["code"], body["reasons"], body["step"], body["tenant"], body["slot_id"]) == (
        "allow", "ok", [], "send", world.tenant.slug, world.slot.id)
    assert body["content_hash"] == world.store.content_hash(world.slot)
    assert datetime.fromisoformat(body["lease_expires_at"]) == WED + timedelta(seconds=60)
    [attempt] = rows(world.store, "SELECT * FROM guard_attempt")
    assert (attempt["attempt_id"], attempt["state"], attempt["step"], attempt["method"], attempt["path"]) == (
        body["attempt_id"], "in_flight", "send", "post", entry_path)
    [event] = world.events()
    assert (event["verdict"], event["reasons"], event["path"], event["postiz_org_id"], event["slot_id"],
            event["attempt_id"]) == ("allow", [], entry_path, ORG, world.slot.id, body["attempt_id"])


def test_recomputed_hash_equals_the_approved_hash(world):
    world.tenant.approval.mode = "manual"
    record = world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    response = world.reserve()
    assert response.status_code == 200
    assert response.json()["content_hash"] == record.content_hash


def test_a_fresh_second_of_the_same_minute_is_the_same_date(world):
    assert world.reserve(publish_date=world.slot.at + timedelta(seconds=41, milliseconds=7)).status_code == 200


def test_post_pending_is_a_send_too(world):
    assert world.reserve(method="postPending").json()["step"] == "send"


def test_admit_does_not_take_the_tick_lock(world):
    # The tick holds this lock while it publishes, and Postiz calls admit in the middle of that publish.
    with world.store.lock():
        assert world.reserve().status_code == 200


# --- authentication ---------------------------------------------------------------------------------------------

def refused(world, response):
    assert response.status_code == 401
    assert response.json()["allow"] is False and response.json()["code"] == "unauthorized"
    assert response.json()["verdict"] == "deny"
    assert "X-CF-Response-Signature" not in response.headers
    assert world.attempts() == [] and world.events() == []
    assert rows(world.store, "SELECT * FROM policy_nonce") == []


def test_a_wrong_key_is_refused(world):
    refused(world, world.call("/policy/admit", world.reserve_body(), key="x" * 40))


def test_another_organisations_key_under_this_key_id_is_refused(world):
    refused(world, world.call("/policy/admit", world.reserve_body(), key=OTHER_KEY))


def test_the_platform_secret_under_an_organisation_key_id_is_refused(world):
    refused(world, world.call("/policy/admit", world.reserve_body(), key=SECRET))


def test_an_unknown_key_id_is_refused_and_not_journaled(world):
    refused(world, world.call("/policy/admit", world.reserve_body(), key_id="org-stranger"))


def test_tampered_body_is_refused(world):
    body = json.dumps(world.reserve_body()).encode()
    nonce, stamp = secrets.token_hex(16), int(world.wire().timestamp())
    signature = sign_request(ORG_KEY, timestamp=stamp, nonce=nonce, method="POST", path="/policy/admit", body=body)
    refused(world, world.client.post("/policy/admit", content=body.replace(b"Hello", b"Hullo"), headers={
        "X-CF-Key-Id": ORG, "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": signature}))


@pytest.mark.parametrize("sign_path", ["/policy/report", "/policy/other"])
def test_a_signature_for_another_endpoint_is_refused(world, sign_path):
    refused(world, world.call("/policy/admit", world.reserve_body(), sign_path=sign_path))


@pytest.mark.parametrize("header", ["X-CF-Key-Id", "X-CF-Timestamp", "X-CF-Nonce", "X-CF-Signature"])
def test_missing_auth_header_is_refused(world, header):
    refused(world, world.call("/policy/admit", world.reserve_body(), drop=(header,)))


@pytest.mark.parametrize("offset", [-61, 61, -3600, 86400])
def test_stale_or_future_timestamp_is_refused(world, offset):
    refused(world, world.call("/policy/admit", world.reserve_body(), timestamp=int(world.wire().timestamp()) + offset))


def test_a_timestamp_in_milliseconds_is_refused(world):
    # The one-phase fork client sent Date.now(): the contract is whole seconds.
    refused(world, world.call("/policy/admit", world.reserve_body(), timestamp=int(world.wire().timestamp() * 1000)))


@pytest.mark.parametrize("nonce", ["short", "x" * 65, "has space in it!!!"])
def test_malformed_nonce_is_refused(world, nonce):
    refused(world, world.call("/policy/admit", world.reserve_body(), nonce=nonce))


def test_a_replayed_request_is_refused(world):
    nonce = secrets.token_hex(16)
    assert world.call("/policy/admit", world.reserve_body(), nonce=nonce).status_code == 200
    second = world.call("/policy/admit", world.reserve_body(), nonce=nonce)
    assert second.status_code == 401 and second.json()["allow"] is False
    world.signed(second)                              # the signature was right, so the refusal is signed
    assert world.attempts() == [("send", "in_flight")]


def test_old_nonces_are_pruned_by_the_transport_clock(world):
    nonce = secrets.token_hex(16)
    assert world.call("/policy/admit", world.reserve_body(), nonce=nonce).status_code == 200
    world.wire.at += timedelta(seconds=300)
    world.call("/policy/admit", {"phase": "probe"}, key_id="platform", key=SECRET)  # any later call prunes
    assert rows(world.store, "SELECT nonce FROM policy_nonce WHERE nonce=?", nonce) == []


def test_the_response_signature_is_bound_to_the_request_and_the_key(world):
    response = world.reserve()
    other_nonce = sign_response(ORG_KEY, nonce=secrets.token_hex(16), status=200, body=response.content)
    other_key = sign_response(SECRET, nonce=response.nonce, status=200, body=response.content)
    other_status = sign_response(ORG_KEY, nonce=response.nonce, status=403, body=response.content)
    assert response.headers["X-CF-Response-Signature"] not in (other_nonce, other_key, other_status)


# --- malformed requests -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("change", [
    {"extra": 1}, {"phase": "admit"}, {"method": ""}, {"guard_flags": "none"}, {"org": 5},
    {"post": {"id": ""}}, {"post": {"id": POST, "publishDate": "2026-11-04T11:55:00"}}, {"post": {"id": POST, "x": 1}},
    {"integration": {"id": "i"}}, {"temporal": {"workflowId": "w"}},
])
def test_a_malformed_reservation_is_a_signed_400_and_writes_nothing(world, change):
    response = world.signed(world.call("/policy/admit", {**world.reserve_body(), **change}))
    assert response.status_code == 400 and response.json()["allow"] is False
    assert world.attempts() == [] and world.events() == []


@pytest.mark.parametrize("field", ["phase", "org", "integration", "post", "method", "payload", "temporal", "guard_flags"])
def test_every_reservation_field_is_required(world, field):
    body = world.reserve_body()
    del body[field]
    assert world.call("/policy/admit", body).status_code == 400
    assert world.attempts() == []


def test_not_json_is_a_400(world):
    response = world.call("/policy/admit", raw=b"not json")
    assert response.status_code == 400 and response.json()["allow"] is False


def test_oversized_body_is_refused(world):
    response = world.call("/policy/admit", raw=b"{" + b" " * (300 * 1024) + b"}")
    assert response.status_code == 413 and response.json()["allow"] is False


def chunks(payload: bytes, size: int = 4096):
    for start in range(0, len(payload), size):
        yield payload[start:start + size]


def test_a_chunked_body_is_capped_while_it_arrives(world):
    # No Content-Length, so only the stream can be counted; nothing is authenticated at this point.
    response = world.client.post("/policy/admit", content=chunks(b"{" + b" " * (300 * 1024) + b"}"), headers={
        "X-CF-Key-Id": ORG, "X-CF-Timestamp": "1", "X-CF-Nonce": "n" * 16, "X-CF-Signature": "0" * 64})
    assert response.status_code == 413 and response.json()["allow"] is False
    assert world.attempts() == [] and rows(world.store, "SELECT * FROM policy_nonce") == []


def test_a_signed_chunked_body_is_admitted(world):
    content = json.dumps(world.reserve_body()).encode()
    nonce, stamp = secrets.token_hex(16), int(world.wire().timestamp())
    signature = sign_request(ORG_KEY, timestamp=stamp, nonce=nonce, method="POST", path="/policy/admit", body=content)
    response = world.client.post("/policy/admit", content=chunks(content, 50), headers={
        "X-CF-Key-Id": ORG, "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": signature})
    assert response.status_code == 200


# --- fail closed ------------------------------------------------------------------------------------------------

def answered_deny_for_an_error(world, response):
    assert response.status_code == 503
    assert response.json() == {"allow": False, "verdict": "deny", "code": "unavailable", "reasons": ["internal_error"]}
    world.signed(response)


def test_database_error_is_a_deny(world):
    with world.store.db:
        world.store.db.execute("DROP TABLE guard_attempt")
    answered_deny_for_an_error(world, world.call("/policy/admit", world.reserve_body()))


def test_a_journal_that_cannot_be_written_allows_nothing(world):
    # The reservation and its audit row commit together: without the audit, no reservation survives either.
    with world.store.db:
        world.store.db.execute("DROP TABLE guard_event")
    answered_deny_for_an_error(world, world.call("/policy/admit", world.reserve_body()))
    assert world.attempts() == []


def test_unreadable_database_is_a_deny(world, tmp_path):
    bad = tmp_path / "garbage.sqlite3"
    bad.write_bytes(b"this is not a database" * 200)
    client = world.app_client(db_path=bad)
    answered_deny_for_an_error(world, world.call("/policy/admit", world.reserve_body(), client=client))


def test_unmigrated_database_is_a_deny(world, tmp_path):
    with Store(tmp_path / "empty.sqlite3"):
        pass
    client = world.app_client(db_path=tmp_path / "empty.sqlite3")
    answered_deny_for_an_error(world, world.call("/policy/admit", world.reserve_body(), client=client))


def test_a_bug_in_the_decision_is_a_deny(world, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bug")
    monkeypatch.setattr("content_factory.api.policy.decide", boom)
    answered_deny_for_an_error(world, world.call("/policy/admit", world.reserve_body()))


def test_a_broken_decision_clock_is_a_deny_not_an_allow(world):
    # decide() compares the clock with aware datetimes; a naive clock must never end in an allow.
    world.clock.at = world.clock.at.replace(tzinfo=None)
    response = world.call("/policy/admit", world.reserve_body())
    assert response.status_code != 200 and response.json()["allow"] is False


# --- who the post belongs to ------------------------------------------------------------------------------------

def test_unknown_post_is_denied_and_reserves_nothing(world):
    assert world.reasons(facts={"id": "native-ui-post"}) == ["unknown_post"]
    assert world.attempts() == []
    [event] = world.events()
    assert (event["verdict"], event["tenant_slug"], event["slot_id"], event["postiz_post_id"]) == (
        "deny", world.tenant.slug, None, "native-ui-post")


def test_a_reservation_without_a_post_is_denied(world):
    assert world.reasons(no_post=True) == ["unknown_post"]


def test_a_post_of_another_tenant_is_denied(world, store, tenant):
    other = second_tenant(store, tenant)
    world.tenants = [tenant, other]
    response = world.reserve(key_id=OTHER_ORG, key=OTHER_KEY, org=OTHER_ORG)   # org-2's key, org-1's post
    assert response.status_code == 403 and response.json()["reasons"] == ["post_tenant_mismatch"]
    assert world.attempts() == []
    assert rows(store, "SELECT tenant_slug,slot_id FROM guard_event")[0] == {"tenant_slug": "other", "slot_id": None}


def test_a_body_naming_another_organisation_than_its_key_is_denied(world, store, tenant):
    world.tenants = [tenant, second_tenant(store, tenant)]
    assert world.reasons(org=OTHER_ORG) == ["org_key_mismatch"]
    assert world.attempts() == []


@pytest.mark.parametrize("facts,reason", [
    ({"organizationId": OTHER_ORG}, "post_org_mismatch"),
    ({"deletedAt": "2026-11-04T11:00:00.000Z"}, "post_deleted"),
    ({"intervalInDays": 7}, "post_repeat"),
])
def test_the_post_row_of_postiz_is_checked(world, facts, reason):
    assert reason in world.reasons(facts=facts)


def test_a_media_link_that_no_longer_matches_the_slot_is_denied(world):
    with world.store.db:
        world.store.db.execute("DELETE FROM postiz_post_media")
    reasons = world.reasons()
    assert "media_link_stale" in reasons and "content_mismatch:channels.demo-feed.media[0].postiz_path" in reasons


# --- the guard's view against the approved payload --------------------------------------------------------------

IMG = {"type": "image", "path": "/uploads/p.jpg"}


@pytest.mark.parametrize("change,reason", [
    ({"text": "Hello!"}, "content_mismatch:channels.demo-feed.text"),
    ({"text": None}, "content_mismatch:channels.demo-feed.text"),
    ({"publish_date": WED - timedelta(minutes=4)}, "content_mismatch:when_utc"),
    ({"integration_id": "integ-other"}, "content_mismatch:channels.demo-feed.config.external_id"),
    ({"integration_id": None}, "content_mismatch:channels.demo-feed.config.external_id"),
    ({"settings": {"__type": "instagram", "post_type": "story"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "instagram"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "instagram", "post_type": "post", "collaborators": ["x"]}},
     "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "facebook", "post_type": "post"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"media": [{"type": "image", "path": "/uploads/other.jpg"}]}, "content_mismatch:channels.demo-feed.media[0].postiz_path"),
    ({"media": [{"type": "image", "path": "https://evil.test/p.jpg"}]}, "content_mismatch:channels.demo-feed.media[0].postiz_path"),
    ({"media": [{**IMG, "sha256": "0" * 64}]}, "content_mismatch:channels.demo-feed.media[0].sha256"),
    ({"media": [{**IMG, "alt": "words nobody approved"}]}, "content_mismatch:channels.demo-feed.media[0].alt"),
    ({"media": [{**IMG, "thumbnail": "/uploads/cover.jpg"}]}, "content_mismatch:channels.demo-feed.media[0].thumbnail"),
    ({"media": []}, "content_mismatch:channels.demo-feed.media"),
    ({"media": [IMG, {"type": "image", "path": "/uploads/x.jpg"}]}, "content_mismatch:channels.demo-feed.media"),
    ({"media": [{"type": "image"}]}, "content_mismatch:media"),
    ({"payload": {"internalId": "c-1", "posts": []}}, "content_mismatch:posts"),
    ({"payload": {"internalId": "c-1", "posts": [{"message": "Hello"}, {"message": "a thread"}]}}, "content_mismatch:posts"),
    ({"payload": {"internalId": "c-1", "posts": [{"id": "v", "message": "Hello", "media": [IMG], "poll": {"options": ["a"]},
                                                  "settings": {"__type": "instagram", "post_type": "post"}}]}},
     "content_mismatch:channels.demo-feed.poll"),
    ({"payload": []}, "content_mismatch:posts"),
    ({"payload": {"pendingDigest": "0" * 64}}, "content_mismatch:posts"),
])
def test_an_edit_made_in_postiz_is_caught_and_reserves_nothing(world, change, reason):
    assert reason in world.reasons(**change)
    assert world.attempts() == []


def test_postiz_media_type_label_is_not_compared():
    """Upstream updateMedia labels every upload 'image' (posts.service.ts:556): a video asset shown as 'image', and
    the same path labelled 'video', both bind by path alone (BM11 found the video case refused as content_mismatch)."""
    from content_factory.admission import _observed_media
    from content_factory.storage import media_digest
    video = Asset(id="a-video", tenant_slug="demo", source="/media/clip.mp4", kind="video", sha256="1" * 64)
    for label in ("image", "video"):
        shown = [{"type": label, "path": "/uploads/clip.mp4"}]
        assert _observed_media([video], ["/uploads/clip.mp4"], shown) == [media_digest(video)]


def test_the_bytes_hash_is_optional_but_must_match_when_sent(world):
    assert world.reserve(media=[{**IMG, "sha256": PHOTO_SHA}]).status_code == 200


def test_an_edit_in_postiz_after_approval_breaks_the_approval_hash(world):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    reasons = world.reasons(text="Hello, edited in the Postiz editor")
    assert "approval_hash_mismatch" in reasons and "content_mismatch:channels.demo-feed.text" in reasons


def test_the_reasons_never_contain_the_content(world):
    reasons = world.reasons(text="secret launch text")
    assert all("secret launch text" not in r for r in reasons)
    assert all("secret launch text" not in json.dumps(e) for e in world.events())


# --- approval and planner limits --------------------------------------------------------------------------------

def test_without_approval_is_denied_and_with_approval_is_allowed(world):
    world.tenant.approval.mode = "manual"
    assert "policy:approval required for current version" in world.reasons()
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    assert world.reserve().status_code == 200


def test_a_change_in_the_factory_after_approval_withdraws_it(world):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    with world.store.db:
        world.store.db.execute("UPDATE slot SET caption='Changed in the factory' WHERE id=?", (world.slot.id,))
    reasons = world.reasons()
    assert "policy:approval required for current version" in reasons
    assert "content_mismatch:channels.demo-feed.text" in reasons


def test_a_kind_that_requires_approval_is_denied_while_others_pass(world):
    world.tenant.approval.require_for_kinds = ["post"]
    assert "policy:approval required for current version" in world.reasons()


def test_a_cancelled_slot_is_denied(world):
    world.store.cancel(world.tenant.slug, world.slot.id)
    assert "policy:slot cancelled" in world.reasons()


def test_daily_cap_counts_the_other_deliveries_of_the_day(world):
    world.tenant.schedule.daily_caps["post"] = 1
    other = Slot(tenant_slug=world.tenant.slug, at=world.slot.at - timedelta(hours=1), kind="post",
                 channel_ids=[world.slot.channel_ids[0]], caption="Earlier")
    world.store.add_slot(other)
    world.store.begin_delivery(other, other.channel_ids[0], at=WED - timedelta(minutes=30))
    assert "policy:daily cap: post" in world.reasons()


def test_channel_cap_and_minimum_gap(world):
    channel = world.slot.channel_ids[0]
    world.tenant.schedule.per_channel_caps[channel] = 1
    world.tenant.schedule.min_gap_minutes = 120
    other = Slot(tenant_slug=world.tenant.slug, at=world.slot.at - timedelta(hours=1), kind="post",
                 channel_ids=[channel], caption="Earlier")
    world.store.add_slot(other)
    world.store.begin_delivery(other, channel, at=WED - timedelta(minutes=30))
    reasons = world.reasons()
    assert f"policy:daily cap: channel {channel}" in reasons and "policy:minimum gap between posts" in reasons


def test_a_late_slot_is_denied(world):
    world.clock.at = WED + timedelta(minutes=world.tenant.schedule.max_lateness_minutes + 10)
    assert "max_lateness" in world.reasons()


def test_working_hours_apply(world):
    world.tenant.schedule.hours = ("06:00", "09:00")
    assert "policy:outside working hours" in world.reasons()


# --- the factory must have started the delivery -----------------------------------------------------------------

def test_a_post_the_factory_never_promoted_is_denied(store, tenant, tmp_path):
    world = build_world(store, tenant, tmp_path, delivery=False)
    assert world.reasons() == ["delivery_missing"]


@pytest.mark.parametrize("ids", [
    {},
    {"post_id": POST, "stage": "draft"},
    {"post_id": POST, "stage": "verified"},
    {"post_id": "different-post", "stage": "promoted"},
    {"post_id": POST, "stage": "promoting", "promotion_rejected": True},
], ids=["empty", "draft", "verified", "wrong-post", "rejected"])
def test_a_delivery_row_without_matching_promotion_evidence_is_denied(store, tenant, tmp_path, ids):
    world = build_world(store, tenant, tmp_path, delivery=False)
    delivery = store.begin_delivery(world.slot, world.slot.channel_ids[0], at=WED)
    store.checkpoint(delivery, Result(state=State.SUBMITTING, external_ids=ids))
    assert world.reasons() == ["promotion_unproven"]
    assert world.attempts() == []


def test_step_rechecks_promotion_for_the_reserved_post(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    world.store.checkpoint(delivery, Result(state=State.FAILED, external_ids={"promotion_rejected": True}))
    assert world.step_reasons(attempt, 2, prev="ok") == ["promotion_unproven"]


@pytest.mark.parametrize("make", [
    lambda s, d: s.checkpoint(d, Result(state=State.PUBLISHED)),
    lambda s, d: s.checkpoint(d, Result(state=State.UNKNOWN, error="lost")),
    lambda s, d: s.checkpoint(d, Result(state=State.FAILED, error="rejected")),
    lambda s, d: s.defer(d, at=WED + timedelta(minutes=5), error="rate limit"),
], ids=["published", "unknown", "failed", "deferred"])
def test_the_delivery_state_the_tick_writes_decides_nothing_the_guard_journal_does(world, make):
    # Rewritten 14.12 (steward decision, round 3): these tests asserted `delivery_<state>`, the old rule "a delivery the
    # tick closed is never admitted again". Now the fence of the pair is the guard journal's alone; the delivery state
    # is the tick's verdict for the operator and health. A pair that went out is shut by its attempt in the journal.
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    make(world.store, delivery)
    first = world.reserved()                                              # nothing in the journal: the state is no fence
    assert world.step(first, 1).status_code == 200
    world.report(first, [{"seq": 1, "outcome": "ok"}])
    assert world.reasons() == ["attempt_already_used"]                    # the journal's fence


def test_an_accepted_delivery_is_admitted(world):
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    world.store.checkpoint(delivery, Result(state=State.ACCEPTED))
    assert world.reserve().status_code == 200


@pytest.mark.parametrize("method,reason", [
    ("comment", "step_disabled:comment"), ("changeNickname", "method_disabled:changeNickname"),
    ("autoRepostPost", "method_disabled:autoRepostPost"),
])
def test_comments_plugs_and_identity_changes_are_off_for_factory_organisations(world, method, reason):
    assert world.reasons(method=method) == [reason]
    assert world.attempts() == []


# --- Shabbat ----------------------------------------------------------------------------------------------------

def window_of(tenant):
    verdict = shabbat_check(datetime(2026, 11, 6, 6, tzinfo=timezone.utc), tenant.shabbat_locations)
    assert verdict.allowed
    return verdict.window


@pytest.mark.parametrize("at", [datetime(2026, 11, 6, 18, tzinfo=timezone.utc), datetime(2026, 11, 7, 12, tzinfo=timezone.utc)])
def test_a_reservation_inside_the_window_is_denied(store, tenant, tmp_path, at):
    world = build_world(store, tenant, tmp_path, now=at)
    assert "shabbat_window" in world.reasons()
    assert world.attempts() == []


@pytest.mark.parametrize("offset,reason", [(-15, "shabbat_deadline"), (-1, "shabbat_deadline"),
                                           (0, "shabbat_window"), (1, "shabbat_window")])
def test_a_photo_is_denied_from_its_send_deadline(store, tenant, tmp_path, offset, reason):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset))
    assert reason in world.reasons()


@pytest.mark.parametrize("offset", [-60, -31, -16])
def test_a_photo_before_its_send_deadline_is_allowed(store, tenant, tmp_path, offset):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset))
    assert world.reserve().status_code == 200


@pytest.mark.parametrize("offset,status", [(-61, 200), (-60, 403), (-16, 403)])
def test_a_video_has_a_longer_lead(store, tenant, tmp_path, offset, status):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset), media_kind="video")
    assert world.reserve(media=[{"type": "video", "path": "/uploads/p.jpg"}]).status_code == status


@pytest.mark.parametrize("offset,status", [(-1, 403), (0, 200), (1, 200)])
def test_the_window_ends_at_its_end_minute(store, tenant, tmp_path, offset, status):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).end + timedelta(minutes=offset))
    assert world.reserve().status_code == status


@pytest.mark.parametrize("break_it,code", [
    (lambda t: setattr(t.shabbat_locations[0], "tz", "Nowhere/Land"), "shabbat_error:error_bad_tz"),
    (lambda t: setattr(t.shabbat_locations[0], "lat", 123.0), "shabbat_error:error_bad_location"),
    (lambda t: setattr(t.shabbat_locations[0], "lat", 89.9), "shabbat_error:error_no_sunset"),
])
def test_a_window_that_cannot_be_computed_is_a_deny(world, break_it, code):
    # Kyiv's place is broken after load; the platform baseline alone must not let the call through.
    break_it(world.tenant)
    reasons = world.reasons()
    assert "shabbat_unknown" in reasons and code in reasons
    assert "shabbat_window" not in reasons                    # told apart from a real Shabbat
    assert world.attempts() == []


def test_a_channel_owned_by_a_legacy_engine_is_denied(world):
    # Written directly: the handoff itself refuses a channel whose delivery is still open, as in this world.
    with world.store.db:
        world.store.db.execute("UPDATE channel SET active_publisher='legacy_autopost' WHERE tenant_slug=? AND id=?",
                               (world.tenant.slug, world.slot.channel_ids[0]))
    assert "channel_owner:legacy_autopost" in world.reasons()


# --- GET /policy/gate: Caddy forward_auth in front of Postiz (OPS-3); the table itself is tests/test_postiz_gate.py ---

POSTIZ_HOST = "postiz.test"
SABBATH = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)


@pytest.fixture
def ask(world, monkeypatch):
    """One forward_auth question, as Caddy puts it."""
    monkeypatch.setenv("CF_POSTIZ_HOSTS", POSTIZ_HOST)

    def ask(method, uri, *, at=SABBATH, host=POSTIZ_HOST, drop=(), extra=()):
        world.clock.at = at
        headers = [("X-Forwarded-Method", method), ("X-Forwarded-Host", host), ("X-Forwarded-Uri", uri)]
        return world.client.get("/policy/gate", headers=[h for h in headers if h[0] not in drop] + list(extra))
    return ask


def held(response, code="shabbat_window"):
    assert response.status_code == 503
    assert response.json() == {"verdict": "deny", "allow": False, "code": code, "reasons": ["shabbat_window"]}
    assert response.headers["X-CF-Gate-Code"] == code
    left = shabbat_check(SABBATH).resume_at - SABBATH
    assert int(response.headers["Retry-After"]) == left.total_seconds()


def broken(response, code):
    assert response.status_code == 503
    assert response.json()["allow"] is False and response.json()["code"] == code
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("method,uri", [
    ("GET", "/api/some/new/route"), ("GET", "/brand-new-page"), ("POST", "/launches"), ("PATCH", "/api/posts"),
    ("OPTIONS", "/api/posts"), ("GET", "/api/public/v1/new"), ("GET", "/cf/tg/bot"),
])
def test_forward_auth_denies_unlisted_paths_in_window(ask, method, uri):
    held(ask(method, uri), "route_unlisted")


@pytest.mark.parametrize("method,uri", [
    ("POST", "/api/copilot/chat"), ("POST", "/api/copilot/agent"), ("GET", "/api/copilot/list"),
    ("GET", "/api/copilot/thread-1/list"), ("GET", "/api/mcp"), ("POST", "/api/mcp"), ("DELETE", "/api/mcp/key-1"),
    ("POST", "/api/mcp-oauth"), ("POST", "/api/mcp-oauth-chatgpt"), ("GET", "/api/sse/key-1"),
    ("POST", "/api/message/key-1"), ("GET", "/api/.well-known/oauth-protected-resource"), ("POST", "/api/public/agent"),
    ("POST", "/api/posts/generator"), ("POST", "/API/Copilot/Chat/"),
])
def test_forward_auth_denies_agent_paths_in_window(ask, method, uri):
    held(ask(method, uri))


@pytest.mark.parametrize("method,uri", [
    # PZ-8, PZ-10 and the GET routes that call a provider
    ("POST", "/api/public/v1/upload-from-url"), ("POST", "/api/media/generate-image"),
    ("POST", "/api/media/generate-video"), ("GET", "/api/integrations/telegram/updates"),
    ("GET", "/api/integrations/social/instagram"), ("GET", "/api/analytics/integ-1?date=7"),
    ("GET", "/api/public/v1/analytics/integ-1"), ("GET", "/api/auth/oauth/GITHUB"),
    ("GET", "/api/public/stream?url=https://media.test/a.mp4"), ("POST", "/api/public/posts/post-1/comments"),
    ("GET", "/p/post-1"), ("GET", "/api/public/posts/post-1"), ("GET", "/api/integrations/list"),
    # GET routes that write, and an invitation on a page
    ("GET", "/api/notifications/list"), ("GET", "/api/posts/post-1"), ("GET", "/api/posts/group/group-1"),
    ("GET", "/launches?org=x"), ("GET", "/launches?display=week&%6frg="),
])
def test_forward_auth_denies_outbound_calls_and_writes_in_window(ask, method, uri):
    held(ask(method, uri))


@pytest.mark.parametrize("method,uri", [
    ("GET", "/"), ("GET", "/launches?display=week"), ("HEAD", "/launches"), ("GET", "/api/posts?startDate=2026-11-01"),
    ("GET", "/_next/static/chunks/app.js"), ("GET", "/uploads/2026/11/07/a%20b.jpg"),
    ("GET", "/api/public/posts/post-1/comments"), ("POST", "/cf/tg/bot-1"),
])
def test_forward_auth_allows_reading_and_intake_in_window(ask, method, uri):
    response = ask(method, uri)
    assert (response.status_code, response.content, response.headers["X-CF-Gate-Code"]) == (204, b"", "ok")


@pytest.mark.parametrize("method,uri,code", [
    ("POST", "/api/posts", "ok"), ("POST", "/api/copilot/chat", "ok"), ("GET", "/brand-new-page", "route_unlisted"),
])
def test_forward_auth_allows_everything_outside_the_window(ask, method, uri, code):
    response = ask(method, uri, at=WED)
    assert (response.status_code, response.headers["X-CF-Gate-Code"]) == (204, code)


@pytest.mark.parametrize("edge,offset,status", [("start", -1, 204), ("start", 0, 503), ("end", -1, 503), ("end", 0, 204)])
def test_forward_auth_turns_on_the_edge_minutes_of_the_window(ask, edge, offset, status):
    at = getattr(shabbat_check(WED).window, edge) + timedelta(minutes=offset)
    response = ask("POST", "/api/posts", at=at)
    assert response.status_code == status
    if status == 503:
        assert int(response.headers["Retry-After"]) == (shabbat_check(WED).window.end - at).total_seconds()


@pytest.mark.parametrize("at", [WED, SABBATH])
@pytest.mark.parametrize("header", ["X-Forwarded-Method", "X-Forwarded-Host", "X-Forwarded-Uri"])
def test_forward_auth_needs_each_header_exactly_once(ask, header, at):
    broken(ask("GET", "/launches", at=at, drop=(header,)), "bad_headers")
    same = {"X-Forwarded-Method": "GET", "X-Forwarded-Host": POSTIZ_HOST, "X-Forwarded-Uri": "/launches"}[header]
    broken(ask("GET", "/launches", at=at, extra=[(header, same)]), "bad_headers")


@pytest.mark.parametrize("at", [WED, SABBATH])
@pytest.mark.parametrize("change,code", [
    ({"uri": "/uploads/../api/posts"}, "bad_path"), ({"host": "evil.test"}, "unknown_host"),
    ({"method": "get"}, "bad_method"), ({"method": ""}, "bad_method"),
])
def test_forward_auth_refuses_malformed_input_at_any_time(ask, at, change, code):
    broken(ask(**{"method": "GET", "uri": "/launches", "at": at, **change}), code)


def test_forward_auth_without_configured_hosts_refuses(ask, monkeypatch):
    monkeypatch.setenv("CF_POSTIZ_HOSTS", " , ")
    broken(ask("GET", "/launches", at=WED), "hosts_not_configured")
    monkeypatch.delenv("CF_POSTIZ_HOSTS")
    broken(ask("GET", "/launches", at=WED), "hosts_not_configured")


def test_forward_auth_refuses_when_the_window_is_unknown(ask, places_file):
    assert ask("GET", "/launches", at=WED).status_code == 204  # the app starts with a good file, then loses it
    places_file.path.write_text("{}", encoding="utf-8")
    response = ask("GET", "/launches", at=WED)
    broken(response, "shabbat_unknown")
    assert response.json()["reasons"] == ["shabbat_error:error_no_baseline"]


def add_chicago(world):
    """A tenant without a Postiz organisation: its places count all the same."""
    other = second_tenant(world.store, world.tenant)
    other.postiz_org_id = other.postiz_api_key_ref = None
    other.shabbat_locations = [world.tenant.shabbat_locations[0].model_copy(update={
        "name": CHICAGO.name, "lat": CHICAGO.lat, "lon": CHICAGO.lon, "tz": CHICAGO.tz})]
    world.tenants = [world.tenant, other]
    return other


def test_forward_auth_waits_for_the_last_tenant(world, ask):
    add_chicago(world)
    at = datetime(2026, 11, 7, 20, tzinfo=timezone.utc)
    assert shabbat_check(at, world.tenant.shabbat_locations).allowed  # Kyiv and the platform have reopened
    response = ask("POST", "/api/posts", at=at)
    assert (response.status_code, response.json()["code"]) == (503, "shabbat_window")
    assert int(response.headers["Retry-After"]) == timedelta(hours=3, minutes=50).total_seconds()  # 23:50Z
    assert ask("GET", "/launches", at=at).status_code == 204
    assert ask("POST", "/api/posts", at=at + timedelta(hours=3, minutes=50)).status_code == 204


@pytest.mark.parametrize("break_it,code", [
    (lambda t: setattr(t.shabbat_locations[0], "tz", "Nowhere/Land"), "error_bad_tz"),
    (lambda t: setattr(t.shabbat_locations[0], "lat", 89.9), "error_no_sunset"),
    (lambda t: setattr(t, "shabbat_locations", None), "error_internal"),
])
def test_forward_auth_refuses_when_the_places_of_a_tenant_are_broken(world, ask, break_it, code):
    other = add_chicago(world)
    assert ask("GET", "/launches", at=WED).status_code == 204
    break_it(other)
    response = ask("GET", "/launches", at=WED)
    broken(response, "shabbat_unknown")
    assert response.json()["reasons"] == [f"shabbat_error:{code}"]


def test_forward_auth_refuses_when_the_clock_or_the_rules_fail(world, ask, monkeypatch):
    def fail(*args):
        raise RuntimeError("boom")
    with monkeypatch.context() as patch:
        patch.setattr("content_factory.postiz_gate.shabbat.check", fail)
        broken(ask("GET", "/launches", at=WED), "internal_error")
    headers = {"X-Forwarded-Method": "GET", "X-Forwarded-Host": POSTIZ_HOST, "X-Forwarded-Uri": "/launches"}
    broken(world.app_client(clock=fail).get("/policy/gate", headers=headers), "internal_error")


def test_forward_auth_never_repeats_the_query(ask, caplog):
    response = ask("GET", "/brand-new-page?loggedAuth=secret-token")
    held(response, "route_unlisted")
    assert "brand-new-page" in caplog.text
    assert "secret-token" not in caplog.text + response.text
    response = ask("GET", "/launches?org=secret-token")
    held(response)
    assert "secret-token" not in caplog.text + response.text + str(response.headers)


# --- the window is asked LAST: a slow read must not carry an allow across its opening -----------------------------

def slow_read_opens_the_window(monkeypatch, world, at):
    """The history read of the live rules is slow: when it returns, the decision clock stands inside the window."""
    original = Store.channel_attempts

    def slow(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        world.clock.at = at
        return result
    monkeypatch.setattr(Store, "channel_attempts", slow)


@pytest.mark.parametrize("crosses", [False, True])
def test_a_reservation_is_denied_when_a_slow_read_crosses_the_window(store, tenant, tmp_path, monkeypatch, crosses):
    start = window_of(tenant).start
    world = build_world(store, tenant, tmp_path, now=start - timedelta(hours=3))
    if not crosses:
        assert world.reserve().status_code == 200  # the same call without the slow read is allowed
        return
    slow_read_opens_the_window(monkeypatch, world, start + timedelta(minutes=1))
    assert "shabbat_window" in world.reasons()
    assert world.attempts() == []  # no reservation: nothing may go out


@pytest.mark.parametrize("crosses", [False, True])
def test_a_step_is_denied_when_a_slow_read_crosses_the_window(store, tenant, tmp_path, monkeypatch, crosses):
    start = window_of(tenant).start
    world = build_world(store, tenant, tmp_path, now=start - timedelta(hours=3))
    attempt = world.reserved()
    if not crosses:
        assert world.step(attempt, 1).status_code == 200
        return
    slow_read_opens_the_window(monkeypatch, world, start + timedelta(minutes=1))
    assert "shabbat_window" in world.step_reasons(attempt, 1)
    assert world.events()[-1]["verdict"] == "deny"


# --- state that changes between the hash and the writer lock -----------------------------------------------------

def race_in_settle(monkeypatch, change):
    """Run `change` after admit hashed the payload and before it takes the writer lock."""
    import content_factory.admission as admission
    original = admission._settle

    def settle(*args, **kwargs):
        change()
        return original(*args, **kwargs)
    monkeypatch.setattr(admission, "_settle", settle)


def test_a_channel_config_changed_between_hash_and_commit_is_not_admitted(world, monkeypatch):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)

    def change_channel():
        other = world.tenant.model_copy(deep=True)
        other.channels[0].external_id = "integ-moved"
        with Store(world.store.path) as store:
            store.register(other)
    race_in_settle(monkeypatch, change_channel)
    assert "slot_changed" in world.reasons()
    assert world.attempts() == []                                         # no reservation: nothing may go out


def test_postiz_media_relinked_between_hash_and_commit_is_not_admitted(world, monkeypatch):
    def relink():
        with Store(world.store.path) as store:                            # admit runs in its own thread: own connection
            link_post(store, world.tenant.slug, world.slot.id, world.slot.channel_ids[0], POST, ["/uploads/new.jpg"])
    race_in_settle(monkeypatch, relink)
    assert "slot_changed" in world.reasons()
    assert world.attempts() == []


# --- the contract with the real adapter -------------------------------------------------------------------------

def postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch, **options):
    world = build_world(store, tenant, tmp_path, delivery=False, linked=False, **options)
    channel = tenant.channels[0]
    monkeypatch.setenv(channel.secret_ref, ORG_KEY)
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    monkeypatch.setenv("CF_POSTIZ_API_LIMIT", "30")
    return world, FakePostiz(respx_mock, {channel.external_id: PROVIDERS[channel.type]}, WED)


def reserve_uploaded(world, fake, post):
    # Provider arguments model the last state-neutral update and carry the actual Postiz id and upload paths.
    sent = fake.requests("POST", "/posts")[-1].body["posts"][0]
    value = sent["value"][0]
    return world.reserve(settings=sent["settings"], text=value["content"],
                         facts={"id": post["id"], "state": post["state"]},
                         publish_date=post["publishDate"], integration_id=sent["integration"]["id"],
                         provider=sent["settings"]["__type"],
                         media=[{"type": "image", "path": image["path"]} for image in value["image"]])


@pytest.mark.parametrize("channel_type,kind,settings", [
    ("ig", "post", {}), ("ig", "story", {}), ("fb_page", "post", {}), ("tg_channel", "post", {}),
    ("yt", "post", {"title": "T", "type": "public"}), ("tiktok", "post", {"content_posting_method": "DIRECT_POST"}),
    ("ig", "post", {"collaborators": [{"label": "a"}]}),
])
def test_what_the_real_adapter_sends_is_what_admit_expects(store, tenant, tmp_path, respx_mock, client, monkeypatch,
                                                           channel_type, kind, settings):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch,
                                   channel_type=channel_type, kind=kind, settings=settings)

    def at_workflow_start(post):
        response = reserve_uploaded(world, fake, post)
        assert response.status_code == 200, response.text
        step = world.step(response.json()["attempt_id"], 1)
        assert step.status_code == 200, step.text

    fake.on_workflow_start = at_workflow_start
    assert tick(store, tenant, clock=world.clock, client=client).accepted == 1
    [post] = fake.posts.values()
    assert json.loads(post["settings"]) == postiz_wire_settings(channel_type, settings, kind)
    assert world.attempts() == [("send", "in_flight")]
    [delivery] = store.deliveries(tenant.slug, world.slot.id)
    assert delivery.external_ids["stage"] == "promoted"
    assert rows(store, "SELECT postiz_post_id, tenant_slug, slot_id, channel_id FROM postiz_post") == [{
        "postiz_post_id": post["id"], "tenant_slug": tenant.slug, "slot_id": world.slot.id,
        "channel_id": tenant.channels[0].id,
    }]
    assert rows(store, "SELECT asset_id, media_path FROM postiz_post_media") == [
        {"asset_id": world.asset.id, "media_path": post["image"][0]["path"]}]


def test_failed_policy_mapping_blocks_the_schedule_put(store, tenant, tmp_path, respx_mock, client, monkeypatch):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch)
    with store.db:
        store.db.execute("""CREATE TRIGGER fail_mapping BEFORE INSERT ON postiz_post
                           BEGIN SELECT RAISE(ABORT, 'mapping write failed'); END""")
    assert tick(store, tenant, clock=world.clock, client=client).unknown == 1
    [post] = fake.posts.values()
    assert fake.requests("PUT", ".*") == []
    assert reserve_uploaded(world, fake, post).json()["reasons"] == ["unknown_post"]


def test_failed_promoting_checkpoint_blocks_the_schedule_put(store, tenant, tmp_path, respx_mock, client, monkeypatch):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch)
    with store.db:
        store.db.execute("""CREATE TRIGGER fail_checkpoint BEFORE UPDATE OF external_ids ON delivery
                           WHEN json_extract(NEW.external_ids, '$.stage') = 'promoting'
                           BEGIN SELECT RAISE(ABORT, 'promoting checkpoint failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="promoting checkpoint failed"):
        tick(store, tenant, clock=world.clock, client=client)
    [post] = fake.posts.values()
    assert fake.requests("PUT", ".*") == []
    assert reserve_uploaded(world, fake, post).json()["reasons"] == ["promotion_unproven"]


def test_last_gate_refusal_revokes_promotion(store, tenant, tmp_path, respx_mock, client, monkeypatch):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch)
    tick_at = WED
    save = store.checkpoint

    def checkpoint(delivery, result):
        nonlocal tick_at
        save(delivery, result)
        if result.external_ids.get("stage") == "promoting":
            tick_at += timedelta(days=3)  # Shabbat noon: lateness is judged by the start of the tick, Shabbat by the live clock

    monkeypatch.setattr(store, "checkpoint", checkpoint)
    assert tick(store, tenant, clock=lambda: tick_at, client=client).failed == 1
    [post] = fake.posts.values()
    assert fake.requests("PUT", ".*") == []
    assert reserve_uploaded(world, fake, post).json()["reasons"] == ["promotion_unproven"]


@pytest.mark.parametrize("status,expected", [(400, State.FAILED), (502, State.UNKNOWN)])
def test_schedule_response_controls_promotion_evidence(store, tenant, tmp_path, respx_mock, client, monkeypatch,
                                                       status, expected):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch)
    fake.fail("PUT", "/status", response=httpx.Response(status, json={}), after_effect=status == 502)
    tick(store, tenant, clock=world.clock, client=client)
    [post] = fake.posts.values()
    [delivery] = store.deliveries(tenant.slug, world.slot.id)
    assert delivery.state == expected and delivery.external_ids["stage"] == "promoting"
    response = reserve_uploaded(world, fake, post)
    if status == 400:
        assert delivery.external_ids["promotion_rejected"] is True
        assert response.status_code == 403 and response.json()["reasons"] == ["promotion_unproven"]
    else:
        assert delivery.external_ids["promotion_rejected"] is False
        assert response.status_code == 200, response.text


def test_throttled_schedule_revokes_promotion_and_retries_the_linked_draft(
        store, tenant, tmp_path, respx_mock, client, monkeypatch):
    world, fake = postiz_tick_world(store, tenant, tmp_path, respx_mock, monkeypatch)
    fake.fail("PUT", "/status", response=httpx.Response(429, json={}))
    assert tick(store, tenant, clock=world.clock, client=client).deferred == 1
    [post] = fake.posts.values()
    assert reserve_uploaded(world, fake, post).json()["reasons"] == ["promotion_unproven"]
    old_paths = [image["path"] for image in post["image"]]
    world.clock.at += timedelta(minutes=3)
    assert tick(store, tenant, clock=world.clock, client=client).accepted == 1
    assert fake.workflows == [post["id"]] and fake.post_types() == ["draft", "update", "update"]
    assert [image["path"] for image in post["image"]] != old_paths
    assert reserve_uploaded(world, fake, post).status_code == 200


# --- link_post --------------------------------------------------------------------------------------------------

def test_link_post_validates_the_slot(world):
    store, tenant, slot = world.store, world.tenant.slug, world.slot
    channel = slot.channel_ids[0]
    with pytest.raises(ValueError, match="one non-empty Postiz media path"):
        link_post(store, tenant, slot.id, channel, "post-2", [])
    with pytest.raises(ValueError, match="one non-empty Postiz media path"):
        link_post(store, tenant, slot.id, channel, "post-2", [""])
    with pytest.raises(ValueError, match="does not target channel"):
        link_post(store, tenant, slot.id, "other-feed", "post-2", ["/x"])
    with pytest.raises(ValueError, match="not found"):
        link_post(store, tenant, "no-slot", channel, "post-2", ["/x"])


def test_one_postiz_post_per_slot_channel_and_per_post_id(world, store, tenant):
    slot, channel = world.slot, world.slot.channel_ids[0]
    with pytest.raises(ValueError, match="already linked to Postiz post post-1"):
        link_post(store, tenant.slug, slot.id, channel, "post-2", ["/x"])
    other = Slot(tenant_slug=tenant.slug, at=slot.at, kind="post", channel_ids=[channel], caption="b")
    store.add_slot(other)
    with pytest.raises(ValueError, match="cannot link"):
        link_post(store, tenant.slug, other.id, channel, POST, [])        # the Postiz post id is taken
    assert rows(store, "SELECT COUNT(*) AS n FROM postiz_post")[0]["n"] == 1


def test_relinking_the_same_post_replaces_its_media_paths(world):
    link_post(world.store, world.tenant.slug, world.slot.id, world.slot.channel_ids[0], POST, ["/uploads/new.jpg"])
    assert [r["media_path"] for r in rows(world.store, "SELECT media_path FROM postiz_post_media")] == ["/uploads/new.jpg"]
    assert "content_mismatch:channels.demo-feed.media[0].postiz_path" in world.reasons()
    assert world.reserve(media=[{"type": "image", "path": "/uploads/new.jpg"}]).status_code == 200
    assert [r["event"] for r in rows(world.store, "SELECT event FROM event_log WHERE event='postiz_post_linked'")] == [
        "postiz_post_linked"] * 2


def test_the_schema_keeps_tenants_apart(world, store, tenant):
    other = second_tenant(store, tenant)
    foreign = Asset(tenant_slug=other.slug, source=str(world.tmp_path / "p.jpg"), kind="photo")
    store.add_asset(foreign)
    for sql, params in [
        ("INSERT INTO postiz_post VALUES('p9',?,?,?,'t')", ("other", world.slot.id, world.slot.channel_ids[0])),
        ("INSERT INTO postiz_post_media VALUES(?,5,?,?,'/x')", (POST, tenant.slug, foreign.id)),
        # A consistent (tenant, asset) pair of ANOTHER tenant still may not hang on this tenant's post.
        ("INSERT INTO postiz_post_media VALUES(?,5,'other',?,'/x')", (POST, foreign.id)),
        ("INSERT INTO guard_event VALUES('e','t','other','o','p',?,'api','send','a','allow','[]')", (world.slot.id,)),
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'fax','send','a','allow','[]')", ()),
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'api','publish','a','allow','[]')", ()),
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'api','send','a','maybe','[]')", ()),
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'api','send','a','allow','not json')", ()),
    ]:
        with pytest.raises(sqlite3.IntegrityError), store.db:
            store.db.execute(sql, params)


def test_migration_005_upgrades_a_database_in_use(tmp_path):
    migrations = Path(__file__).parents[1] / "migrations"
    old = tmp_path / "old"
    old.mkdir()
    for path in migrations.glob("00[1-4]_*.sql"):
        shutil.copy(path, old / path.name)
    with Store(tmp_path / "factory.sqlite3") as db:
        db.migrate(old)
        with db.db:
            db.db.execute("INSERT INTO tenant(tenant_slug,name,config) VALUES('demo','Demo','{}')")
        db.migrate()
        assert [r[0] for r in db.db.execute("SELECT version FROM schema_migrations ORDER BY version")][-1] >= 12
        assert not db.db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.db.execute("SELECT COUNT(*) FROM tenant").fetchone()[0] == 1


def test_migration_012_keeps_every_guard_event(tmp_path):
    migrations = Path(__file__).parents[1] / "migrations"
    old = tmp_path / "old"
    old.mkdir()
    for path in migrations.glob("0[01][0-9]_*.sql"):
        if path.name < "012":
            shutil.copy(path, old / path.name)
    with Store(tmp_path / "factory.sqlite3") as db:
        db.migrate(old)
        with db.db:
            db.db.execute("INSERT INTO tenant(tenant_slug,name,config) VALUES('demo','Demo','{}')")
            db.db.execute("INSERT INTO guard_event VALUES('e1','t','demo','org-1','p',NULL,'api','send','a','deny','[\"x\"]')")
        db.migrate()
        assert rows(db, "SELECT id,step,reasons FROM guard_event") == [{"id": "e1", "step": "send", "reasons": '["x"]'}]
        assert db.db.execute("SELECT 1 FROM sqlite_master WHERE name='guard_event_recent'").fetchone()
        assert not db.db.execute("PRAGMA foreign_key_check").fetchall()


# --- start-up configuration fails fast --------------------------------------------------------------------------

@pytest.mark.parametrize("secret", ["", "short", "x" * 31])
def test_a_weak_platform_secret_stops_the_start(world, secret):
    with pytest.raises(ValueError, match="at least 32 bytes"):
        create_app(db_path=world.store.path, tenants=[world.tenant], secret=secret, keys=KEYS)


@pytest.mark.parametrize("keys", [{}, {"POSTIZ_KEY": ""}, {"POSTIZ_KEY": "short"}])
def test_a_missing_or_weak_organisation_key_stops_the_start(world, keys):
    with pytest.raises(ValueError, match="POSTIZ_KEY"):
        create_app(db_path=world.store.path, tenants=[world.tenant], secret=SECRET, keys=keys)


@pytest.mark.parametrize("value", [SECRET, OTHER_KEY])
def test_an_organisation_key_shared_with_the_platform_or_another_organisation_stops_the_start(world, store, tenant, value):
    other = second_tenant(store, tenant)
    with pytest.raises(ValueError, match="equals another key"):
        create_app(db_path=world.store.path, tenants=[tenant, other], secret=SECRET,
                   keys={"POSTIZ_KEY": value, "OTHER_POSTIZ_KEY": OTHER_KEY} if value == SECRET
                   else {"POSTIZ_KEY": OTHER_KEY, "OTHER_POSTIZ_KEY": OTHER_KEY})


@pytest.mark.parametrize("org", ["platform", "cf-health-probe"])
def test_reserved_key_ids_cannot_be_an_organisation(world, org):
    world.tenant.postiz_org_id = org
    with pytest.raises(ValueError, match="reserved"):
        create_app(db_path=world.store.path, tenants=[world.tenant], secret=SECRET, keys=KEYS)


def test_two_tenants_cannot_share_an_organisation(world, store, tenant):
    other = tenant.model_copy(deep=True)
    other.slug = "other"                                                  # same Postiz organisation, other tenant
    with pytest.raises(ValueError, match="belongs to two tenants"):
        create_app(db_path=world.store.path, tenants=[tenant, other], secret=SECRET, keys=KEYS)


def test_app_from_env(monkeypatch, tmp_path):
    from content_factory.api.policy import app_from_env
    root = tmp_path / "tenants"
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", root / "demo")
    monkeypatch.setenv("CF_TENANTS_ROOT", str(root))
    monkeypatch.setenv("CF_DB", str(tmp_path / "f.sqlite3"))
    monkeypatch.delenv("CF_POLICY_HMAC_SECRET", raising=False)
    monkeypatch.delenv("POSTIZ_KEY", raising=False)
    with pytest.raises(ValueError, match="no tenant under"):               # the demo tenant has no Postiz organisation
        app_from_env()
    config = root / "demo/tenant.yaml"
    config.write_text(config.read_text().rstrip("\n") + "\npostiz_org_id: org-1\npostiz_api_key_ref: POSTIZ_KEY\n")
    with pytest.raises(ValueError, match="at least 32 bytes"):             # and no secret: refuses to start
        app_from_env()
    monkeypatch.setenv("CF_POLICY_HMAC_SECRET", SECRET)
    with pytest.raises(ValueError, match="POSTIZ_KEY"):                    # and no organisation key: refuses too
        app_from_env()
    monkeypatch.setenv("POSTIZ_KEY", ORG_KEY)
    assert app_from_env().routes
    (root / "demo").rename(root / "renamed")
    with pytest.raises(ValueError, match="differs from directory name"):
        app_from_env()
