"""The guard contract (docs/guard-contract.md) end to end through the real policy app: golden vectors, reserve /
step / report, the fence between two workflows, the lease, unknown after a lost report, ids per step, the platform
key, and the decision clock apart from the transport clock."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

from fastapi.testclient import TestClient
import httpx
import pytest

from content_factory import guard_journal, health, scheduler
from content_factory.admission import ReserveRequest, StepRequest, decide, decide_step, link_post
from content_factory.api.policy import create_app, sign_request, sign_response
from content_factory.models import IMPORTED_DELIVERY_PREFIX, ActivePublisher, Result, Slot, State
from content_factory.publishers.postiz import PostizPublisher
from content_factory.shabbat import check as shabbat_check
from content_factory.storage import Store, Via, utc_text
from guardkit import (KEYS, LEASE_S, ORG, ORG_KEY, OTHER_KEY, OTHER_ORG, POST, SECRET, WED, Clock, build_world,
                      rows, second_tenant)

DOC = Path(__file__).parents[1] / "docs" / "guard-contract.md"


@pytest.fixture
def world(store, tenant, tmp_path):
    return build_world(store, tenant, tmp_path)


def window_of(tenant):
    verdict = shabbat_check(datetime(2026, 11, 6, 6, tzinfo=timezone.utc), tenant.shabbat_locations)
    assert verdict.allowed
    return verdict.window


# --- golden vectors: the same bytes must give the same hex on both sides ------------------------------------------

GOLDEN = {
    "timestamp": 1793793600,                                   # 2026-11-04T12:00:00Z
    "nonce": "00112233445566778899aabbccddeeff",
    "org_key": "golden-org-key-do-not-use-0001",
    "platform_key": "golden-platform-secret-do-not-use-000001",
    "step_body": b'{"phase":"step","attempt_id":"0b7e3c1a-golden","seq":1,"request":{"method":"POST",'
                 b'"host":"api.telegram.org","path":"/sendMessage"},"prev_outcome":null}',
    "step_body_sha256": "ba49ab1738360fd4a10fc916e4beab5ede7e083f0ca3876e4bc0b64fbb3f3c9d",
    "step_signature": "4ae8d99b1ef9bd615d58439f39e7726c6aac24d10ec6796e5fd3d47875b8f6b4",
    "allow_body": b'{"allow":true,"attempt_id":"0b7e3c1a-golden","code":"ok","reasons":[],"seq":1,"verdict":"allow"}',
    "allow_body_sha256": "5b06153e498230dca92c9ae74206a355435370f72cd4e1d579b48310288b048a",
    "allow_signature": "66912f1c36ae30b0183e3460104b768061a000bae8617234d6fb58a3d95bf85a",
    "probe_body": b'{"phase":"probe"}',
    "probe_body_sha256": "b065a7ff3c7c432a9ade26ca4a7c14e44770245af09d8d1bfbc2a3b324d4845f",
    "probe_signature": "a3a6032cab6b55274891c5cee8fd64fe0bc14109cec7c9c07b023c967756ed3e",
    "probe_answer": b'{"allow":false,"code":"denied","reasons":["health_probe"],"verdict":"deny"}',
    "probe_answer_sha256": "8a67a1b4ca0b23221e0c444818ea81659d9cf5139f3c57dfc9768f76c801099e",
    "probe_answer_signature": "219713bfb386cfefb8c96258d249146b5c29e325389e4b17852a190482421fc7",
}


def test_golden_vectors_hold_in_code():
    g = GOLDEN
    assert hashlib.sha256(g["step_body"]).hexdigest() == g["step_body_sha256"]
    assert sign_request(g["org_key"], timestamp=g["timestamp"], nonce=g["nonce"], method="POST", path="/policy/admit",
                        body=g["step_body"]) == g["step_signature"]
    assert hashlib.sha256(g["allow_body"]).hexdigest() == g["allow_body_sha256"]
    assert sign_response(g["org_key"], nonce=g["nonce"], status=200, body=g["allow_body"]) == g["allow_signature"]
    assert sign_request(g["platform_key"], timestamp=g["timestamp"], nonce=g["nonce"], method="POST",
                        path="/policy/admit", body=g["probe_body"]) == g["probe_signature"]
    assert sign_response(g["platform_key"], nonce=g["nonce"], status=403, body=g["probe_answer"]) == g["probe_answer_signature"]


def test_golden_vectors_are_the_ones_the_document_gives():
    text = DOC.read_text()
    for name, value in GOLDEN.items():
        shown = value.decode() if isinstance(value, bytes) else str(value)
        assert shown in text, f"docs/guard-contract.md lost the golden {name}"


def test_the_real_server_answers_the_golden_probe_byte_for_byte(store, tenant):
    g = GOLDEN
    at = datetime.fromtimestamp(g["timestamp"], timezone.utc)
    tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG, "POSTIZ_KEY"
    app = create_app(db_path=store.path, tenants=[tenant], secret=g["platform_key"], clock=lambda: at,
                     transport_clock=lambda: at, keys=KEYS)
    response = TestClient(app).post("/policy/admit", content=g["probe_body"], headers={
        "X-CF-Key-Id": "platform", "X-CF-Timestamp": str(g["timestamp"]), "X-CF-Nonce": g["nonce"],
        "X-CF-Signature": g["probe_signature"]})
    assert (response.status_code, response.content) == (403, g["probe_answer"])
    assert response.headers["X-CF-Response-Signature"] == g["probe_answer_signature"]


# --- the happy path, all three calls ----------------------------------------------------------------------------

def test_reserve_step_report_publishes_and_journals_each_call_before_its_answer(world):
    attempt = world.reserved()
    allow = world.step(attempt, 1)
    assert allow.status_code == 200 and allow.json() == {"allow": True, "attempt_id": attempt, "code": "ok",
                                                          "reasons": [], "seq": 1, "verdict": "allow"}
    # The step exists in the journal at the moment the guard reads the allow, before its request leaves.
    [step] = rows(world.store, "SELECT seq,verdict,outcome,asked_at FROM guard_step")
    assert (step["seq"], step["verdict"], step["outcome"]) == (1, "allow", None) and step["asked_at"]
    answer = world.report(attempt, [{"seq": 1, "outcome": "ok", "status": 200, "ids": ["1789"]}],
                          release={"postId": "1789", "releaseURL": "https://t.me/c/1/1789"})
    assert answer.status_code == 200 and answer.json() == {"ok": True, "attempt_id": attempt, "state": "published"}
    assert world.attempts() == [("send", "published")]
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert sorted((p.kind, p.external_id) for p in world.store.parts(world.tenant.slug, delivery.id)) == [
        ("post", "1789"), ("step", "1789")]
    assert [e["verdict"] for e in world.events()] == ["allow", "allow"]


# --- phase: step, every verdict ---------------------------------------------------------------------------------

def test_a_step_of_an_unknown_attempt_is_denied(world):
    assert world.step_reasons("no-such-attempt", 1) == ["unknown_attempt"]
    [event] = world.events()
    assert (event["step"], event["attempt_id"], event["postiz_post_id"]) == ("unknown", "no-such-attempt", "")


def test_another_organisation_cannot_step_into_an_attempt(world, store, tenant):
    world.tenants = [tenant, second_tenant(store, tenant)]
    attempt = world.reserved()
    assert world.step_reasons(attempt, 1, key_id=OTHER_ORG, key=OTHER_KEY) == ["unknown_attempt"]
    assert rows(world.store, "SELECT * FROM guard_step") == []


def test_a_step_after_the_report_is_denied(world):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.report(attempt, [{"seq": 1, "outcome": "ok"}])
    assert "attempt_closed" in world.step_reasons(attempt, 2)


def test_no_step_after_an_ambiguous_one(world):
    attempt = world.reserved()
    world.step(attempt, 1)
    assert "prior_step_ambiguous" in world.step_reasons(attempt, 2, prev="ambiguous")
    assert "prior_step_ambiguous" in world.step_reasons(attempt, 3, prev="denied")   # the journal remembers it


def test_the_same_step_asked_twice_is_refused_and_the_first_record_stays(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    assert "step_repeated" in world.step_reasons(attempt, 1)
    assert rows(world.store, "SELECT seq,verdict FROM guard_step") == [{"seq": 1, "verdict": "allow"}]


def test_a_step_outside_the_lease_is_denied(world):
    attempt = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert "lease_expired" in world.step_reasons(attempt, 1)
    assert world.attempts() == [("send", "none")]                          # nothing was allowed: no effect


def test_an_allowed_step_renews_the_lease(world):
    attempt = world.reserved()
    for seq in range(1, 4):
        world.clock.at += timedelta(seconds=LEASE_S - 5)
        assert world.step(attempt, seq).status_code == 200


def test_a_window_that_opens_between_two_steps_stops_the_next_step(store, tenant, tmp_path):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=40))
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200                     # first HTTP of the step, before the window
    world.clock.at = window.start + timedelta(minutes=1)                  # the next HTTP of the same activity
    assert "shabbat_window" in world.step_reasons(attempt, 2, prev="ok")
    assert rows(world.store, "SELECT verdict FROM guard_step WHERE seq=2") == [{"verdict": "deny"}]
    world.report(attempt, [{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "denied", "reasons": ["shabbat_window"]}],
                 result="error", error_class="factory_denied")
    assert world.attempts() == [("send", "partial")]                      # never retried automatically


@pytest.mark.parametrize("media_kind,lead", [("photo", 15), ("video", 60)])
def test_a_later_upload_of_the_same_attempt_keeps_the_send_deadline(store, tenant, tmp_path, media_kind, lead):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=lead + 1), media_kind=media_kind)
    kind = "image" if media_kind == "photo" else "video"
    attempt = world.reserved(media=[{"type": kind, "path": "/uploads/p.jpg"}])
    assert world.step(attempt, 1).status_code == 200                     # the first upload starts before the deadline
    world.clock.at = window.start - timedelta(minutes=lead - 1)            # the next album item would start after it
    assert "shabbat_deadline" in world.step_reasons(attempt, 2)


@pytest.mark.parametrize("change,reason", [
    (lambda w: w.store.cancel(w.tenant.slug, w.slot.id), "slot_cancelled"),
    (lambda w: w.store.db.execute("UPDATE slot SET version=version+1 WHERE id=?", (w.slot.id,)) and w.store.db.commit(),
     "slot_changed"),
])
def test_what_the_operator_changes_stops_the_next_request(world, change, reason):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    change(world)
    assert reason in world.step_reasons(attempt, 2)


def test_a_withdrawn_approval_stops_the_next_request(world):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    attempt = world.reserved()
    with world.store.db:
        world.store.db.execute("UPDATE slot SET approved_version=NULL,approved_hash=NULL WHERE id=?", (world.slot.id,))
    assert "approval_withdrawn" in world.step_reasons(attempt, 1)


# --- a step re-runs the rules of the reservation that can change in between (Sol A2) ----------------------------------

def test_approved_bytes_that_changed_between_two_steps_stop_the_next_one(world):
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    Path(world.asset.source).write_bytes(b"other bytes, never approved")  # the stored hash still says "approved"
    reasons = world.step_reasons(attempt, 2, prev="ok")
    assert "approval_withdrawn" in reasons


def test_a_cap_reached_between_two_steps_stops_the_next_one(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    world.tenant.schedule.daily_caps["post"] = 0                            # the operator lowered the cap meanwhile
    assert "policy:daily cap: post" in world.step_reasons(attempt, 2, prev="ok")


def test_a_channel_config_changed_between_two_steps_stops_the_next_one(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    with world.store.db:                                                   # what the approved hash covers changed
        world.store.db.execute("UPDATE channel SET config=json_set(config,'$.settings.extra','x') WHERE id=?",
                               (world.slot.channel_ids[0],))
    assert "slot_changed" in world.step_reasons(attempt, 2, prev="ok")


class WriterFirst:
    """A connection whose next BEGIN IMMEDIATE lets another writer commit first: exactly the window between what a
    step could read before the writer lock and the lock itself."""

    def __init__(self, db, write):
        self._db, self._write = db, write

    def execute(self, sql, *args):
        if sql.strip() == "BEGIN IMMEDIATE" and self._write is not None:
            write, self._write = self._write, None
            write()
        return self._db.execute(sql, *args)

    def __enter__(self):
        return self._db.__enter__()

    def __exit__(self, *exc):
        return self._db.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._db, name)


def change_config(world):
    with world.store.db:
        world.store.db.execute("UPDATE channel SET config=json_set(config,'$.settings.extra','x') WHERE id=?",
                               (world.slot.channel_ids[0],))


def withdraw_approval(world):
    with world.store.db:
        world.store.db.execute("UPDATE slot SET approved_version=NULL,approved_hash=NULL WHERE id=?", (world.slot.id,))


@pytest.mark.parametrize("change,reason", [(change_config, "slot_changed"), (change_config, "approval_withdrawn"),
                                           (withdraw_approval, "approval_withdrawn")])
def test_a_change_committed_just_before_the_step_takes_the_lock_stops_that_step(world, change, reason):
    # Sol A2: the slot, the approval and the channel config are read inside the transaction that journals the step.
    world.tenant.approval.mode = "manual"
    world.store.approve(world.tenant.slug, world.slot.id, actor="tg:1001", via=Via.CLI)
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    request = StepRequest.model_validate({"phase": "step", "attempt_id": attempt, "seq": 2, "prev_outcome": "ok",
                                          "request": {"method": "POST", "host": "graph.facebook.com", "path": "/x"}})
    with Store(world.store.path) as store:
        store.db = WriterFirst(store.db, lambda: change(world))
        decision = decide_step(store, {ORG: world.tenant}, request, world.clock, key_id=ORG,
                               lease=timedelta(seconds=LEASE_S))
    assert not decision.allow and reason in decision.reasons
    assert rows(world.store, "SELECT verdict FROM guard_step WHERE seq=2") == [{"verdict": "deny"}]


# --- the lease holds only a reservation without a step (Fable 2) --------------------------------------------------------

def test_a_slow_request_does_not_end_an_attempt_that_began(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S * 3)                       # one upload took three leases
    assert world.step(attempt, 2, prev="ok").status_code == 200
    world.report(attempt, [{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "ok"}])
    assert world.attempts() == [("send", "published")]


def test_silence_after_the_last_step_is_unknown_to_a_reader_never_earlier(world):
    attempt = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S - 5)
    assert world.step(attempt, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S - 5)                       # past the reservation's lease, not the step's
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, world.clock()) is None
    world.clock.at += timedelta(seconds=10)
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, world.clock()) == "unknown"


# --- the fence between two workflows of one post -----------------------------------------------------------------

def test_two_workflows_of_one_post_get_one_reservation(world):
    first = world.reserved()
    assert world.reasons() == ["attempt_in_flight"]                       # TERMINATE_EXISTING, a retried activity...
    assert world.step(first, 1).status_code == 200
    assert world.reasons() == ["attempt_in_flight"]
    world.report(first, [{"seq": 1, "outcome": "ok"}])
    assert world.reasons() == ["attempt_already_used"]                    # published and not continued: final
    assert world.attempts() == [("send", "published")]


def test_a_reservation_whose_lease_ran_out_without_a_step_loses_the_fence_for_good(world):
    first = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    second = world.reserved()                                             # the owner is presumed dead
    assert world.step_reasons(first, 1) == ["attempt_superseded"]       # it wakes up: nothing goes out
    assert world.step(second, 1).status_code == 200
    states = {r["attempt_id"]: (r["state"], r["superseded_by"]) for r in rows(world.store, "SELECT * FROM guard_attempt")}
    assert states == {first: ("none", second), second: ("in_flight", None)}


def test_concurrent_reservations_admit_exactly_one(world):
    count = 8
    barrier = threading.Barrier(count)
    outcomes, failures = [], []
    request = ReserveRequest.model_validate(world.reserve_body())

    def worker():
        try:
            with Store(world.store.path) as store:
                barrier.wait(timeout=30)
                outcomes.append(decide(store, {ORG: world.tenant}, request, world.clock, key_id=ORG))
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not failures, failures
    assert sorted(d.allow for d in outcomes) == [False] * (count - 1) + [True]
    assert all("attempt_in_flight" in d.reasons for d in outcomes if not d.allow)
    assert world.attempts() == [("send", "in_flight")]


def test_the_database_holds_one_live_fence_whatever_the_code_does(world):
    world.reserved()
    row = rows(world.store, "SELECT * FROM guard_attempt")[0]
    clone = {**row, "attempt_id": "forged"}
    with pytest.raises(sqlite3.IntegrityError), world.store.db:
        world.store.db.execute(f"INSERT INTO guard_attempt({','.join(clone)}) VALUES({','.join('?' * len(clone))})",
                               tuple(clone.values()))


# --- unknown after a lost report: never a blind retry -------------------------------------------------------------

def test_a_lost_report_is_unknown_and_never_retried(world):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200                     # the request left; the worker died
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert world.reasons() == ["attempt_already_used"]                    # the retried activity gets no reservation
    assert world.attempts() == [("send", "unknown")]
    now = world.clock()
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, now) == "unknown"
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False
    assert world.reasons(method="finalizePost") == ["post_unknown", "finalize_without_send"]


def test_unknown_is_read_before_it_is_written(world):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.clock.at += timedelta(seconds=LEASE_S + 1)                      # nobody asked since: the row still says in_flight
    assert world.attempts() == [("send", "in_flight")]
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, world.clock()) == "unknown"


def test_a_late_report_resolves_an_unknown_attempt(world):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    world.reasons()                                                       # settles it: unknown
    assert world.report(attempt, [{"seq": 1, "outcome": "ok"}]).json()["state"] == "published"


def reconcile_by_tick(world, client, respx_mock, postiz_state, *, tick_clock=None, shown=None, between=None):
    """One real `scheduler.tick` whose Postiz shows the post in `postiz_state` (plus `shown` fields; `None` = Postiz
    lists nothing); returns the delivery after it. `between` runs after the tick read the journal and before it
    writes the delivery: what the policy app does meanwhile (the tick's verdict is then stale)."""
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    if delivery.state == State.SUBMITTING:
        world.store.checkpoint(delivery, Result(state=State.ACCEPTED,
                                                external_ids={"post_id": POST, "stage": "promoted"}))
    shown_posts = [] if postiz_state is None else [{"id": POST, "state": postiz_state, **(shown or {})}]
    respx_mock.get(host="postiz.test", path="/api/public/v1/posts").mock(return_value=httpx.Response(
        200, json={"posts": shown_posts}))

    class Publisher(PostizPublisher):
        def reconcile(self, delivery):
            result = super().reconcile(delivery)
            if between is not None:
                between()
            return result

    def factory(channel, http, gate, checkpoint):
        return Publisher(http, ORG_KEY, "https://postiz.test", gate=gate, checkpoint=checkpoint)

    report = scheduler.tick(world.store, world.tenant, clock=tick_clock or world.clock, decision_clock=world.clock,
                            client=client, factory=factory)
    assert report.reconciled == 1
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    return delivery


def test_the_tick_reads_the_guard_journal_when_it_reconciles(world, client, respx_mock):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.clock.at += timedelta(seconds=LEASE_S + 1)                      # the report was lost
    delivery = reconcile_by_tick(world, client, respx_mock, "QUEUE")
    assert delivery.state == State.UNKNOWN and "guard journal" in delivery.error  # Postiz says QUEUE; the journal knows


def test_a_postiz_error_is_failed_only_when_the_journal_proves_no_effect(world, client, respx_mock):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.report(attempt, [{"seq": 1, "outcome": "rejected", "status": 400}], result="error", error_class="bad_body")
    assert world.attempts() == [("send", "failed")]
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, world.clock()) is True
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, "post-never-seen", world.clock()) is False
    delivery = reconcile_by_tick(world, client, respx_mock, "ERROR")       # publishers/postiz.py, the ERROR branch
    assert delivery.state == State.FAILED and "guard denied" in delivery.error


