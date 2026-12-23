"""The attempt journal of the guard contract (docs/guard-contract.md): fence, lease, steps, report, attempt state.

`admission.py` decides; this module only knows what the journal says. Everything here runs inside the caller's
SQLite transaction (BEGIN IMMEDIATE) or reads; nothing takes `Store.lock` (the tick holds it while Postiz calls us).

Attempt state (FACTORY-PATCHES 13.3, plan 7.5 items 3a and 6):

  in_flight  reserved, no report yet: holds the fence of (post, step)
  none       no effect (report received, or an unstarted reservation expired): the fence is free
  unknown    the journal cannot rule out an effect: the fence stays closed
  partial    some step ended ok and the attempt then failed (a refusal, a rejection, an error result)
  published  at least one allowed step ended ok, others were ok or throttled, and the result is ok
  failed     the platform rejected what it saw (4xx) and nothing ended ok

The lease (FACTORY-PATCHES 13.3) holds only a reservation WITHOUT an allowed step: such a reservation whose lease ran
out is `none` and loses the fence. After the first allowed step the lease never denies a step; it is only the silence
deadline (`lease_until` = last allowed step + lease) after which a reader counts the attempt as `unknown`. Every
allowed step restarts it: an attempt settled `unknown` for silence (no report) reads `in_flight` again once a later
step moved `lease_until` past `now`.

A report that suggests an unaccounted effect makes the attempt `unknown`. A late report with such an effect stops
every further step of its replacement or of a reserved later phase (`attempt_superseded_late_effect`).

All times here are the DECISION clock (api/policy.py `clock`): whoever reads a lease passes that same clock
(`decision_clock` by default, also the default of the policy app and of `scheduler.tick(decision_clock=...)`).

The one-phase journal of migrations 003/005 (`attempt`) is read too: a post that went out under it keeps its fence.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from .models import IMPORTED_DELIVERY_PREFIX, Model, new_id
from .storage import Store, utc_text

STEP_OF_METHOD = {"post": "send", "postPending": "send", "finalizePost": "finalize", "comment": "comment"}
LEASE = timedelta(seconds=300)
MAX_CONTINUATIONS = 20
STEP_OUTCOMES = ("ok", "throttled", "rejected", "ambiguous", "denied")
EFFECT_DOUBT = ("unknown", "partial")
# The one-phase journal (migrations 003/005) in the states of this one: `sent` was written before the request left
# and never got a report, `done` was reconciled as published; `reserved` and `denied` sent nothing.
LEGACY_STATE = {"sent": "unknown", "unknown": "unknown", "done": "published", "reserved": "none", "denied": "none"}


def decision_clock() -> datetime:
    """The real decision clock. The ONE default of the policy app (`create_app(clock=...)`) and of the tick's reads
    of this journal (`scheduler.tick(decision_clock=...)`); a stand that moves it injects the same callable into both."""
    return datetime.now(timezone.utc)

Outcome = Literal["ok", "throttled", "rejected", "ambiguous", "denied"]
ShortText = Annotated[str, Field(max_length=200)]
PlatformId = Annotated[str, Field(min_length=1, max_length=128)]


class ReportStep(Model):
    seq: int = Field(ge=1, le=100_000)
    method: str = Field(min_length=1, max_length=16)
    host: str = Field(max_length=255)
    path: str = Field(max_length=2048)
    outcome: Outcome | None
    status: int | None = Field(default=None, ge=0, le=999)
    reasons: list[ShortText] | None = Field(default=None, max_length=20)
    ids: list[PlatformId] | None = Field(default=None, max_length=50)


class Release(Model):
    id: str | None = Field(default=None, max_length=128)
    postId: str = Field(min_length=1, max_length=512)
    releaseURL: str = Field(max_length=2048)
    status: str | None = Field(default=None, max_length=64)


class ReportRequest(Model):
    """`POST /policy/report`, exactly the fork's ReportBody. Idempotent by attempt_id: the first report wins."""
    attempt_id: str = Field(min_length=1, max_length=128)
    steps: list[ReportStep] = Field(max_length=1000)
    result: Literal["ok", "error"]
    error_class: str | None = Field(max_length=64)
    error_message: str | None = Field(max_length=2000)
    release: Release | None
    releases: list[Release] = Field(max_length=50)
    continuation: Literal["pending", "ready"] | None

    @model_validator(mode="after")
    def _unique_seq(self) -> "ReportRequest":
        seqs = [s.seq for s in self.steps]
        if len(seqs) != len(set(seqs)):
            raise ValueError("steps[].seq must be unique")
        return self


