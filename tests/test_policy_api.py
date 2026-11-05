"""POST /policy/admit (PLAN-PLATFORM 7.5, T1.5): signed, fail-closed, one-shot, recomputes the approved hash."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
import hashlib
from itertools import count
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import threading

from fastapi.testclient import TestClient
import httpx
import pytest

from content_factory.admission import AdmitRequest, decide, link_post, postiz_wire_settings
from content_factory.api.policy import create_app, sign_request, sign_response
from content_factory.models import ActivePublisher, Asset, Result, Slot, State
from content_factory.publishers.postiz import PROVIDERS, PostizPublisher
from content_factory.shabbat import check as shabbat_check
from content_factory.storage import Store, Via
from postiz_fake import FakePostiz

SECRET = "k" * 40
ORG = "org-1"
POST = "post-1"
PHOTO = b"approved-photo-bytes"
PHOTO_SHA = hashlib.sha256(PHOTO).hexdigest()
WED = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)  # Wednesday noon UTC: far from any Shabbat window
BASE = "https://postiz.test/api/public/v1"


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def rows(store, sql, *params):
    return [dict(r) for r in store.db.execute(sql, params)]


@dataclass
class World:
    store: Store
    tenant: object
    slot: Slot
    asset: Asset
    clock: Clock
    tmp_path: Path
    ops: object = field(default_factory=lambda: count(1), init=False, repr=False)

    @cached_property
    def client(self) -> TestClient:
        return TestClient(create_app(db_path=self.store.path, tenants=[self.tenant], secret=SECRET, clock=self.clock))

    def body(self, **changes) -> dict:
        # Every call is a new mutation unless a test pins op_id: repeating an op_id is what a blind retry looks like.
        body = {"org_id": ORG, "post_id": POST, "integration_id": "integ-1", "step": "send", "attempt_id": "att-1",
                "op_id": f"op-{next(self.ops)}", "path": "api", "text": "Hello",
                "media": [{"path": "/uploads/p.jpg", "sha256": PHOTO_SHA}],
                "settings": {"__type": "instagram", "post_type": "post"}, "publish_date": self.slot.at.isoformat()}
        return {**body, **changes}

    def post(self, body=None, *, raw: bytes | None = None, nonce: str | None = None, timestamp: int | None = None,
             secret: str = SECRET, drop: tuple[str, ...] = (), client: TestClient | None = None) -> httpx.Response:
        content = raw if raw is not None else json.dumps(self.body() if body is None else body).encode()
        nonce = nonce or secrets.token_hex(12)
        stamp = int(self.clock().timestamp()) if timestamp is None else timestamp
        headers = {"X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce,
                   "X-CF-Signature": sign_request(secret, timestamp=stamp, nonce=nonce, method="POST",
                                                  path="/policy/admit", body=content)}
        for name in drop:
            del headers[name]
        response = (client or self.client).post("/policy/admit", content=content, headers=headers)
        response.nonce = nonce
        return response

    def admit(self, **changes) -> httpx.Response:
        """A correctly signed call. Every answer to an authentic call must carry a valid, nonce-bound signature."""
        response = self.post(self.body(**changes))
        assert response.json()["allow"] is (response.status_code == 200)
        if response.status_code != 413:
            expected = sign_response(SECRET, nonce=response.nonce, status=response.status_code, body=response.content)
            assert response.headers["X-CF-Response-Signature"] == expected
        return response

    def reasons(self, **changes) -> list[str]:
        response = self.admit(**changes)
        assert response.status_code == 403, response.text
        return response.json()["reasons"]

    def attempts(self) -> list[tuple[str, str, str]]:
        return [(r["attempt_id"], r["step"], r["state"]) for r in rows(
            self.store, "SELECT attempt_id,step,state FROM attempt ORDER BY created_at,attempt_id")]

    def events(self) -> list[dict]:
        return [{**r, "reasons": json.loads(r["reasons"])} for r in rows(self.store, "SELECT * FROM guard_event ORDER BY ts,rowid")]


def build_world(store, tenant, tmp_path, *, now=WED, channel_type="ig", kind="post", settings=None, delivery=True,
                media=True, media_kind="photo") -> World:
    tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG, "POSTIZ_KEY"
    channel = tenant.channels[0]
    channel.type, channel.publisher, channel.external_id = channel_type, "postiz", "integ-1"
    channel.secret_ref, channel.settings = "POSTIZ_KEY", settings or {}
    store.register(tenant)
    photo = tmp_path / "p.jpg"
    photo.write_bytes(PHOTO)
    asset = Asset(tenant_slug=tenant.slug, source=str(photo), kind=media_kind)
    if media:
        store.add_asset(asset)
    slot = Slot(tenant_slug=tenant.slug, at=now - timedelta(minutes=5), kind=kind, channel_ids=[channel.id],
                caption="Hello", media_ids=[asset.id] if media else [])
    store.add_slot(slot)
    link_post(store, tenant.slug, slot.id, channel.id, POST, ["/uploads/p.jpg"] if media else [])
    if delivery:
        store.begin_delivery(slot, channel.id, at=now)
    return World(store, tenant, slot, asset, Clock(now), tmp_path)


@pytest.fixture
def world(store, tenant, tmp_path):
    return build_world(store, tenant, tmp_path)


def second_tenant(store, tenant, slug="other", org="org-2"):
    other = tenant.model_copy(deep=True)
    other.slug, other.postiz_org_id, other.postiz_api_key_ref = slug, org, "OTHER_POSTIZ_KEY"
    other.channels[0].id, other.channels[0].external_id, other.channels[0].secret_ref = (
        f"{slug}-feed", "integ-2", "OTHER_POSTIZ_KEY")
    store.register(other)
    return other


# --- the happy path and what it leaves behind -------------------------------------------------------------------

def test_allow_is_journaled_before_the_guard_can_act(world):
    response = world.admit()
    assert response.status_code == 200
    body = response.json()
    assert (body["code"], body["reasons"], body["tenant"], body["slot_id"], body["attempt_id"]) == (
        "ok", [], world.tenant.slug, world.slot.id, "att-1")
    assert body["content_hash"] == world.store.content_hash(world.slot)
    assert world.attempts() == [("att-1", "send", "sent")]
    [event] = world.events()
    assert (event["verdict"], event["reasons"], event["path"], event["postiz_org_id"], event["slot_id"]) == (
        "allow", [], "api", ORG, world.slot.id)


def test_recomputed_hash_equals_the_approved_hash(world):
    world.tenant.approval.mode = "manual"
    record = world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    response = world.admit()
    assert response.status_code == 200
    assert response.json()["content_hash"] == record.content_hash


def test_a_fresh_second_of_the_same_minute_is_the_same_date(world):
    assert world.admit(publish_date=(world.slot.at + timedelta(seconds=41, milliseconds=7)).isoformat()).status_code == 200


def test_admit_does_not_take_the_tick_lock(world):
    # The tick holds this lock while it publishes, and Postiz calls admit in the middle of that publish.
    with world.store.lock():
        assert world.admit().status_code == 200


# --- authentication ---------------------------------------------------------------------------------------------

def refused(world, response):
    assert response.status_code == 401
    assert response.json()["allow"] is False and response.json()["code"] == "unauthorized"
    assert "X-CF-Response-Signature" not in response.headers
    assert world.attempts() == [] and world.events() == []
    assert rows(world.store, "SELECT * FROM policy_nonce") == []


def test_wrong_secret_is_refused(world):
    refused(world, world.post(secret="x" * 40))


def test_tampered_body_is_refused(world):
    body = json.dumps(world.body()).encode()
    nonce = secrets.token_hex(12)
    stamp = int(world.clock().timestamp())
    signature = sign_request(SECRET, timestamp=stamp, nonce=nonce, method="POST", path="/policy/admit", body=body)
    response = world.client.post("/policy/admit", content=body.replace(b"Hello", b"Hullo"), headers={
        "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": signature})
    refused(world, response)


def test_signature_for_another_endpoint_is_refused(world):
    content = json.dumps(world.body()).encode()
    nonce, stamp = secrets.token_hex(12), int(world.clock().timestamp())
    signature = sign_request(SECRET, timestamp=stamp, nonce=nonce, method="POST", path="/policy/other", body=content)
    refused(world, world.client.post("/policy/admit", content=content, headers={
        "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": signature}))


@pytest.mark.parametrize("header", ["X-CF-Timestamp", "X-CF-Nonce", "X-CF-Signature"])
def test_missing_auth_header_is_refused(world, header):
    refused(world, world.post(drop=(header,)))


@pytest.mark.parametrize("offset", [-61, 61, -3600, 86400])
def test_stale_or_future_timestamp_is_refused(world, offset):
    refused(world, world.post(timestamp=int(world.clock().timestamp()) + offset))


@pytest.mark.parametrize("nonce", ["short", "x" * 65, "has space in it!!!"])
def test_malformed_nonce_is_refused(world, nonce):
    refused(world, world.post(nonce=nonce))


def test_a_replayed_request_is_refused(world):
    nonce = secrets.token_hex(12)
    first = world.post(nonce=nonce)
    assert first.status_code == 200
    second = world.post(nonce=nonce)
    assert second.status_code == 401 and second.json()["allow"] is False
    assert world.attempts() == [("att-1", "send", "sent")]


def test_old_nonces_are_pruned(world):
    nonce = secrets.token_hex(12)
    assert world.post(nonce=nonce).status_code == 200
    world.clock.at += timedelta(seconds=300)
    world.post()  # any later call prunes nonces older than twice the freshness window
    assert rows(world.store, "SELECT nonce FROM policy_nonce WHERE nonce=?", nonce) == []


def test_the_response_signature_is_bound_to_the_request(world):
    response = world.admit()
    other = sign_response(SECRET, nonce=secrets.token_hex(12), status=200, body=response.content)
    assert response.headers["X-CF-Response-Signature"] != other


# --- malformed requests -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("change", [
    {"extra": 1}, {"step": "publish"}, {"path": "carrier-pigeon"}, {"publish_date": "2026-11-04T11:55:00"},
    {"media": [{"path": "/x", "sha256": "ABC"}]}, {"org_id": ""}, {"attempt_id": ""}, {"text": None},
    {"op_id": ""}, {"op_id": "has space"}, {"op_id": "x" * 129}, {"op_id": None},
])
def test_malformed_body_is_a_signed_400_and_writes_nothing(world, change):
    response = world.post({**world.body(), **change})
    assert response.status_code == 400 and response.json()["allow"] is False
    assert response.headers["X-CF-Response-Signature"]
    assert world.attempts() == [] and world.events() == []


def test_a_request_without_op_id_is_a_400(world):
    body = world.body()
    del body["op_id"]                                                    # a client that does not name its mutation
    response = world.post(body)
    assert response.status_code == 400 and response.json()["allow"] is False
    assert world.attempts() == []


def test_not_json_is_a_400(world):
    response = world.post(raw=b"not json")
    assert response.status_code == 400 and response.json()["allow"] is False


def test_oversized_body_is_refused(world):
    response = world.post(raw=b"{" + b" " * (300 * 1024) + b"}")
    assert response.status_code == 413 and response.json()["allow"] is False


def chunks(payload: bytes, size: int = 4096):
    for start in range(0, len(payload), size):
        yield payload[start:start + size]


def test_a_chunked_body_is_capped_while_it_arrives(world):
    # No Content-Length, so only the stream can be counted; nothing is authenticated at this point.
    response = world.client.post("/policy/admit", content=chunks(b"{" + b" " * (300 * 1024) + b"}"),
                                 headers={"X-CF-Timestamp": "1", "X-CF-Nonce": "n" * 16, "X-CF-Signature": "0" * 64})
    assert response.status_code == 413 and response.json()["allow"] is False
    assert world.attempts() == [] and rows(world.store, "SELECT * FROM policy_nonce") == []


def test_a_signed_chunked_body_is_admitted(world):
    content = json.dumps(world.body()).encode()
    nonce, stamp = secrets.token_hex(12), int(world.clock().timestamp())
    signature = sign_request(SECRET, timestamp=stamp, nonce=nonce, method="POST", path="/policy/admit", body=content)
    response = world.client.post("/policy/admit", content=chunks(content, 50), headers={
        "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": signature})
    assert response.status_code == 200


# --- fail closed ------------------------------------------------------------------------------------------------

def answered_deny_for_an_error(world, response):
    assert response.status_code == 503
    assert response.json() == {"allow": False, "code": "unavailable", "reasons": ["internal_error"]}
    assert response.headers["X-CF-Response-Signature"]


def test_database_error_is_a_deny(world):
    with world.store.db:
        world.store.db.execute("DROP TABLE attempt")
    answered_deny_for_an_error(world, world.post())


def test_a_journal_that_cannot_be_written_allows_nothing(world):
    # The allow and its audit row commit together: if the audit cannot be written, no `sent` row survives either.
    with world.store.db:
        world.store.db.execute("DROP TABLE guard_event")
    answered_deny_for_an_error(world, world.post())
    assert world.attempts() == []


def test_unreadable_database_is_a_deny(world, tmp_path):
    bad = tmp_path / "garbage.sqlite3"
    bad.write_bytes(b"this is not a database" * 200)
    client = TestClient(create_app(db_path=bad, tenants=[world.tenant], secret=SECRET, clock=world.clock))
    answered_deny_for_an_error(world, world.post(client=client))


def test_unmigrated_database_is_a_deny(world, tmp_path):
    with Store(tmp_path / "empty.sqlite3"):
        pass
    client = TestClient(create_app(db_path=tmp_path / "empty.sqlite3", tenants=[world.tenant], secret=SECRET,
                                   clock=world.clock))
    answered_deny_for_an_error(world, world.post(client=client))


def test_a_bug_in_the_decision_is_a_deny(world, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bug")
    monkeypatch.setattr("content_factory.api.policy.decide", boom)
    answered_deny_for_an_error(world, world.post())


def test_a_broken_clock_is_a_deny_not_an_allow(world):
    # decide() compares the clock with aware datetimes; a naive clock must never end in an allow.
    world.clock.at = world.clock.at.replace(tzinfo=None)
    response = world.post(timestamp=int(world.clock.at.timestamp()))
    assert response.status_code != 200 and response.json()["allow"] is False


# --- who the post belongs to ------------------------------------------------------------------------------------

def test_unknown_post_is_denied_and_creates_no_attempt(world):
    assert world.reasons(post_id="native-ui-post") == ["unknown_post"]
    assert world.attempts() == []
    [event] = world.events()
    assert (event["verdict"], event["tenant_slug"], event["slot_id"], event["postiz_post_id"]) == (
        "deny", world.tenant.slug, None, "native-ui-post")


def test_unknown_organisation_is_denied(world):
    assert world.reasons(org_id="org-stranger") == ["unknown_org"]
    [event] = world.events()
    assert (event["tenant_slug"], event["postiz_org_id"]) == (None, "org-stranger")


def test_a_post_of_another_tenant_is_denied(world, store, tenant):
    other = second_tenant(store, tenant)
    client = TestClient(create_app(db_path=store.path, tenants=[tenant, other], secret=SECRET, clock=world.clock))
    response = world.post(world.body(org_id="org-2"), client=client)   # org-2's key, org-1's post
    assert response.status_code == 403 and response.json()["reasons"] == ["post_tenant_mismatch"]
    assert world.attempts() == []
    assert rows(store, "SELECT tenant_slug,slot_id FROM guard_event")[0] == {"tenant_slug": "other", "slot_id": None}


def test_a_media_link_that_no_longer_matches_the_slot_is_denied(world):
    with world.store.db:
        world.store.db.execute("DELETE FROM postiz_post_media")
    reasons = world.reasons()
    assert "media_link_stale" in reasons and "content_mismatch:channels.demo-feed.media[0].postiz_path" in reasons


# --- the guard's view against the approved payload --------------------------------------------------------------

@pytest.mark.parametrize("change,reason", [
    ({"text": "Hello!"}, "content_mismatch:channels.demo-feed.text"),
    ({"publish_date": "2026-11-04T11:56:00+00:00"}, "content_mismatch:when_utc"),
    ({"integration_id": "integ-other"}, "content_mismatch:channels.demo-feed.config.external_id"),
    ({"settings": {"__type": "instagram", "post_type": "story"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "instagram"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "instagram", "post_type": "post", "collaborators": ["x"]}},
     "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"settings": {"__type": "facebook", "post_type": "post"}}, "content_mismatch:channels.demo-feed.config.settings.unverified_wire_settings"),
    ({"media": [{"path": "/uploads/other.jpg", "sha256": PHOTO_SHA}]}, "content_mismatch:channels.demo-feed.media[0].postiz_path"),
    ({"media": [{"path": "/uploads/p.jpg", "sha256": "0" * 64}]}, "content_mismatch:channels.demo-feed.media[0].sha256"),
    ({"media": [{"path": "/uploads/p.jpg"}]}, "content_mismatch:channels.demo-feed.media[0].sha256"),
    ({"media": []}, "content_mismatch:channels.demo-feed.media"),
    ({"media": [{"path": "/uploads/p.jpg", "sha256": PHOTO_SHA}, {"path": "/uploads/x.jpg", "sha256": PHOTO_SHA}]},
     "content_mismatch:channels.demo-feed.media"),
])
def test_an_edit_made_in_postiz_is_caught(world, change, reason):
    assert reason in world.reasons(**change)
    assert world.attempts() == [("att-1", "send", "denied")]


def test_an_edit_in_postiz_after_approval_breaks_the_approval_hash(world):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    reasons = world.reasons(text="Hello, edited in the Postiz editor")
    assert "approval_hash_mismatch" in reasons and "content_mismatch:channels.demo-feed.text" in reasons


def test_the_reasons_never_contain_the_content(world):
    reasons = world.reasons(text="secret launch text")
    assert all("secret launch text" not in r for r in reasons)


# --- approval and planner limits --------------------------------------------------------------------------------

def test_without_approval_is_denied_and_with_approval_is_allowed(world):
    world.tenant.approval.mode = "manual"
    assert "policy:approval required for current version" in world.reasons()
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    assert world.admit(attempt_id="att-2").status_code == 200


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


def test_a_cancelled_or_missed_slot_is_denied(world):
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


@pytest.mark.parametrize("make,state", [
    (lambda s, d: s.checkpoint(d, Result(state=State.PUBLISHED)), "published"),
    (lambda s, d: s.checkpoint(d, Result(state=State.UNKNOWN, error="lost")), "unknown"),
    (lambda s, d: s.checkpoint(d, Result(state=State.FAILED, error="rejected")), "failed"),
])
def test_a_finished_delivery_is_never_admitted_again(world, make, state):
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    make(world.store, delivery)
    assert f"delivery_{state}" in world.reasons()


def test_a_deferred_delivery_is_not_admitted(world):
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    world.store.defer(delivery, at=WED + timedelta(minutes=5), error="rate limit")
    assert "delivery_deferred" in world.reasons()


def test_an_accepted_delivery_is_admitted(world):
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    world.store.checkpoint(delivery, Result(state=State.ACCEPTED))
    assert world.admit().status_code == 200


def test_comments_are_off_for_factory_organisations(world):
    assert world.reasons(step="comment") == ["step_disabled:comment"]


# --- one-shot attempts ------------------------------------------------------------------------------------------

def test_a_second_attempt_is_never_admitted_after_the_first_began(world):
    assert world.admit(attempt_id="att-1").status_code == 200
    assert "attempt_in_effect" in world.reasons(attempt_id="att-2")
    assert world.attempts() == [("att-1", "send", "sent"), ("att-2", "send", "denied")]


def test_the_distinct_mutations_of_one_attempt_are_each_admitted(world):
    for index in range(3):                                               # three album items, one attempt
        assert world.admit(attempt_id="att-1", op_id=f"item:{index}").status_code == 200
    assert world.attempts() == [("att-1", "send", "sent")]
    assert [r["op_id"] for r in rows(world.store, "SELECT op_id FROM attempt_op ORDER BY rowid")] == [
        "item:0", "item:1", "item:2"]


def test_a_repeat_of_an_allowed_mutation_is_refused_and_the_attempt_becomes_unknown(world):
    # Lost response, provider 500 or a retry loop: the factory cannot know the first try took no effect.
    assert world.admit(op_id="item:0").status_code == 200
    assert "op_repeated" in world.reasons(op_id="item:0")
    assert world.attempts() == [("att-1", "send", "unknown")]
    assert "attempt_closed" in world.reasons(op_id="item:1")             # and the rest of the attempt stays closed
    assert "attempt_in_effect" in world.reasons(attempt_id="att-2", op_id="item:0")
    assert len(rows(world.store, "SELECT * FROM attempt_op")) == 1


def test_a_refused_mutation_is_not_recorded_as_allowed(world):
    assert "content_mismatch:channels.demo-feed.text" in world.reasons(op_id="item:0", text="edited")
    assert rows(world.store, "SELECT * FROM attempt_op") == []
    assert world.admit(attempt_id="att-2", op_id="item:0").status_code == 200   # a denial proves no effect


def test_the_same_mutation_asked_twice_at_once_is_admitted_once(world):
    count = 8
    barrier = threading.Barrier(count)
    outcomes, failures = [], []

    def worker():
        request = AdmitRequest.model_validate(world.body(op_id="item:0"))
        try:
            with Store(world.store.path) as store:
                barrier.wait(timeout=30)
                outcomes.append(decide(store, {ORG: world.tenant}, request, world.clock))
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not failures, failures
    assert [d.allow for d in outcomes].count(True) == 1
    assert all("op_repeated" in d.reasons for d in outcomes if not d.allow)
    assert len(rows(world.store, "SELECT * FROM attempt_op")) == 1


def test_finalize_needs_the_send_of_the_same_attempt(world):
    assert "finalize_without_send" in world.reasons(step="finalize", attempt_id="att-0")  # nothing was sent at all
    assert world.admit(step="send", attempt_id="att-1").status_code == 200
    assert "finalize_without_send" in world.reasons(step="finalize", attempt_id="att-2")  # another attempt's send
    assert world.admit(step="finalize", attempt_id="att-1").status_code == 200
    assert sorted(world.attempts()) == [("att-0", "finalize", "denied"), ("att-1", "finalize", "sent"),
                                        ("att-1", "send", "sent"), ("att-2", "finalize", "denied")]


def test_a_send_in_doubt_stops_every_other_step_of_the_post(world):
    # The review scenario: send allowed, then refused mid-way (the text was edited in Postiz) -> unknown.
    assert world.admit(step="send").status_code == 200
    assert "content_mismatch:channels.demo-feed.text" in world.reasons(step="send", text="edited")
    assert ("att-1", "send", "unknown") in world.attempts()
    for attempt_id in ("att-1", "att-2"):                                 # with the old and with a new attempt id
        reasons = world.reasons(step="finalize", attempt_id=attempt_id)
        assert "post_unknown" in reasons, reasons
    assert [state for _, step, state in world.attempts() if step == "finalize"] == ["denied", "denied"]


def test_a_refused_finalize_makes_the_sent_step_of_its_attempt_unknown(store, tenant, tmp_path):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=40))
    assert world.admit(step="send").status_code == 200
    world.clock.at = window.start + timedelta(minutes=1)                  # the window opens between send and finalize
    assert "shabbat_window" in world.reasons(step="finalize")
    assert sorted(world.attempts()) == [("att-1", "finalize", "denied"), ("att-1", "send", "unknown")]
    world.clock.at = window.end + timedelta(minutes=5)
    assert "post_unknown" in world.reasons(step="finalize", attempt_id="att-2")


def test_a_denied_continuation_makes_the_attempt_unknown_and_closes_it(world):
    assert world.admit().status_code == 200
    world.tenant.schedule.daily_caps["post"] = 0                        # the world changed between two steps
    assert "policy:daily cap: post" in world.reasons()
    assert world.attempts() == [("att-1", "send", "unknown")]
    world.tenant.schedule.daily_caps["post"] = 10
    assert "attempt_closed" in world.reasons(attempt_id="att-1")         # no more steps of a partial attempt
    assert "attempt_in_effect" in world.reasons(attempt_id="att-2")      # and no automatic second attempt


def test_a_denied_attempt_id_cannot_be_reused(world):
    world.tenant.schedule.daily_caps["post"] = 0
    assert "policy:daily cap: post" in world.reasons()
    world.tenant.schedule.daily_caps["post"] = 10
    assert "attempt_denied" in world.reasons()
    assert world.admit(attempt_id="att-2").status_code == 200           # a denial proves no effect: a new attempt may go


def test_only_a_proven_no_effect_frees_the_step(world):
    assert world.admit(attempt_id="att-1").status_code == 200
    with world.store.db:
        world.store.db.execute("UPDATE attempt SET state='denied' WHERE attempt_id='att-1'")  # reconciler proved it
    assert world.admit(attempt_id="att-2").status_code == 200


def test_reserved_attempts_of_another_writer_do_not_block_but_are_settled(world):
    with world.store.db:
        world.store.db.execute("""INSERT INTO attempt VALUES(?,?,?,?,?,?,?,?,?)""", (
            world.tenant.slug, world.slot.id, world.slot.channel_ids[0], "att-0", POST, "send", "reserved",
            "2026-11-04T11:00:00+00:00", "2026-11-04T11:00:00+00:00"))
    assert world.admit(attempt_id="att-0").status_code == 200
    assert world.attempts() == [("att-0", "send", "sent")]


def test_concurrent_attempts_admit_exactly_one(world):
    count = 8
    barrier = threading.Barrier(count)
    outcomes, failures = [], []

    def worker(index):
        request = AdmitRequest.model_validate(world.body(attempt_id=f"race-{index}"))
        try:
            with Store(world.store.path) as store:
                barrier.wait(timeout=30)
                outcomes.append(decide(store, {ORG: world.tenant}, request, world.clock))
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            failures.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not failures, failures
    assert sorted(d.allow for d in outcomes) == [False] * (count - 1) + [True]
    assert [s for _, _, s in world.attempts()].count("sent") == 1
    assert all("attempt_in_effect" in d.reasons for d in outcomes if not d.allow)


# --- Shabbat ----------------------------------------------------------------------------------------------------

def window_of(tenant):
    verdict = shabbat_check(datetime(2026, 11, 6, 6, tzinfo=timezone.utc), tenant.shabbat_locations)
    assert verdict.allowed
    return verdict.window


@pytest.mark.parametrize("at", [datetime(2026, 11, 6, 18, tzinfo=timezone.utc), datetime(2026, 11, 7, 12, tzinfo=timezone.utc)])
def test_admit_denies_inside_window(store, tenant, tmp_path, at):
    world = build_world(store, tenant, tmp_path, now=at)
    assert "shabbat_window" in world.reasons()
    assert world.attempts() == [("att-1", "send", "denied")]


@pytest.mark.parametrize("offset,reason", [(-15, "shabbat_deadline"), (-1, "shabbat_deadline"),
                                           (0, "shabbat_window"), (1, "shabbat_window")])
def test_a_photo_is_denied_from_its_send_deadline(store, tenant, tmp_path, offset, reason):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset))
    assert reason in world.reasons()


@pytest.mark.parametrize("offset", [-60, -31, -16])
def test_a_photo_before_its_send_deadline_is_allowed(store, tenant, tmp_path, offset):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset))
    assert world.admit().status_code == 200


@pytest.mark.parametrize("offset,status", [(-61, 200), (-60, 403), (-16, 403)])
def test_a_video_has_a_longer_lead(store, tenant, tmp_path, offset, status):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).start + timedelta(minutes=offset), media_kind="video")
    assert world.admit().status_code == status


@pytest.mark.parametrize("offset,status", [(-1, 403), (0, 200), (1, 200)])
def test_the_window_ends_at_its_end_minute(store, tenant, tmp_path, offset, status):
    world = build_world(store, tenant, tmp_path, now=window_of(tenant).end + timedelta(minutes=offset))
    assert world.admit().status_code == status


def test_the_window_that_starts_between_two_steps_stops_the_next_step(store, tenant, tmp_path):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=40))
    assert world.admit().status_code == 200                              # first HTTP of the step, before the window
    world.clock.at = window.start + timedelta(minutes=1)                  # the next HTTP of the same activity
    assert "shabbat_window" in world.reasons()
    assert world.attempts() == [("att-1", "send", "unknown")]             # partial: never retried automatically
    world.clock.at = window.end + timedelta(minutes=1)
    assert "attempt_closed" in world.reasons()


@pytest.mark.parametrize("media_kind,lead", [("photo", 15), ("video", 60)])
def test_a_later_upload_of_the_same_attempt_keeps_the_send_deadline(store, tenant, tmp_path, media_kind, lead):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=lead + 1), media_kind=media_kind)
    assert world.admit(op_id="item:0").status_code == 200                # the first upload starts before the deadline
    world.clock.at = window.start - timedelta(minutes=lead - 1)           # the next album item would start after it
    assert "shabbat_deadline" in world.reasons(op_id="item:1")
    assert world.attempts() == [("att-1", "send", "unknown")]             # partial: stopped, never retried


def test_finalize_is_checked_against_the_window_not_the_send_lead(store, tenant, tmp_path):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=70), media_kind="video")
    assert world.admit(step="send").status_code == 200                   # the video upload began before its 60 min lead
    world.clock.at = window.start - timedelta(minutes=30)                 # processing took long: inside the lead now
    assert world.admit(step="finalize").status_code == 200                # publishing what was uploaded is not an upload
    world.clock.at = window.start
    assert "shabbat_window" in world.reasons(step="finalize", op_id="again")


@pytest.mark.parametrize("break_it,code", [
    (lambda t: setattr(t.shabbat_locations[0], "tz", "Nowhere/Land"), "shabbat_error:error_bad_tz"),
    (lambda t: setattr(t.shabbat_locations[0], "lat", 123.0), "shabbat_error:error_bad_location"),
    (lambda t: setattr(t.shabbat_locations[0], "lat", 89.9), "shabbat_error:error_no_sunset"),
])
def test_admit_denies_when_window_cannot_be_computed(world, break_it, code):
    # Kyiv's place is broken after load; the platform baseline alone must not let the call through.
    break_it(world.tenant)
    reasons = world.reasons()
    assert "shabbat_unknown" in reasons and code in reasons
    assert "shabbat_window" not in reasons                    # told apart from a real Shabbat
    assert world.attempts() == [("att-1", "send", "denied")]


def test_a_channel_owned_by_a_legacy_engine_is_denied(world):
    world.store.set_active_publisher(world.tenant.slug, world.slot.channel_ids[0], ActivePublisher.LEGACY_AUTOPOST,
                                     expected=ActivePublisher.FACTORY)
    assert "channel_owner:legacy_autopost" in world.reasons()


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
    assert world.attempts() == [("att-1", "send", "denied")]              # no `sent` row: nothing may go out


def test_postiz_media_relinked_between_hash_and_commit_is_not_admitted(world, monkeypatch):
    def relink():
        with Store(world.store.path) as store:                            # admit runs in its own thread: own connection
            link_post(store, world.tenant.slug, world.slot.id, world.slot.channel_ids[0], POST, ["/uploads/new.jpg"])
    race_in_settle(monkeypatch, relink)
    assert "slot_changed" in world.reasons()
    assert world.attempts() == [("att-1", "send", "denied")]


# --- the contract with the real adapter -------------------------------------------------------------------------

@pytest.mark.parametrize("channel_type,kind,settings", [
    ("ig", "post", {}), ("ig", "story", {}), ("fb_page", "post", {}), ("tg_channel", "post", {}),
    ("yt", "post", {"title": "T", "type": "public"}), ("tiktok", "post", {"content_posting_method": "DIRECT_POST"}),
    ("ig", "post", {"collaborators": [{"label": "a"}]}),
])
def test_what_the_real_adapter_sends_is_what_admit_expects(store, tenant, tmp_path, respx_mock, client,
                                                           channel_type, kind, settings):
    world = build_world(store, tenant, tmp_path, channel_type=channel_type, kind=kind, settings=settings, delivery=False)
    channel = tenant.channels[0]
    delivery = store.begin_delivery(world.slot, channel.id, at=WED)
    fake = FakePostiz(respx_mock, {channel.external_id: PROVIDERS[channel_type]}, WED)
    PostizPublisher(client, "key", "https://postiz.test", gate=lambda: None, checkpoint=lambda result: None).publish(
        delivery, world.slot, channel, store.media(world.slot))
    # Postiz promotes the post exactly as the last state-neutral update left it: that is what its guard will read.
    sent = fake.requests("POST", "/posts")[-1].body["posts"][0]
    assert sent["settings"] == postiz_wire_settings(channel_type, settings, kind)
    paths = [i["path"] for i in sent["value"][0]["image"]]
    # Until the adapter links the post itself (DEBT), the test links what the adapter uploaded.
    link_post(store, tenant.slug, world.slot.id, channel.id, POST, paths)
    response = world.admit(settings=sent["settings"], text=sent["value"][0]["content"], integration_id=sent["integration"]["id"],
                           media=[{"path": path, "sha256": PHOTO_SHA} for path in paths])
    assert response.status_code == 200, response.text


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
    assert world.admit(media=[{"path": "/uploads/new.jpg", "sha256": PHOTO_SHA}], attempt_id="att-2").status_code == 200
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
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'api','send','a','maybe','[]')", ()),
        ("INSERT INTO guard_event VALUES('e','t',NULL,'o','p',NULL,'api','send','a','allow','not json')", ()),
    ]:
        with pytest.raises(sqlite3.IntegrityError), store.db:
            store.db.execute(sql, params)


def test_the_op_journal_is_append_only_and_tied_to_its_tenant(world):
    world.admit(op_id="item:0")
    for sql, params in [
        ("UPDATE attempt_op SET op_id='item:9'", ()),
        ("DELETE FROM attempt_op", ()),
        # same attempt, claimed by another tenant
        ("INSERT INTO attempt_op VALUES('other',?,'send','att-1','item:1','t')", (POST,)),
        # an op of an attempt that does not exist
        ("INSERT INTO attempt_op VALUES(?,?,'send','att-ghost','item:1','t')", (world.tenant.slug, POST)),
    ]:
        with pytest.raises(sqlite3.IntegrityError), world.store.db:
            world.store.db.execute(sql, params)
    assert [r["op_id"] for r in rows(world.store, "SELECT op_id FROM attempt_op")] == ["item:0"]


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
        assert [r[0] for r in db.db.execute("SELECT version FROM schema_migrations ORDER BY version")][-1] >= 5
        assert not db.db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.db.execute("SELECT COUNT(*) FROM tenant").fetchone()[0] == 1


# --- start-up configuration fails fast --------------------------------------------------------------------------

@pytest.mark.parametrize("secret", ["", "short", "x" * 31])
def test_a_weak_secret_stops_the_start(world, secret):
    with pytest.raises(ValueError, match="at least 32 bytes"):
        create_app(db_path=world.store.path, tenants=[world.tenant], secret=secret)


def test_two_tenants_cannot_share_an_organisation(world, store, tenant):
    other = tenant.model_copy(deep=True)
    other.slug = "other"                                                  # same Postiz organisation, other tenant
    with pytest.raises(ValueError, match="belongs to two tenants"):
        create_app(db_path=world.store.path, tenants=[tenant, other], secret=SECRET)


def test_app_from_env(monkeypatch, tmp_path):
    from content_factory.api.policy import app_from_env
    root = tmp_path / "tenants"
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", root / "demo")
    monkeypatch.setenv("CF_TENANTS_ROOT", str(root))
    monkeypatch.setenv("CF_DB", str(tmp_path / "f.sqlite3"))
    monkeypatch.delenv("CF_POLICY_HMAC_SECRET", raising=False)
    with pytest.raises(ValueError, match="no tenant under"):               # the demo tenant has no Postiz organisation
        app_from_env()
    config = root / "demo/tenant.yaml"
    config.write_text(config.read_text().rstrip("\n") + "\npostiz_org_id: org-1\npostiz_api_key_ref: POSTIZ_KEY\n")
    with pytest.raises(ValueError, match="at least 32 bytes"):             # and no secret: refuses to start
        app_from_env()
    monkeypatch.setenv("CF_POLICY_HMAC_SECRET", SECRET)
    assert app_from_env().routes
    (root / "demo").rename(root / "renamed")
    with pytest.raises(ValueError, match="differs from directory name"):
        app_from_env()