def test_a_postiz_error_after_an_allowed_step_without_a_report_is_unknown(world, client, respx_mock):
    attempt = world.reserved()
    world.step(attempt, 1)
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    delivery = reconcile_by_tick(world, client, respx_mock, "ERROR")
    assert delivery.state == State.UNKNOWN and "without an explicit guard deny" in delivery.error


# --- one source of truth: the journal decides, the delivery the tick writes is for the operator (steward 14.12) ------
# Rounds 2-3 (Fable 2, Sol items 3, 6, P1, P2): the tick wrote a silence marker into the delivery error and the step
# compared it; a stale or overwritten marker then refused a live owner. Now no verdict reads the delivery's state or
# error: silence, unknown and the fence are read from the guard journal alone.

def test_the_ticks_silence_verdict_stops_new_reservations_not_the_attempt_that_holds_a_step(world, client, respx_mock):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S * 3)                       # one upload took three leases
    delivery = reconcile_by_tick(world, client, respx_mock, "QUEUE")
    assert delivery.state == State.UNKNOWN                                 # the tick read the silence: unknown
    assert world.reasons() == ["attempt_already_used"]                     # the JOURNAL refuses a new reservation
    assert world.step(attempt, 2, prev="ok").status_code == 200           # the slow attempt itself goes on...
    assert world.step(attempt, 3, prev="ok").status_code == 200           # ...to its end
    world.report(attempt, [{"seq": s, "outcome": "ok"} for s in (1, 2, 3)],
                 release={"postId": "1789", "releaseURL": "https://ig/p/1789"})
    assert world.attempts() == [("send", "published")]
    delivery = reconcile_by_tick(world, client, respx_mock, "PUBLISHED",   # the normal reconcile path
                                 shown={"releaseId": "1789", "releaseURL": "https://ig/p/1789"})
    assert delivery.state == State.PUBLISHED