# --- reading the journal -----------------------------------------------------------------------------------------

def attempts_of_post(store: Store, tenant_slug: str, post_id: str) -> list[sqlite3.Row]:
    return store.db.execute("""SELECT * FROM guard_attempt WHERE tenant_slug=? AND postiz_post_id=?
        ORDER BY created_at,rowid""", (tenant_slug, post_id)).fetchall()


def steps_of(store: Store, attempt_id: str) -> list[sqlite3.Row]:
    return store.db.execute("SELECT * FROM guard_step WHERE attempt_id=? ORDER BY seq", (attempt_id,)).fetchall()


def legacy_states(store: Store, post_id: str, tenant_slug: str) -> list[tuple[str, str]]:
    """(step, state in this journal's terms) of every row the one-phase journal holds for the post."""
    rows = store.db.execute("SELECT step,state FROM attempt WHERE postiz_post_id=? AND tenant_slug=?",
                            (post_id, tenant_slug))
    return [(r["step"], LEGACY_STATE[r["state"]]) for r in rows]


def began(store: Store, attempt_id: str) -> bool:
    """A step of the attempt was allowed: something may have left Postiz."""
    return store.db.execute("SELECT 1 FROM guard_step WHERE attempt_id=? AND verdict='allow' LIMIT 1",
                            (attempt_id,)).fetchone() is not None


def lease_expired(row: sqlite3.Row, now: datetime) -> bool:
    """The reservation or last allowed step plus its lease, measured by the decision clock."""
    return datetime.fromisoformat(row["lease_until"]) <= now


def effective_state(store: Store, row: sqlite3.Row, now: datetime) -> str:
    """The state as of `now` (decision clock), without writing. Without a report, silence past `lease_until` is none
    (no step was allowed) or unknown (a step was); an attempt the silence settled `unknown` whose later allowed step
    moved `lease_until` past `now` is in_flight again (the silence clock restarts at every allowed step)."""
    if row["reported_at"] is not None or row["state"] not in ("in_flight", "unknown"):
        return row["state"]
    if not lease_expired(row, now):
        return "in_flight"
    return "unknown" if began(store, row["attempt_id"]) else "none"


def continues(row: sqlite3.Row) -> bool:
    """A published `finalize` whose provider said the phase goes on (`finalizePost` answered pending/ready). Only
    finalize continues (FACTORY-PATCHES 13.3): a `send` that says so is still one send."""
    return row["step"] == "finalize" and row["state"] == "published" and row["continuation"] in ("pending", "ready")


def publisher_handoff_blocker(store: Store, tenant: str, channel_id: str) -> str | None:
    """Unresolved journal evidence for this channel, read under the owner's writer lock."""
    row = store.db.execute("""SELECT state FROM guard_attempt
        WHERE tenant_slug=? AND channel_id=? AND state IN ('in_flight','unknown','partial') LIMIT 1""",
                           (tenant, channel_id)).fetchone()
    if row is not None:
        return f"guard_attempt {row['state']}"
    pending = store.db.execute("""SELECT 1 FROM guard_attempt a
        WHERE a.tenant_slug=? AND a.channel_id=? AND a.state='published'
          AND ((a.step='finalize' AND a.continuation IN ('pending','ready'))
               OR (a.step='send' AND a.method='postPending'))
          AND NOT EXISTS (SELECT 1 FROM guard_attempt f WHERE f.tenant_slug=a.tenant_slug
              AND f.channel_id=a.channel_id AND f.slot_id=a.slot_id AND f.postiz_post_id=a.postiz_post_id
              AND f.integration_id IS a.integration_id AND f.slot_version=a.slot_version AND f.rowid>a.rowid
              AND f.step='finalize' AND f.state='published' AND f.continuation IS NULL) LIMIT 1""",
                               (tenant, channel_id)).fetchone()
    if pending is not None:
        return "guard_attempt unfinished finalize"
    old = store.db.execute("""SELECT state FROM attempt
        WHERE tenant_slug=? AND channel_id=? AND state IN ('reserved','sent','unknown') LIMIT 1""",
                           (tenant, channel_id)).fetchone()
    return f"legacy attempt {old['state']}" if old is not None else None