@pytest.mark.parametrize("postiz_state,error", [("ERROR", "without an explicit guard deny"),
                                                (None, "Postiz post not found")])
def test_an_unknown_the_tick_wrote_for_another_reason_does_not_stop_the_owners_next_step(world, client, respx_mock,
                                                                                          postiz_state, error):
    # Rewritten 14.12 (round 3, P2): it asserted the old rule "any other unknown of the delivery stops the step". The
    # decision: no verdict reads the delivery. The pair stays shut for anyone else by the journal.
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S * 3)
    delivery = reconcile_by_tick(world, client, respx_mock, postiz_state)
    assert delivery.state == State.UNKNOWN and error in delivery.error
    assert world.step(attempt, 2, prev="ok").status_code == 200
    assert world.reasons() == ["attempt_in_flight"]                         # the new step renewed the lease


def test_a_stale_tick_verdict_does_not_stop_the_attempt_that_took_the_pair_after_it(world, client, respx_mock):
    # Round 3, P2: the tick read the silence of A; before it wrote, A's report closed it with no effect and B took the
    # pair legitimately. The tick then wrote its (now stale) unknown. B is decided by the journal: it goes on.
    first = world.reserved()
    assert world.step(first, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    second = None

    def replace_before_checkpoint():
        nonlocal second
        answer = world.report(first, [{"seq": 1, "outcome": "denied", "reasons": ["guard_local"]}], result="error",
                              error_class="factory_denied")
        assert answer.json()["state"] == "none"                            # nothing left Postiz: the pair is free
        second = world.reserved()
        assert world.step(second, 1).status_code == 200

    delivery = reconcile_by_tick(world, client, respx_mock, "QUEUE", between=replace_before_checkpoint)
    assert delivery.state == State.UNKNOWN                                 # stale: written after the replacement's allow
    assert world.step(second, 2, prev="ok").status_code == 200
    assert reconcile_by_tick(world, client, respx_mock, "QUEUE").state == State.ACCEPTED  # the next tick repairs it


def test_a_delivery_unknown_written_after_the_owner_resumed_changes_no_verdict(world, client, respx_mock):
    # Round 3, item 6: the tick read the silence, the owner's step 2 was allowed before the tick wrote, the tick wrote
    # unknown anyway. That unknown is only for the operator: the attempt ends, and the next phase is reserved.
    send = world.reserved()
    assert world.step(send, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    delivery = reconcile_by_tick(world, client, respx_mock, "QUEUE",
                                 between=lambda: world.step(send, 2, prev="ok").raise_for_status())
    assert delivery.state == State.UNKNOWN                                 # stale: the step moved the silence clock
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, world.clock()) is None
    assert world.reasons() == ["attempt_in_flight"]
    assert world.step(send, 3, prev="ok").status_code == 200
    world.report(send, [{"seq": s, "outcome": "ok"} for s in (1, 2, 3)])
    finalize = world.reserved(method="finalizePost")                      # the workflow's next phase, at once
    assert world.step(finalize, 1).status_code == 200
    assert reconcile_by_tick(world, client, respx_mock, "QUEUE").state == State.ACCEPTED


@pytest.mark.parametrize("written", [
    lambda s, d: s.checkpoint(d, Result(state=State.UNKNOWN, error="anything, even the old silence wording")),
    lambda s, d: s.checkpoint(d, Result(state=State.FAILED, error="x")),
    lambda s, d: s.checkpoint(d, Result(state=State.PUBLISHED)),
], ids=["unknown", "failed", "published"])
def test_no_step_reads_the_delivery_state_the_tick_wrote(world, written):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    written(world.store, world.store.deliveries(world.tenant.slug)[0])
    assert world.step(attempt, 2, prev="ok").status_code == 200


# --- a report with an effect never frees the pair (round 3, item 4) -----------------------------------------------------

def late(world):
    world.clock.at += timedelta(seconds=LEASE_S + 1)                       # silence past the last allowed step


@pytest.mark.parametrize("when", [late, lambda world: None], ids=["late", "in_time"])
@pytest.mark.parametrize("step", [
    {"seq": 1, "outcome": "throttled", "status": 429, "ids": ["77"]},
    {"seq": 1, "outcome": "denied", "ids": ["77"]},
    {"seq": 1, "outcome": "rejected", "status": 400, "ids": ["77"]},
], ids=["throttled", "denied", "rejected"])
def test_a_report_with_platform_ids_is_never_none(world, when, step):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    when(world)
    answer = world.report(attempt, [step], result="error", error_class="exception")
    assert answer.json()["state"] == "unknown"                            # an object exists: never none, never failed
    assert world.reasons() == ["attempt_already_used"]
    now = world.clock()
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert [p.external_id for p in world.store.parts(world.tenant.slug, delivery.id)] == ["77"]


@pytest.mark.parametrize("step,state", [
    ({"seq": 1, "outcome": "throttled", "status": 429}, "unknown"),        # it left; late, so it may not free the pair
    ({"seq": 1, "outcome": "denied", "status": 200}, "unknown"),           # "denied", yet an answer came back
    ({"seq": 1, "outcome": "denied"}, "none"),                             # refused locally: nothing left
    ({"seq": 1, "outcome": "rejected", "status": 400}, "failed"),          # the platform refused it
])
def test_a_late_report_frees_the_pair_only_if_nothing_left(world, step, state):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    late(world)
    assert world.report(attempt, [step], result="error", error_class="exception").json()["state"] == state
    assert (world.reserve().status_code == 200) is (state == "none")


@pytest.mark.parametrize("offset,expected", [(-1, "published"), (0, "unknown"), (1, "unknown")],
                         ids=["timely", "at_deadline", "after_deadline"])
@pytest.mark.parametrize("continuation", ["pending", "ready"])
@pytest.mark.parametrize("object_field,kind", [("ids", "step"), ("release", "post"), ("releases", "post")])
def test_finalize_with_an_object_and_continuation_needs_a_timely_report(
        world, offset, expected, continuation, object_field, kind):
    published_send(world)
    attempt = world.reserved(method="finalizePost")
    assert world.step(attempt, 1).status_code == 200
    late(world)
    assert world.step(attempt, 2, prev="ok").status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S + offset)
    steps = [{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "ok"}]
    fields = {}
    release = {"postId": "77", "releaseURL": "https://ig/p/77"}
    if object_field == "ids":
        steps[1]["ids"] = ["77"]
    elif object_field == "release":
        fields = {"release": release, "releases": []}
    else:
        fields = {"releases": [release]}
    assert world.report(attempt, steps, continuation=continuation, **fields).json()["state"] == expected
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert [(p.kind, p.external_id) for p in world.store.parts(world.tenant.slug, delivery.id)] == [(kind, "77")]
    next_finalize = world.reserve(method="finalizePost")
    if expected == "unknown":
        assert next_finalize.status_code == 403
        assert next_finalize.json()["reasons"] == ["attempt_already_used"]
    else:
        assert next_finalize.status_code == 200


# --- when two attempts may have acted, the pair is unknown whatever Postiz shows (round 3, item 5) -----------------------

@pytest.mark.parametrize("method", ["post", "finalizePost"])
@pytest.mark.parametrize("replacement_reports_first", [False, True], ids=["original_first", "replacement_first"])
def test_when_both_attempts_may_have_acted_the_pair_is_unknown_whatever_postiz_shows(world, client, respx_mock,
                                                                                     method, replacement_reports_first):
    # The replacement's request left (an allowed step) before the original's late report showed that the original's
    # request had left too, without any allowed step: a broken guard. The factory cannot undo that (threat boundary,
    # docs/guard-contract.md; the fork's release gate covers it, BM06-BM08); it only never calls the pair published.
    if method == "finalizePost":
        published_send(world)
    original = world.reserved(method=method)
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    replacement = world.reserved(method=method)
    assert world.step(replacement, 1).status_code == 200

    def report_replacement():
        answer = world.report(replacement, [{"seq": 1, "outcome": "ok", "ids": ["88"]}],
                              release={"postId": "88", "releaseURL": "https://ig/p/88"})
        assert answer.json()["state"] == "published"

    if replacement_reports_first:
        report_replacement()
    assert world.report(original, [{"seq": 1, "outcome": "ok", "ids": ["77"]}]).json()["state"] == "unknown"
    if not replacement_reports_first:
        report_replacement()
    assert reconcile_by_tick(world, client, respx_mock, "QUEUE").state == State.UNKNOWN
    delivery = reconcile_by_tick(world, client, respx_mock, "PUBLISHED",
                                 shown={"releaseId": "88", "releaseURL": "https://ig/p/88"})
    assert delivery.state == State.UNKNOWN and "late" in delivery.error
    assert {p.external_id for p in world.store.parts(world.tenant.slug, delivery.id)} >= {"77", "88"}
    assert world.reasons(method=method)[0] == "attempt_already_used"


def test_tick_repairs_a_terminal_checkpoint_when_a_late_report_commits_after_the_reconcile_read(
        world, client, respx_mock):
    published_send(world)
    attempt = world.reserved(method="finalizePost")
    assert world.step(attempt, 1).status_code == 200
    late(world)

    def report_before_checkpoint():
        assert world.report(attempt, [{"seq": 1, "outcome": "ok", "ids": ["77"]}],
                            continuation="pending").json()["state"] == "unknown"
        assert world.store.deliveries(world.tenant.slug)[0].state == State.ACCEPTED

    delivery = reconcile_by_tick(world, client, respx_mock, "PUBLISHED", shown={"releaseId": "88"},
                                 between=report_before_checkpoint)
    assert delivery.state == State.UNKNOWN and "late effect" in delivery.error
    assert delivery.external_ids == {"post_id": POST, "stage": "promoted", "release_id": "88"}
    assert {(p.kind, p.external_id) for p in world.store.parts(world.tenant.slug, delivery.id)} == {
        ("step", "77"), ("post", "88")}
    assert rows(world.store, """SELECT event FROM event_log WHERE delivery_id=? ORDER BY rowid""", delivery.id)[-2:] == [
        {"event": "published"}, {"event": "delivery_guard_late_effect"}]


@pytest.mark.parametrize("postiz_state,terminal,shown", [
    ("PUBLISHED", State.PUBLISHED, {"releaseId": "88"}),
    ("ERROR", State.FAILED, {}),
])
def test_next_tick_repairs_a_late_report_after_a_previous_terminal_checkpoint(
        world, client, respx_mock, postiz_state, terminal, shown):
    attempt = world.reserved()
    late(world)
    before = reconcile_by_tick(world, client, respx_mock, postiz_state, shown=shown)
    assert before.state == terminal
    assert world.report(attempt, [], release={"postId": "77", "releaseURL": "https://ig/p/77"}).json()["state"] == "unknown"
    [after_report] = world.store.deliveries(world.tenant.slug)
    assert after_report == before

    def unexpected_publisher(*args):
        pytest.fail("the terminal-delivery sweep should neither reconcile nor send")

    scheduler.tick(world.store, world.tenant, clock=world.clock, decision_clock=world.clock, client=client,
                   factory=unexpected_publisher)
    [repaired] = world.store.deliveries(world.tenant.slug)
    assert repaired.state == State.UNKNOWN and "late effect" in repaired.error
    assert repaired.external_ids == before.external_ids
    assert {p.external_id for p in world.store.parts(world.tenant.slug, repaired.id)} == {"77", *shown.values()}
    assert reconcile_by_tick(world, client, respx_mock, postiz_state, shown=shown).state == State.UNKNOWN
    [event] = rows(world.store, "SELECT * FROM event_log WHERE event='delivery_guard_late_effect'")
    assert (event["tenant_slug"], event["slot_id"], event["delivery_id"]) == (
        repaired.tenant_slug, repaired.slot_id, repaired.id)
    assert json.loads(event["details"])["previous_state"] == terminal
    at = world.clock()
    with world.store.db:
        world.store.db.execute("UPDATE event_log SET at=? WHERE event='delivery_guard_late_effect'", (utc_text(at),))
    alarm = health.check_slots(world.store.db, [world.tenant], at)
    assert alarm.status is health.Status.FAIL and "late effect" in alarm.detail
    expired = at + health.SLOT_ALARM + timedelta(seconds=1)
    assert health.check_slots(world.store.db, [world.tenant], expired).status is health.Status.OK