_LATE_EFFECT = """a.state='unknown' AND a.reported_at IS NOT NULL
    AND (a.superseded_by IS NOT NULL OR a.reported_at >= a.lease_until)"""


def late_effect(store: Store, tenant_slug: str, post_id: str) -> bool:
    """A late report left an effect unresolved. It applies to the whole post, including an already reserved finalize."""
    return store.db.execute(f"""SELECT 1 FROM guard_attempt a WHERE a.tenant_slug=? AND a.postiz_post_id=?
        AND {_LATE_EFFECT}
        LIMIT 1""", (tenant_slug, post_id)).fetchone() is not None


def terminal_deliveries_with_late_effect(store: Store, tenant_slug: str) -> list[sqlite3.Row]:
    """Terminal Postiz deliveries whose own post has a persisted late effect."""
    return store.db.execute(f"""SELECT d.id,d.slot_id,d.state,json_extract(d.external_ids,'$.post_id') AS postiz_post_id
        FROM delivery d JOIN channel c ON c.tenant_slug=d.tenant_slug AND c.id=d.channel_id
        WHERE d.tenant_slug=? AND d.state IN ('published','failed')
          AND json_extract(c.config,'$.publisher')='postiz'
          AND substr(d.delivery_key,1,?)<>?
          AND EXISTS (
              SELECT 1 FROM guard_attempt a WHERE a.tenant_slug=d.tenant_slug
                AND a.slot_id=d.slot_id AND a.channel_id=d.channel_id
                AND a.postiz_post_id=json_extract(d.external_ids,'$.post_id') AND {_LATE_EFFECT}
          )""", (tenant_slug, len(IMPORTED_DELIVERY_PREFIX), IMPORTED_DELIVERY_PREFIX)).fetchall()


# --- writing it (inside the caller's BEGIN IMMEDIATE) -------------------------------------------------------------

def settle(store: Store, row: sqlite3.Row, state: str, now: datetime) -> None:
    """Persist an expired attempt's effective state and release the unique index for an unstarted reservation."""
    store.db.execute("UPDATE guard_attempt SET state=?,updated_at=? WHERE attempt_id=? AND state='in_flight'",
                     (state, utc_text(now), row["attempt_id"]))
    store._event(row["tenant_slug"], "guard_attempt_expired", slot_id=row["slot_id"],
                 details={"attempt_id": row["attempt_id"], "step": row["step"], "state": state})


def fence_reasons(store: Store, tenant_slug: str, post_id: str, step: str, now: datetime) -> list[str]:
    """Settle expired reservations and decide if the journals allow a new reservation of (post, step)."""
    rows = [(r, effective_state(store, r, now)) for r in attempts_of_post(store, tenant_slug, post_id)]
    for row, state in rows:
        if row["state"] == "in_flight" and state != "in_flight":
            settle(store, row, state, now)
    legacy = legacy_states(store, post_id, tenant_slug)
    same = [(r, state) for r, state in rows if r["step"] == step]
    reasons: list[str] = []
    if any(state == "in_flight" and r["superseded_by"] is None for r, state in same):
        reasons.append("attempt_in_flight")
    used = [r for r, state in same if state not in ("in_flight", "none")]
    if any(not continues(r) for r in used) or any(s == step and state != "none" for s, state in legacy):
        reasons.append("attempt_already_used")
    elif len(used) > MAX_CONTINUATIONS:
        reasons.append("continuation_limit")
    others = [state for r, state in rows if r["step"] != step] + [state for s, state in legacy if s != step]
    if "unknown" in others:
        reasons.append("post_unknown")
    if "partial" in others:
        reasons.append("post_partial")
    if step == "finalize" and not any(r["step"] == "send" and state == "published" for r, state in rows):
        reasons.append("finalize_without_send")
    return reasons