@pytest.mark.parametrize("case", ["different_post", "different_slot", "different_publisher", "legacy_import",
                                 "silence", "timely_unknown"])
def test_terminal_sweep_requires_a_matching_persisted_late_effect(world, client, case):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    if case == "timely_unknown":
        assert world.report(attempt, [{"seq": 1, "outcome": "ambiguous"}]).json()["state"] == "unknown"
    else:
        late(world)
        if case != "silence":
            assert world.report(attempt, [{"seq": 1, "outcome": "ok", "ids": ["77"]}]).json()["state"] == "unknown"
    [delivery] = world.store.deliveries(world.tenant.slug)
    ids = {"post_id": "other" if case == "different_post" else POST}
    if case == "legacy_import":
        with world.store.db:
            world.store.db.execute("UPDATE delivery SET delivery_key=? WHERE tenant_slug=? AND id=?",
                                   (IMPORTED_DELIVERY_PREFIX + delivery.delivery_key, delivery.tenant_slug, delivery.id))
    elif case == "different_publisher":
        world.tenant.channels[0].publisher = "dry"
    elif case == "different_slot":
        slot = world.slot.model_copy(update={"id": "other-slot", "at": world.slot.at + timedelta(days=1)})
        world.store.add_slot(slot)
        world.store.checkpoint(delivery, Result(state=State.PUBLISHED, external_ids={"post_id": "different-original"}))
        delivery = world.store.begin_delivery(slot, delivery.channel_id, at=world.clock())
    world.store.checkpoint(delivery, Result(state=State.PUBLISHED, external_ids=ids))
    scheduler.tick(world.store, world.tenant, clock=world.clock, decision_clock=world.clock, client=client)
    assert all(d.state == State.PUBLISHED for d in world.store.deliveries(world.tenant.slug))
    assert not rows(world.store, "SELECT 1 FROM event_log WHERE event='delivery_guard_late_effect'")


# --- the silence clock restarts at every allowed step (P2, round 2) ------------------------------------------------------

def test_an_attempt_that_just_got_an_allowed_step_is_not_unknown(world, client, respx_mock):
    attempt = world.reserved()
    assert world.step(attempt, 1).status_code == 200
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert world.reasons() == ["attempt_already_used"]                    # a competing reservation settles it: unknown
    assert world.attempts() == [("send", "unknown")]
    assert world.step(attempt, 2, prev="ok").status_code == 200           # the owner was only slow
    now = world.clock()
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, now) is None
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False
    assert world.reasons() == ["attempt_in_flight"]                         # the journal's renewed effective state
    assert reconcile_by_tick(world, client, respx_mock, "QUEUE").state == State.ACCEPTED
    world.clock.at += timedelta(seconds=LEASE_S)                           # a full lease of silence after step 2
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, world.clock()) == "unknown"


# --- the tick reads leases on the decision clock, not its own (Fable 1) -----------------------------------------------

def test_a_tick_clock_ahead_of_the_decision_clock_does_not_free_a_live_reservation(world, client, respx_mock):
    world.reserved()                                                       # no step yet; the lease is alive
    ahead = Clock(world.clock() + timedelta(days=1))                       # the tick's own clock: a day later
    delivery = reconcile_by_tick(world, client, respx_mock, "ERROR", tick_clock=ahead)
    assert delivery.state == State.UNKNOWN                                 # not proven: the reservation may still act
    assert world.attempts() == [("send", "in_flight")]


def test_a_tick_clock_behind_the_decision_clock_still_sees_a_lost_report(world, client, respx_mock):
    attempt = world.reserved()
    world.step(attempt, 1)
    behind = Clock(world.clock())                                          # the tick stays at the reservation time
    world.clock.at += timedelta(seconds=LEASE_S + 1)                       # the decision clock: silence past the lease
    delivery = reconcile_by_tick(world, client, respx_mock, "QUEUE", tick_clock=behind)
    assert delivery.state == State.UNKNOWN and "guard journal" in delivery.error


def test_the_tick_reads_the_journal_with_the_policy_apps_default_decision_clock():
    assert scheduler.tick.__kwdefaults__["decision_clock"] is guard_journal.decision_clock


# --- the one-phase journal of migrations 003/005 still holds its fence ------------------------------------------------

def old_attempt(world, state, step="send"):
    with world.store.db:
        world.store.db.execute("""INSERT INTO attempt(tenant_slug,slot_id,channel_id,attempt_id,postiz_post_id,step,
            state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'t','t')""",
                               (world.tenant.slug, world.slot.id, world.slot.channel_ids[0], f"old-{state}", POST,
                                step, state))


@pytest.mark.parametrize("state", ["sent", "unknown", "done"])
def test_a_post_that_went_out_under_the_old_journal_gets_no_new_reservation(world, state):
    old_attempt(world, state)
    assert "attempt_already_used" in world.reasons()
    assert world.attempts() == []
    now = world.clock()
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, now) == (None if state == "done" else "unknown")


def test_an_old_send_in_doubt_stops_the_other_steps_of_the_post(world):
    old_attempt(world, "sent")
    assert "post_unknown" in world.reasons(method="finalizePost")


@pytest.mark.parametrize("state", ["reserved", "denied"])
def test_an_old_attempt_that_sent_nothing_does_not_hold_the_fence(world, state):
    old_attempt(world, state)
    assert world.reserve().status_code == 200


# --- the report --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("steps,allowed,result,state", [
    ([{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "ok"}], 2, "ok", "published"),
    ([{"seq": 1, "outcome": "throttled"}, {"seq": 2, "outcome": "ok"}], 2, "ok", "published"),
    ([{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "rejected"}], 2, "error", "partial"),
    ([{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "denied"}], 1, "error", "partial"),
    ([{"seq": 1, "outcome": "ok"}], 1, "error", "partial"),               # published_with_error: live, then failed
    ([{"seq": 1, "outcome": "rejected", "status": 401}], 1, "error", "failed"),
    ([{"seq": 1, "outcome": "ambiguous", "status": 500}], 1, "error", "unknown"),
    ([{"seq": 1, "outcome": None}], 1, "error", "unknown"),
    ([], 1, "error", "unknown"),                                          # the allowed step is missing from the report
    ([{"seq": 1, "outcome": "throttled", "status": 429}], 1, "error", "none"),
    ([{"seq": 1, "outcome": "denied", "reasons": ["shabbat_window"]}], 0, "error", "none"),
    ([], 0, "error", "none"),                                             # the guard refused the reservation itself
    ([{"seq": 1, "outcome": "ok"}], 0, "ok", "unknown"),                  # a request the factory never admitted
])
def test_the_attempt_state_is_derived_from_what_the_factory_allowed_and_the_guard_reports(world, steps, allowed,
                                                                                          result, state):
    attempt = world.reserved()
    for seq in range(1, allowed + 1):
        assert world.step(attempt, seq).status_code == 200
    answer = world.report(attempt, steps, result=result, error_class="exception" if result == "error" else None)
    assert answer.status_code == 200 and answer.json()["state"] == state
    assert world.attempts() == [("send", state)]


def test_ids_are_saved_per_step_at_once_and_survive_a_refused_next_step(store, tenant, tmp_path):
    # A Telegram album: the first sendMediaGroup went out, the window opened before the second one.
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=20), channel_type="tg_channel")
    attempt = world.reserved(settings={"__type": "telegram"}, provider="telegram")
    assert world.step(attempt, 1, host="api.telegram.org", path="/sendMediaGroup").status_code == 200
    world.clock.at = window.start + timedelta(minutes=1)
    assert "shabbat_window" in world.step_reasons(attempt, 2, host="api.telegram.org", path="/sendMediaGroup", prev="ok")
    answer = world.report(attempt, [{"seq": 1, "outcome": "ok", "status": 200, "ids": ["101", "102", "103"]},
                                    {"seq": 2, "outcome": "denied", "reasons": ["shabbat_window"]}],
                          result="error", error_class="factory_denied")
    assert answer.json()["state"] == "unknown"                             # the IDs came after the last lease
    assert [json.loads(r["ids"] or "null") for r in rows(world.store, "SELECT ids FROM guard_step ORDER BY seq")] == [
        ["101", "102", "103"], None]
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert sorted(p.external_id for p in world.store.parts(world.tenant.slug, delivery.id)) == ["101", "102", "103"]
    with pytest.raises(ValueError, match="public parts"):
        world.store.defer(delivery, at=world.clock() + timedelta(hours=1), error="retry")


def test_a_report_is_idempotent_and_the_first_one_wins(world):
    attempt = world.reserved()
    world.step(attempt, 1)
    steps = [{"seq": 1, "outcome": "ok", "ids": ["9"]}]
    first = world.report(attempt, steps)
    again = world.report(attempt, steps)                                  # the guard repeats after a lost answer
    assert (first.status_code, again.status_code, again.json()["state"]) == (200, 200, "published")
    conflict = world.report(attempt, [{"seq": 1, "outcome": "ambiguous"}], result="error", error_class="exception")
    assert conflict.status_code == 409 and conflict.json()["code"] == "report_conflict"
    assert world.attempts() == [("send", "published")]
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert len(world.store.parts(world.tenant.slug, delivery.id)) == 1


def test_a_report_for_an_attempt_the_key_does_not_own_is_404(world, store, tenant):
    world.tenants = [tenant, second_tenant(store, tenant)]
    attempt = world.reserved()
    assert world.report("no-such-attempt", []).status_code == 404
    assert world.report(attempt, [], key_id=OTHER_ORG, key=OTHER_KEY).status_code == 404
    assert world.attempts() == [("send", "in_flight")]


def test_a_guard_that_refuses_an_allow_itself_closes_the_reservation(world):
    attempt = world.reserved()
    world.report(attempt, [], result="error", error_class="factory_denied")
    assert world.attempts() == [("send", "none")]
    assert world.reserve().status_code == 200                             # nothing went out: the fence is free


@pytest.mark.parametrize("change", [
    {"extra": 1}, {"result": "maybe"}, {"continuation": "later"}, {"steps": [{"seq": 0}]},
    {"steps": [{"seq": 1, "method": "POST", "host": "h", "path": "/", "outcome": "ok"},
               {"seq": 1, "method": "POST", "host": "h", "path": "/", "outcome": "ok"}]},
    {"steps": [{"seq": 1, "method": "POST", "host": "h", "path": "/", "outcome": "fine"}]},
])
def test_a_malformed_report_is_a_signed_400(world, change):
    attempt = world.reserved()
    body = {**world.report_body(attempt, []), **change}
    response = world.signed(world.call("/policy/report", body))
    assert response.status_code == 400
    assert world.attempts() == [("send", "in_flight")]


# --- continuation: a phase that the provider calls again ----------------------------------------------------------

def published_send(world):
    send = world.reserved()
    world.step(send, 1)
    world.report(send, [{"seq": 1, "outcome": "ok"}])


def test_finalize_needs_a_published_send(world):
    assert world.reasons(method="finalizePost") == ["finalize_without_send"]
    published_send(world)
    assert world.reserve(method="finalizePost").json()["step"] == "finalize"


def test_an_instagram_carousel_finalizes_twice_and_no_third_time(world):
    published_send(world)
    first = world.reserved(method="finalizePost")                         # the container
    world.step(first, 1)
    world.report(first, [{"seq": 1, "outcome": "ok"}], continuation="ready")
    second = world.reserved(method="finalizePost")                        # media_publish
    world.step(second, 1)
    world.report(second, [{"seq": 1, "outcome": "ok"}], release={"postId": "ig-1", "releaseURL": "https://ig/p/1"})
    assert world.reasons(method="finalizePost") == ["attempt_already_used"]
    assert world.attempts() == [("send", "published"), ("finalize", "published"), ("finalize", "published")]


def test_a_finalize_that_failed_half_way_is_not_continued(world):
    published_send(world)
    first = world.reserved(method="finalizePost")
    world.step(first, 1)
    world.step(first, 2)
    world.report(first, [{"seq": 1, "outcome": "ok"}, {"seq": 2, "outcome": "rejected"}], result="error",
                 error_class="exception", continuation=None)
    assert world.reasons(method="finalizePost") == ["attempt_already_used"]
    assert world.reasons() == ["attempt_already_used", "post_partial"]


def test_continuations_are_bounded(world, monkeypatch):
    monkeypatch.setattr(guard_journal, "MAX_CONTINUATIONS", 1)
    published_send(world)
    for _ in range(2):
        attempt = world.reserved(method="finalizePost")
        world.step(attempt, 1)
        world.report(attempt, [{"seq": 1, "outcome": "ok"}], continuation="pending")
    assert world.reasons(method="finalizePost") == ["continuation_limit"]


@pytest.mark.parametrize("integration_id", ["another-integration", None])
def test_finalize_goes_to_the_integration_of_its_send(world, integration_id):
    published_send(world)
    assert world.reasons(method="finalizePost", integration_id=integration_id) == ["integration_mismatch"]
    assert world.reserve(method="finalizePost").status_code == 200       # the send's own integration: allowed


def test_finalize_of_a_post_row_of_another_organisation_is_denied(world):
    published_send(world)
    assert "post_org_mismatch" in world.reasons(method="finalizePost", facts={"organizationId": OTHER_ORG})


@pytest.mark.parametrize("continuation", [None, "pending"])
def test_a_release_without_an_allowed_step_is_unknown_and_keeps_the_fence(world, continuation):
    # Instagram stories: finalizePost finds them published already and answers a release without any request. The
    # factory admitted nothing, so the release proves a live object but not that this attempt made it (Sol A6).
    published_send(world)
    finalize = world.reserved(method="finalizePost")
    answer = world.report(finalize, [], release={"postId": "already-live", "releaseURL": "https://ig/p/1"},
                          continuation=continuation)
    assert answer.json()["state"] == "unknown"                            # never published, never none
    assert world.reasons(method="finalizePost") == ["attempt_already_used"]  # and never continued
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    assert ("post", "already-live") in [(p.kind, p.external_id) for p in world.store.parts(world.tenant.slug, delivery.id)]


@pytest.mark.parametrize("outcome,status", [("throttled", 429), ("rejected", 400)])
def test_a_release_after_allowed_steps_none_of_which_ended_ok_is_unknown(world, outcome, status):
    published_send(world)
    finalize = world.reserved(method="finalizePost")
    assert world.step(finalize, 1).status_code == 200
    answer = world.report(finalize, [{"seq": 1, "outcome": outcome, "status": status}], continuation="ready",
                          release={"postId": "already-live", "releaseURL": "https://ig/p/1"})
    assert answer.json()["state"] == "unknown"                            # the 429/400 did not make that object
    assert world.reasons(method="finalizePost") == ["attempt_already_used"]


def test_a_release_in_an_error_report_without_an_allowed_step_is_unknown_not_none(world):
    published_send(world)
    finalize = world.reserved(method="finalizePost")
    answer = world.report(finalize, [], result="error", error_class="exception",
                          release={"postId": "already-live", "releaseURL": "https://ig/p/1"})
    assert answer.json()["state"] == "unknown"
    assert world.reasons(method="finalizePost") == ["attempt_already_used"]


@pytest.mark.parametrize("steps,allowed", [([], 0), ([{"seq": 1, "outcome": "denied", "reasons": ["shabbat_window"]}], 0),
                                           ([{"seq": 1, "outcome": "ok"}], 1)])
def test_a_continuation_counts_only_after_an_allowed_step(world, steps, allowed):
    published_send(world)
    finalize = world.reserved(method="finalizePost")
    for seq in range(1, allowed + 1):
        assert world.step(finalize, seq).status_code == 200
    answer = world.report(finalize, steps, continuation="pending")
    if allowed:                                                            # the container step: the phase goes on
        assert answer.json()["state"] == "published"
        assert world.reserve(method="finalizePost").status_code == 200
    else:                                                                  # a phase that "goes on" with nothing done
        assert answer.json()["state"] == "unknown"
        assert world.reasons(method="finalizePost") == ["attempt_already_used"]