def open_attempt(store: Store, *, tenant_slug: str, post_id: str, slot_id: str, channel_id: str, step: str,
                 method: str, path: str, integration_id: str | None, slot_version: int, approved_hash: str | None,
                 content_hash: str | None, temporal: dict[str, Any] | None, now: datetime,
                 lease: timedelta) -> tuple[str, datetime]:
    attempt_id = new_id()
    lease_until = now + lease
    store.db.execute("""INSERT INTO guard_attempt(tenant_slug,attempt_id,postiz_post_id,slot_id,channel_id,step,method,
        path,integration_id,slot_version,approved_hash,content_hash,temporal,created_at,lease_until,state,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'in_flight',?)""",
                     (tenant_slug, attempt_id, post_id, slot_id, channel_id, step, method, path, integration_id,
                      slot_version, approved_hash, content_hash, json.dumps(temporal) if temporal is not None else None,
                      utc_text(now), utc_text(lease_until), utc_text(now)))
    # A reservation whose lease ran out without a step loses the fence for good: its owner gets no step even if it
    # wakes up later (`attempt_superseded`). After the INSERT: superseded_by is a foreign key to the new row.
    store.db.execute("""UPDATE guard_attempt SET superseded_by=?,updated_at=? WHERE tenant_slug=? AND postiz_post_id=?
        AND step=? AND state='none' AND superseded_by IS NULL AND reported_at IS NULL""",
                     (attempt_id, utc_text(now), tenant_slug, post_id, step))
    return attempt_id, lease_until


def step_reasons(store: Store, row: sqlite3.Row, seq: int, prev_outcome: str | None, now: datetime) -> list[str]:
    """The attempt-level rules of one `phase: step` (the slot, policy and Shabbat rules are admission's).
    The lease ends only a reservation that never got a step; an attempt that began is never refused for silence."""
    reasons: list[str] = []
    if row["reported_at"] is not None:
        reasons.append("attempt_closed")
    elif row["superseded_by"] is not None:
        reasons.append("attempt_superseded")
    elif not began(store, row["attempt_id"]):
        if row["state"] != "in_flight":
            reasons.append("lease_expired")  # settled earlier: none
        elif lease_expired(row, now):
            settle(store, row, "none", now)
            reasons.append("lease_expired")
    if row["reported_at"] is None and late_effect(store, row["tenant_slug"], row["postiz_post_id"]):
        reasons.append("attempt_superseded_late_effect")
    if prev_outcome == "ambiguous" or store.db.execute(
            "SELECT 1 FROM guard_step WHERE attempt_id=? AND prev_outcome='ambiguous' LIMIT 1",
            (row["attempt_id"],)).fetchone():
        reasons.append("prior_step_ambiguous")  # no blind retry: after a 5xx/timeout nothing else goes out
    if store.db.execute("SELECT 1 FROM guard_step WHERE attempt_id=? AND seq=?", (row["attempt_id"], seq)).fetchone():
        reasons.append("step_repeated")
    return reasons


def journal_step(store: Store, row: sqlite3.Row, *, seq: int, method: str, host: str, path: str,
                 prev_outcome: str | None, allowed: bool, reasons: Sequence[str], now: datetime,
                 lease: timedelta) -> None:
    """The step row and the verdict commit together, before the answer leaves (journal before send)."""
    if "step_repeated" in reasons:
        return  # the first ask of this seq stays the record; a repeat is only a GuardEvent
    store.db.execute("""INSERT INTO guard_step(tenant_slug,attempt_id,seq,method,host,path,prev_outcome,verdict,reasons,
        asked_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                     (row["tenant_slug"], row["attempt_id"], seq, method, host, path, prev_outcome,
                      "allow" if allowed else "deny", json.dumps(list(reasons)), utc_text(now)))
    if allowed:  # the silence deadline: a reader counts the attempt unknown only after `lease` without a step
        store.db.execute("UPDATE guard_attempt SET lease_until=?,updated_at=? WHERE attempt_id=?",
                         (utc_text(now + lease), utc_text(now), row["attempt_id"]))


# --- the report ----------------------------------------------------------------------------------------------------

def left(step: ReportStep) -> bool:
    """The guard's record of a step says a request may have gone out: an outcome other than its own refusal, an HTTP
    status, or platform ids. `outcome: null` alone is "not sent"; with a status or ids it is not."""
    return step.outcome not in (None, "denied") or step.status is not None or bool(step.ids)


def derive_state(asked: Sequence[sqlite3.Row], report: ReportRequest, *, late: bool) -> str:
    """FACTORY-PATCHES 13.3 over the factory's own record of what it allowed plus the outcomes the guard reports.
    A report claims only what the factory admitted: anything it cannot back is `unknown`, never `none`/`published`."""
    allowed = {r["seq"] for r in asked if r["verdict"] == "allow"}
    outcome = {s.seq: s.outcome for s in report.steps}
    # A request the factory never admitted that claims to have left: something bypassed the journal.
    if any(s.seq not in allowed and left(s) for s in report.steps):
        return "unknown"
    seen = [outcome.get(seq) for seq in allowed]
    if any(o is None or o == "ambiguous" for o in seen):
        return "unknown"
    if late and any(s.seq in allowed and s.outcome in ("throttled", "denied") and left(s) for s in report.steps):
        return "unknown"
    # An ID or release needs a timely report and an allowed success to attribute it to this attempt.
    has_external_object = report.release is not None or bool(report.releases) or any(s.ids for s in report.steps)
    if (has_external_object and (late or "ok" not in seen)) or (report.continuation is not None and not allowed):
        return "unknown"
    if "ok" in seen:
        clean = (all(o in ("ok", "throttled") for o in seen) and report.result == "ok"
                 and not any(s.outcome == "denied" for s in report.steps))
        return "published" if clean else "partial"
    return "failed" if "rejected" in seen else "none"


def record_report(store: Store, tenant_slug: str, report: ReportRequest, now: datetime) -> tuple[int, dict[str, Any]]:
    """Store the report once, the outcome and platform ids of each step at once, derive the state, and put every
    platform id into the delivery journal as a `part` (public effect: never deferred, never retried blindly).
    Runs inside the caller's BEGIN IMMEDIATE. Returns (HTTP status, body)."""
    canonical = report.model_dump_json()
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    row = store.db.execute("SELECT * FROM guard_attempt WHERE tenant_slug=? AND attempt_id=?",
                           (tenant_slug, report.attempt_id)).fetchone()
    if row is None:
        return 404, {"code": "unknown_attempt", "reasons": ["unknown_attempt"]}
    if row["report"] is not None:
        if row["report_sha256"] == digest:  # the guard repeats a report whose answer it lost
            return 200, {"attempt_id": row["attempt_id"], "state": row["state"]}
        return 409, {"code": "report_conflict", "reasons": ["report_conflict"]}
    asked = steps_of(store, row["attempt_id"])
    derived = derive_state(asked, report, late=lease_expired(row, now))
    current = row["state"]
    # in_flight takes any state; a settled `unknown` takes what the late report proves. A settled `none` (the lease
    # ran out before any step) stays none only if the report agrees; a report that shows a request left or a release
    # makes it `unknown` (the factory allowed nothing, so what it says cannot be trusted, and the fence stays shut).
    if current in ("in_flight", "unknown"):
        state = derived
    elif current == "none" and derived != "none":
        state = "unknown"
    else:
        state = current
    # Record the replacement in the audit event when the report contradicts the expired reservation.
    replaced_by = row["superseded_by"] if state != "none" else None
    known = {r["seq"] for r in asked}
    ts = utc_text(now)
    for step in report.steps:
        ids = json.dumps(step.ids) if step.ids else None
        if step.seq in known:
            store.db.execute("""UPDATE guard_step SET outcome=?,status=?,ids=?,reported_at=? WHERE attempt_id=? AND seq=?""",
                             (step.outcome, step.status, ids, ts, row["attempt_id"], step.seq))
        else:  # the guard refused it itself (after `ambiguous`, after close) without asking
            store.db.execute("""INSERT INTO guard_step(tenant_slug,attempt_id,seq,method,host,path,prev_outcome,verdict,
                reasons,asked_at,outcome,status,ids,reported_at) VALUES(?,?,?,?,?,?,NULL,'local',?,NULL,?,?,?,?)""",
                             (tenant_slug, row["attempt_id"], step.seq, step.method, step.host, step.path,
                              json.dumps(step.reasons or []), step.outcome, step.status, ids, ts))
    store.db.execute("""UPDATE guard_attempt SET state=?,continuation=?,report=?,report_sha256=?,reported_at=?,updated_at=?
        WHERE attempt_id=?""", (state, report.continuation, canonical, digest, ts, ts, row["attempt_id"]))
    parts = _feed_delivery(store, row, report)
    details = {"attempt_id": row["attempt_id"], "step": row["step"], "state": state, "result": report.result,
               "error_class": report.error_class, "continuation": report.continuation, "parts": parts}
    if state != derived:
        details["derived"] = derived
    store._event(tenant_slug, "guard_report", slot_id=row["slot_id"], details=details)
    if replaced_by is not None:
        store._event(tenant_slug, "guard_late_effect", slot_id=row["slot_id"],
                     details={"attempt_id": row["attempt_id"], "step": row["step"], "state": state,
                              "replacement": replaced_by})
    return 200, {"attempt_id": row["attempt_id"], "state": state}


def _feed_delivery(store: Store, row: sqlite3.Row, report: ReportRequest) -> int:
    """Every platform id the report carries becomes a `part` of the slot x channel delivery right away. A part marks a
    public effect: `Store.defer` refuses such a delivery and the scheduler reads any later failure as unknown. The
    delivery STATE is left to the tick, which reads this journal when it reconciles (scheduler._wire_guard_journal):
    writing it from here would race `PostizPublisher.publish` (published is terminal)."""
    delivery = store.db.execute("SELECT id FROM delivery WHERE tenant_slug=? AND slot_id=? AND channel_id=?",
                                (row["tenant_slug"], row["slot_id"], row["channel_id"])).fetchone()
    if delivery is None:
        return 0
    entries = [("step", platform_id, None) for step in report.steps for platform_id in step.ids or ()]
    releases = ([report.release] if report.release else []) + list(report.releases)
    entries += [("post", r.postId, r.releaseURL or None) for r in releases]
    added = 0
    for kind, external_id, url in entries:
        added += store.db.execute("""INSERT INTO part(id,tenant_slug,delivery_id,kind,external_id,url) VALUES(?,?,?,?,?,?)
            ON CONFLICT(tenant_slug,delivery_id,kind,external_id) DO NOTHING""",
                                  (new_id(), row["tenant_slug"], delivery["id"], kind, external_id, url)).rowcount
    return added


# --- what the delivery side reads --------------------------------------------------------------------------------

def _states(store: Store, tenant_slug: str, post_id: str, now: datetime) -> list[str]:
    """The state of every attempt of the post in both journals, as of `now` on the decision clock."""
    return ([effective_state(store, r, now) for r in attempts_of_post(store, tenant_slug, post_id)]
            + [state for _, state in legacy_states(store, post_id, tenant_slug)])


def no_effect_proven(store: Store, tenant_slug: str, post_id: str, now: datetime) -> bool:
    """True only if the guard journal PROVES nothing of this post went out: at least one attempt, and every attempt
    is `none` or `failed`. Wired into `PostizPublisher.guard_denied`, so a Postiz ERROR becomes `failed` only then.
    `now` is the decision clock: a reservation is `none` only once its lease ran out on the clock that wrote it."""
    states = _states(store, tenant_slug, post_id, now)
    return bool(states) and all(s in ("none", "failed") for s in states)


def doubt(store: Store, tenant_slug: str, post_id: str, now: datetime) -> str | None:
    """`unknown` or `partial` when an attempt of the post is in doubt (a lost report is `unknown` once `lease` passed
    since its last allowed step, on the decision clock)."""
    states = set(_states(store, tenant_slug, post_id, now))
    return next((s for s in EFFECT_DOUBT if s in states), None)