def test_only_finalize_continues_a_send_that_says_pending_is_still_one_send(world):
    send = world.reserved()
    world.step(send, 1)
    world.report(send, [{"seq": 1, "outcome": "ok"}], continuation="pending")
    assert world.reasons() == ["attempt_already_used"]
    assert world.attempts() == [("send", "published")]


def test_a_late_report_of_a_request_on_a_lapsed_reservation_is_unknown_not_none(world):
    first = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert world.step_reasons(first, 1) == ["lease_expired"]                # settled: none, nothing was allowed
    answer = world.report(first, [{"seq": 1, "outcome": "ok", "ids": ["77"]}])  # ...yet the guard says it went out
    assert answer.json()["state"] == "unknown"
    assert world.reasons() == ["attempt_already_used"]                     # the fence stays shut: no blind retry
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, world.clock()) is False


LATE_EFFECTS = {
    "status": dict(steps=[{"seq": 1, "outcome": None, "status": 200}]),
    "ids": dict(steps=[{"seq": 1, "outcome": None, "ids": ["77"]}]),
    "status_and_ids": dict(steps=[{"seq": 1, "outcome": None, "status": 200, "ids": ["77"]}]),
    "ambiguous": dict(steps=[{"seq": 1, "outcome": "ambiguous", "status": 504}], result="error",
                      error_class="exception"),
    "release": dict(steps=[], release={"postId": "77", "releaseURL": "https://ig/p/77"}),
}


@pytest.mark.parametrize("late", LATE_EFFECTS.values(), ids=LATE_EFFECTS.keys())
def test_a_late_report_that_shows_a_request_left_a_lapsed_reservation_is_unknown(world, late):
    # Fable 4: an outcome of null with an HTTP status or platform ids still says the request went out.
    first = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert world.step_reasons(first, 1) == ["lease_expired"]               # settled: none
    answer = world.report(first, **late)
    assert answer.json()["state"] == "unknown"
    assert world.reasons() == ["attempt_already_used"]                      # the pair gets no new reservation
    now = world.clock()
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, now) == "unknown"
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    shown = {i for s in late["steps"] for i in s.get("ids", [])} | ({"77"} if late.get("release") else set())
    assert {p.external_id for p in world.store.parts(world.tenant.slug, delivery.id)} == shown


def test_a_late_report_that_shows_nothing_left_keeps_a_lapsed_reservation_none(world):
    first = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    assert world.step_reasons(first, 1) == ["lease_expired"]
    answer = world.report(first, [{"seq": 1, "outcome": "denied", "reasons": ["lease_expired"]}], result="error",
                          error_class="factory_denied")
    assert answer.json()["state"] == "none"
    assert world.reserve().status_code == 200


@pytest.mark.parametrize("method", ["post", "finalizePost"])
@pytest.mark.parametrize("late", LATE_EFFECTS.values(), ids=LATE_EFFECTS.keys())
def test_a_late_effect_of_a_superseded_reservation_stops_its_replacement(world, late, method):
    # P1, round 2: the replacement took the fence; then the original's late report says a request left. Both may
    # not publish: every further step of the replacement is refused and the pair stays unknown.
    if method == "finalizePost":
        published_send(world)
    original = world.reserved(method=method)
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    replacement = world.reserved(method=method)                            # supersedes the silent original
    assert world.step(replacement, 1).status_code == 200                  # its first request already left
    assert world.report(original, **late).json()["state"] == "unknown"
    assert "attempt_superseded_late_effect" in world.step_reasons(replacement, 2, prev="ok")
    assert "attempt_already_used" in world.reasons(method=method)
    now = world.clock()
    assert guard_journal.doubt(world.store, world.tenant.slug, POST, now) == "unknown"
    assert guard_journal.no_effect_proven(world.store, world.tenant.slug, POST, now) is False


def test_a_late_effect_stops_a_replacement_that_had_no_step_yet(world):
    original = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    replacement = world.reserved()
    world.report(original, [], release={"postId": "77", "releaseURL": "https://ig/p/77"})
    assert world.step_reasons(replacement, 1) == ["attempt_superseded_late_effect"]
    world.report(replacement, [{"seq": 1, "outcome": "denied", "reasons": ["attempt_superseded_late_effect"]}],
                 result="error", error_class="factory_denied")
    assert sorted(s for _, s in world.attempts()) == ["none", "unknown"]    # nothing published twice
    assert world.reasons() == ["attempt_already_used"]


# --- a late effect stops every other attempt of the pair, not only its own step (round 3, P1) ---------------------------

@pytest.mark.parametrize("late_effect", LATE_EFFECTS.values(), ids=LATE_EFFECTS.keys())
@pytest.mark.parametrize("finalize_started", [False, True], ids=["reserved", "started"])
def test_a_late_effect_of_a_send_stops_a_finalize_reserved_before_it(world, late_effect, finalize_started):
    original = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    replacement = world.reserved()                                         # supersedes the silent original send
    assert world.step(replacement, 1).status_code == 200
    world.report(replacement, [{"seq": 1, "outcome": "ok"}])
    finalize = world.reserved(method="finalizePost")                      # the later phase, already reserved
    if finalize_started:
        assert world.step(finalize, 1).status_code == 200
    assert world.report(original, **late_effect).json()["state"] == "unknown"
    reasons = world.step_reasons(finalize, 2, prev="ok") if finalize_started else world.step_reasons(finalize, 1)
    assert "attempt_superseded_late_effect" in reasons
    assert "post_unknown" in world.reasons(method="finalizePost")


def test_finalize_is_held_by_the_window_not_the_send_lead(store, tenant, tmp_path):
    window = window_of(tenant)
    world = build_world(store, tenant, tmp_path, now=window.start - timedelta(minutes=70), media_kind="video")
    send = world.reserved(media=[{"type": "video", "path": "/uploads/p.jpg"}])
    world.step(send, 1)
    world.report(send, [{"seq": 1, "outcome": "ok"}])
    world.clock.at = window.start - timedelta(minutes=30)                 # processing took long: inside the lead now
    finalize = world.reserved(method="finalizePost")                      # publishing what was uploaded is not an upload
    assert world.step(finalize, 1).status_code == 200
    world.clock.at = window.start
    assert "shabbat_window" in world.step_reasons(finalize, 2)


# --- guard flags and the platform key -------------------------------------------------------------------------------

def test_guard_flags_deny_and_reserve_nothing(world):
    assert world.reasons(flags=["post_id_mismatch", "org_mismatch"]) == ["guard_flag:post_id_mismatch",
                                                                         "guard_flag:org_mismatch"]
    assert world.attempts() == []
    assert world.events()[0]["reasons"] == ["guard_flag:post_id_mismatch", "guard_flag:org_mismatch"]
    assert world.reserve().status_code == 200                             # the fence was never taken


def test_the_platform_key_cannot_allow_a_post(world):
    for response in (
            world.reserve(key_id="platform", key=SECRET),
            world.step(world.reserved(), 1, key_id="platform", key=SECRET),
            world.report("whatever", [], key_id="platform", key=SECRET)):
        assert response.status_code == 403 and response.json()["reasons"] == ["platform_key"]
    assert world.events()[0]["tenant_slug"] is None and world.events()[0]["postiz_org_id"] == "platform"


def test_connect_is_decided_by_the_platform_window(store, tenant, tmp_path):
    world = build_world(store, tenant, tmp_path)
    body = {"phase": "step", "context": "connect", "request": {"method": "POST", "host": "api.telegram.org",
                                                                 "path": "/sendMessage"}}
    allowed = world.signed(world.call("/policy/admit", body, key_id="platform", key=SECRET))
    assert allowed.status_code == 200 and allowed.json()["verdict"] == "allow"
    world.clock.at = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)       # Saturday noon: only the decision clock moved
    denied = world.signed(world.call("/policy/admit", body, key_id="platform", key=SECRET))
    assert denied.status_code == 403 and denied.json()["reasons"] == ["shabbat_window"]
    assert [(e["step"], e["verdict"], e["tenant_slug"]) for e in world.events()] == [
        ("connect", "allow", None), ("connect", "deny", None)]


def connect(world, *, host="api.telegram.org", path="/sendMessage", method="POST", key_id="platform", key=SECRET):
    body = {"phase": "step", "context": "connect", "request": {"method": method, "host": host, "path": path}}
    return world.signed(world.call("/policy/admit", body, key_id=key_id, key=key))


def test_connect_is_held_by_the_window_of_a_tenant_without_postiz(store, tenant, tmp_path):
    world = build_world(store, tenant, tmp_path)
    other = second_tenant(store, tenant)
    other.postiz_org_id = other.postiz_api_key_ref = None                   # served by no Postiz organisation
    other.shabbat_locations = [tenant.shabbat_locations[0].model_copy(update={
        "name": "Chicago", "lat": 41.8781, "lon": -87.6298, "tz": "America/Chicago"})]
    world.tenants = [tenant, other]
    saturday_evening = datetime(2026, 11, 7, 22, 30, tzinfo=timezone.utc)
    assert shabbat_check(saturday_evening, tenant.shabbat_locations).allowed     # Kyiv and the platform: over
    assert not shabbat_check(saturday_evening, other.shabbat_locations).allowed  # Chicago: still Shabbat
    world.clock.at = saturday_evening
    denied = connect(world)
    assert denied.status_code == 403 and denied.json()["reasons"] == ["shabbat_window"]


@pytest.mark.parametrize("host,path,method", [
    ("graph.facebook.com", "/v21.0/1/feed", "POST"),                       # a provider mutation, not a connect
    ("api.telegram.org", "/sendPhoto", "POST"),                            # Bot API, but not the connect flow
    ("api.telegram.org.attacker.test", "/sendMessage", "POST"),
    ("api.telegram.org", "/sendMessage/../sendPhoto", "POST"),
    ("api.telegram.org", "/sendMessage", "DELETE"),
])
def test_connect_allows_only_the_telegram_connect_methods(world, host, path, method):
    response = connect(world, host=host, path=path, method=method)
    assert response.status_code == 403 and response.json()["reasons"] == ["connect_method_disabled"]
    assert world.events()[-1]["verdict"] == "deny"


@pytest.mark.parametrize("path", ["/sendMessage", "/deleteMessage"])
def test_the_connect_methods_are_allowed_outside_the_window(world, path):
    assert connect(world, path=path).status_code == 200


def test_connect_under_an_organisation_key_is_denied(world):
    response = connect(world, key_id=ORG, key=ORG_KEY)
    assert response.status_code == 403 and response.json()["reasons"] == ["connect_needs_platform_key"]


def test_an_unclassified_method_is_always_denied_and_journaled(world):
    body = {"phase": "step", "context": "unclassified", "provider": "instagram", "method": "newUpstreamThing",
            "request": {"method": "POST", "host": "graph.facebook.com", "path": "/v21.0/1/x"}}
    response = world.signed(world.call("/policy/admit", body, key_id="platform", key=SECRET))
    assert response.status_code == 403 and response.json()["reasons"] == ["unclassified_method:newUpstreamThing"]
    [event] = world.events()
    assert (event["step"], event["path"], event["verdict"]) == ("unclassified", "unknown", "deny")


# --- two clocks ----------------------------------------------------------------------------------------------------

def test_a_moved_decision_clock_gives_a_shabbat_deny_not_401(world):
    world.clock.at = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)       # the stand moves the decision clock only
    response = world.reserve()                                             # signed with the transport clock's time
    assert response.status_code == 403 and "shabbat_window" in response.json()["reasons"]


def test_the_transport_clock_alone_judges_freshness(world):
    world.clock.at = WED + timedelta(days=30)                              # decision clock far away: not a 401
    world.wire.at = WED
    assert world.call("/policy/admit", world.reserve_body(), timestamp=int(WED.timestamp())).status_code == 403
    assert world.call("/policy/admit", world.reserve_body(),
                      timestamp=int((WED + timedelta(days=30)).timestamp())).status_code == 401


def test_both_clocks_default_to_the_real_clock(world):
    app = create_app(db_path=world.store.path, tenants=[world.tenant], secret=SECRET, keys=KEYS)
    now = int(datetime.now(timezone.utc).timestamp())
    response = world.call("/policy/admit", {"phase": "probe"}, key_id="platform", key=SECRET, timestamp=now,
                          client=TestClient(app))
    assert response.status_code == 403 and response.json()["reasons"] == ["health_probe"]


# --- the journal is append-only and stays inside its tenant -------------------------------------------------------

def test_the_guard_journal_is_append_only_and_tied_to_its_tenant(world, store, tenant):
    second_tenant(store, tenant)
    attempt = world.reserved()
    world.step(attempt, 1)
    world.report(attempt, [{"seq": 1, "outcome": "ok"}])
    for sql, params in [
        ("UPDATE guard_attempt SET state='in_flight'", ()),                   # published is final
        ("UPDATE guard_attempt SET report='{}'", ()),                         # the first report wins
        ("UPDATE guard_attempt SET postiz_post_id='p9'", ()),
        ("DELETE FROM guard_attempt", ()),
        ("UPDATE guard_step SET verdict='deny'", ()),
        ("UPDATE guard_step SET outcome='ambiguous'", ()),
        ("DELETE FROM guard_step", ()),
        # a step of this attempt claimed by another tenant
        ("INSERT INTO guard_step(tenant_slug,attempt_id,seq,method,host,path,verdict,reasons,asked_at) "
         "VALUES('other',?,9,'POST','h','/','allow','[]','t')", (attempt,)),
        # an attempt on this tenant's post under another tenant, or on a slot x channel the post is not linked to
        ("INSERT INTO guard_attempt(tenant_slug,attempt_id,postiz_post_id,slot_id,channel_id,step,method,path,"
         "slot_version,created_at,lease_until,state,updated_at) VALUES('other','x',?,?,'other-feed','send','post',"
         "'api',1,'t','t','in_flight','t')", (POST, world.slot.id)),
    ]:
        with pytest.raises(sqlite3.IntegrityError), world.store.db:
            world.store.db.execute(sql, params)
    assert world.attempts() == [("send", "published")]


def test_superseded_by_names_an_attempt_of_the_same_tenant_post_and_step(world, store, tenant):
    other = second_tenant(store, tenant)
    theirs = Slot(tenant_slug=other.slug, at=world.slot.at, kind="post", channel_ids=[other.channels[0].id],
                  caption="Theirs")
    store.add_slot(theirs)
    link_post(store, other.slug, theirs.id, other.channels[0].id, "post-2", [])
    with store.db:
        store.db.execute("""INSERT INTO guard_attempt(tenant_slug,attempt_id,postiz_post_id,slot_id,channel_id,step,
            method,path,slot_version,created_at,lease_until,state,updated_at)
            VALUES(?,'theirs','post-2',?,?,'send','post','api',1,'t','t','none','t')""",
                         (other.slug, theirs.id, other.channels[0].id))
    first = world.reserved()
    world.clock.at += timedelta(seconds=LEASE_S + 1)
    world.step_reasons(first, 1)                                           # settled none: now it may be superseded
    for target in ("theirs", "no-such-attempt", first):                    # another tenant, nothing, itself
        with pytest.raises(sqlite3.IntegrityError), store.db:
            store.db.execute("UPDATE guard_attempt SET superseded_by=? WHERE attempt_id=?", (target, first))
    second = world.reserved()                                              # the real supersede passes the same check
    assert rows(store, "SELECT superseded_by FROM guard_attempt WHERE attempt_id=?", first) == [{"superseded_by": second}]
    assert rows(store, "PRAGMA foreign_key_check") == []


def test_every_foreign_key_of_migration_012_has_a_unique_parent(world):
    """A foreign key whose parent columns carry no UNIQUE index fails only at the first write ("foreign key
    mismatch"); this reads the schema instead of waiting for that write."""
    db = world.store.db
    for table in ("guard_event", "guard_attempt", "guard_step"):
        for fk in {r["id"]: r for r in db.execute(f"PRAGMA foreign_key_list({table})")}:
            cols = [r for r in db.execute(f"PRAGMA foreign_key_list({table})") if r["id"] == fk]
            parent, wanted = cols[0]["table"], {r["to"] or "" for r in cols}
            if wanted == {""}:
                continue                                                   # the parent's primary key
            indexes = [i for i in db.execute(f"PRAGMA index_list({parent})") if i["unique"]]
            assert any({c["name"] for c in db.execute(f"PRAGMA index_info({i['name']})")} == wanted for i in indexes), \
                f"{table} -> {parent}{sorted(wanted)} has no unique parent index"
