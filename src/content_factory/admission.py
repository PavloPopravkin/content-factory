"""Admission: the factory's answer to the Postiz guard's question "may this step go out now?" (PLAN 7.5, T1.5).

The guard (fork patch P1) asks before EVERY external call of a post. `decide` answers from the factory's own
state only. The answer is allow only when ALL of these hold; every failed condition adds a stable reason code
(documented in docs/policy-api.md) and any reason denies:

* the Postiz organisation is a registered tenant and the post is linked to a slot x channel of that tenant;
* the factory itself started this delivery (a fence exists and is open): a post nobody promoted is not ours;
* what Postiz is about to send (text, date, integration, settings, media paths and bytes) hashes to the
  payload the approval hash v2 was taken over (`Store.payload`), and the approval is still valid;
* not Shabbat now, the daily/channel/gap limits hold, the slot is not late (the same `planner.admit` the
  scheduler's send gate uses);
* no other attempt already began, finished or lost an external effect for this post step (7.5 item 3a), the
  post has no attempt in doubt (`unknown`) on any other step, and `finalize` follows a `send` of the same attempt;
* this exact mutation (`op_id`) was not allowed before: a repeat of an allowed mutation may be a blind retry of
  something that already went out, so it is refused and the attempt turns `unknown` (7.5 items 2a, 6).

An allow is journaled as attempt state `sent` in the SAME transaction as the answer, before the guard can make
the call: whatever happens afterwards (crash, lost response) the step reads as "may have happened" and is never
admitted to a second attempt. A deny of a later call inside an attempt that already began turns the attempt
`unknown`: partial success, no automatic retry (7.5 item 6).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any, Literal

from pydantic import AwareDatetime, Field

from .config import Tenant
from .models import ActivePublisher, Asset, AttemptStep, Kind, Model, Slot, State, new_id
from .planner import admit as plan_admit
from .publishers.postiz import PROVIDERS
from .shabbat import Code, Verdict, check as shabbat_check
from .storage import Store, media_digest, payload_hash, utc_text

EFFECT_STATES = ("sent", "unknown", "done")
OPEN_DELIVERY = (State.SUBMITTING, State.ACCEPTED)
WHEN_FORMAT = "%Y-%m-%dT%H:%MZ"  # same minute precision as storage.execution_payload


class GuardMedia(Model):
    path: str = Field(min_length=1)
    # Hash of the bytes the guard is about to send. Required for any asset whose bytes the factory pinned.
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AdmitRequest(Model):
    """What the guard sees at the moment of the call (PLAN 7.5 item 4). Extra fields are refused."""
    org_id: str = Field(min_length=1, max_length=128)
    post_id: str = Field(min_length=1, max_length=128)
    integration_id: str = Field(min_length=1, max_length=128)
    step: AttemptStep
    # One id per attempt of the workflow; repeated calls with the same id are the steps of that one attempt.
    attempt_id: str = Field(min_length=1, max_length=128)
    # ONE external HTTP/SDK mutation inside the attempt. Distinct mutations (album items, stories) get distinct ids;
    # every retry of the same mutation reuses its id and is refused here: the factory cannot know whether the first
    # try took effect, and "unknown is never retried blindly" (7.5 items 2a, 6).
    op_id: str = Field(pattern=r"^[A-Za-z0-9:_.\-]{1,128}$")
    path: Literal["ui", "api", "mcp", "agent", "unknown"]
    text: str
    media: list[GuardMedia]
    settings: dict[str, Any]
    publish_date: AwareDatetime


@dataclass(frozen=True)
class Decision:
    allow: bool
    reasons: tuple[str, ...] = ()
    tenant_slug: str | None = None
    slot_id: str | None = None
    content_hash: str | None = None  # the hash that was recomputed from the guard's data


def postiz_wire_settings(channel_type: str, settings: Mapping[str, Any], kind: Kind | str) -> dict[str, Any]:
    """The `settings` object the Postiz adapter sends for a channel. tests/test_policy_api.py runs the real
    adapter and compares, so a change in publishers/postiz.py that is not mirrored here fails the build."""
    wire = {"__type": PROVIDERS[channel_type], **settings}
    if channel_type in ("ig", "fb_page"):
        wire["post_type"] = "story" if kind == Kind.STORY else "post"
    return wire


def diff_paths(expected: Any, observed: Any, prefix: str = "") -> list[str]:
    """Paths where two canonical payloads differ. Values are never returned: a path is safe to log."""
    if isinstance(expected, dict) and isinstance(observed, dict):
        paths: list[str] = []
        for key in sorted(set(expected) | set(observed)):
            here = f"{prefix}.{key}" if prefix else str(key)
            if key not in expected or key not in observed:
                paths.append(here)
            else:
                paths.extend(diff_paths(expected[key], observed[key], here))
        return paths
    if isinstance(expected, list) and isinstance(observed, list):
        if len(expected) != len(observed):
            return [prefix or "$"]
        return [p for i, (a, b) in enumerate(zip(expected, observed)) for p in diff_paths(a, b, f"{prefix}[{i}]")]
    return [] if expected == observed else [prefix or "$"]


def _keyed(payload: dict[str, Any]) -> dict[str, Any]:
    """Channels by id, so a diff names the channel instead of a list position."""
    return {**payload, "channels": {c["config"]["id"]: c for c in payload["channels"]}}


def _observed_media(assets: Sequence[Asset], linked: Sequence[str], shown: Sequence[GuardMedia]) -> list[dict[str, Any]]:
    entries = []
    for index, item in enumerate(shown):
        if index >= len(assets):
            entries.append({"unexpected_path": item.path})
            continue
        entry = media_digest(assets[index])
        if index >= len(linked) or linked[index] != item.path:
            entry["postiz_path"] = item.path  # another upload than the one the factory made for this asset
        if assets[index].sha256 is not None:
            entry["sha256"] = item.sha256  # pinned bytes: the guard must report exactly these (None never matches)
        entries.append(entry)
    return entries


def observed_payload(expected: dict[str, Any], request: AdmitRequest, channel_id: str, kind: Kind,
                     assets: Sequence[Asset], linked: Sequence[str]) -> dict[str, Any]:
    """The approved payload with the guard's channel replaced by what the guard reports. Hashing it is the
    plan's "recompute the hash from the real bytes"; only the fields Postiz can show are replaced."""
    observed = copy.deepcopy(expected)
    observed["when_utc"] = request.publish_date.astimezone(timezone.utc).strftime(WHEN_FORMAT)
    entry = next(c for c in observed["channels"] if c["config"]["id"] == channel_id)
    config = entry["config"]
    entry["text"] = request.text
    config["external_id"] = request.integration_id
    if request.settings != postiz_wire_settings(config["type"], config["settings"], kind):
        # Not the wire form of the approved settings: carried verbatim, so the payload (and its hash) differs.
        config["settings"] = {"unverified_wire_settings": request.settings}
    entry["media"] = _observed_media(assets, linked, request.media)
    return observed


def decide(store: Store, tenants: Mapping[str, Tenant], request: AdmitRequest,
           clock: Callable[[], datetime]) -> Decision:
    """Journal and return the verdict for one guard call. `tenants` maps Postiz organisation id -> Tenant.

    Raises on anything unexpected (database error included): the caller turns that into a deny.
    """
    tenant = tenants.get(request.org_id)
    if tenant is None:
        return _refuse(store, request, None, "unknown_org", clock)
    link = store.db.execute("SELECT * FROM postiz_post WHERE postiz_post_id=?", (request.post_id,)).fetchone()
    if link is None:
        return _refuse(store, request, tenant.slug, "unknown_post", clock)
    if link["tenant_slug"] != tenant.slug:
        return _refuse(store, request, tenant.slug, "post_tenant_mismatch", clock)

    # Phase A: the slow, possibly self-correcting reads (approval re-check hashes files and may reset an
    # approval) happen before the writer lock is taken.
    slot = store.get_slot(tenant.slug, link["slot_id"])
    channel_id = link["channel_id"]
    needs_approval = tenant.approval.mode == "manual" or slot.kind in tenant.approval.require_for_kinds
    if needs_approval:
        slot = store.check_approval(slot)
    media = store.media(slot)
    links = _links(store, request.post_id)
    expected = store.payload(slot, media=media)
    observed = observed_payload(expected, request, channel_id, slot.kind, media, [path for _, path in links])
    observed_hash = payload_hash(observed)
    reasons = [f"content_mismatch:{p}" for p in diff_paths(_keyed(expected), _keyed(observed))]
    if not reasons and observed_hash != payload_hash(expected):
        reasons.append("content_mismatch")
    if [asset_id for asset_id, _ in links] != slot.media_ids:
        reasons.append("media_link_stale")
    if needs_approval and slot.approved_version == slot.version and slot.approved_hash != observed_hash:
        reasons.append("approval_hash_mismatch")

    return _settle(store, tenant, request, slot, media, channel_id, reasons, observed_hash, clock,
                   expected=expected, links=links)


def _links(store: Store, post_id: str) -> list[tuple[str, str]]:
    return [(r["asset_id"], r["media_path"]) for r in store.db.execute(
        "SELECT asset_id,media_path FROM postiz_post_media WHERE postiz_post_id=? ORDER BY position", (post_id,))]


def _settle(store: Store, tenant: Tenant, request: AdmitRequest, slot: Slot, media: list[Asset], channel_id: str,
            reasons: list[str], observed_hash: str, clock: Callable[[], datetime], *, expected: dict[str, Any],
            links: list[tuple[str, str]]) -> Decision:
    # Phase B: everything that depends on mutable state is read and written under one writer lock, and the
    # clock is read at the atomic step (hashing above may have taken a while). The WHOLE canonical payload is
    # compared again, not only the slot and its assets: a channel's config (integration, settings) and the Postiz
    # media links live in other rows and can change between the hash and this lock.
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        now = clock()
        if (store.get_slot(tenant.slug, slot.id) != slot or store.media(slot) != media
                or store.payload(slot, media=media) != expected or _links(store, request.post_id) != links):
            reasons.append("slot_changed")
        attempts = store.db.execute("SELECT attempt_id,step,state FROM attempt WHERE postiz_post_id=?",
                                    (request.post_id,)).fetchall()
        mine = next((r["state"] for r in attempts if r["step"] == request.step and r["attempt_id"] == request.attempt_id), None)
        reasons += _delivery_reasons(store, tenant.slug, slot.id, channel_id, request.step)
        # The send lead covers a transfer that may finish after the window opens, so it applies to EVERY call of
        # step `send` (a later album item or story uploads again) and never to `finalize`, which publishes what an
        # earlier `send` of the same attempt already uploaded (that `send` passed the lead; see _attempt_reasons).
        lead_media = (None if request.step == AttemptStep.FINALIZE or not media
                      else "video" if any(a.kind == "video" for a in media) else "photo")
        verdict = shabbat_check(now, tenant.shabbat_locations, lead_media)
        if not verdict.allowed:
            reasons += _shabbat_reasons(verdict)
        owner = store.active_publisher(tenant.slug, channel_id)
        if owner != ActivePublisher.FACTORY:
            reasons.append(f"channel_owner:{owner.value}")  # one publisher per channel: a Postiz send would double it
        candidate = slot.model_copy(update={"at": now, "channel_ids": [channel_id]})
        reasons += [f"policy:{v}" for v in plan_admit(candidate, tenant, store.history(tenant.slug),
                                                      channel_attempts=store.channel_attempts(tenant.slug))]
        if now - slot.at > timedelta(minutes=tenant.schedule.max_lateness_minutes):
            reasons.append("max_lateness")
        reasons += _attempt_reasons(store, request, attempts, mine)
        allowed = not reasons
        _journal_attempt(store, tenant.slug, slot.id, channel_id, request, mine, allowed, now)
        _record(store, request, tenant.slug, slot.id, "allow" if allowed else "deny", reasons, now)
    return Decision(allowed, tuple(reasons), tenant.slug, slot.id, observed_hash)


def _shabbat_reasons(verdict: Verdict) -> list[str]:
    """Stable codes from docs/automation-inventory.md CF-5. A computation error is told apart from a real Shabbat."""
    if verdict.is_error:
        return ["shabbat_unknown", f"shabbat_error:{verdict.code.value}"]
    return ["shabbat_deadline" if verdict.code == Code.SEND_DEADLINE else "shabbat_window"]


def _delivery_reasons(store: Store, tenant: str, slot_id: str, channel_id: str, step: AttemptStep) -> list[str]:
    if step == AttemptStep.COMMENT:
        return ["step_disabled:comment"]  # comments, plugs and repeat stay off for factory organisations (7.5 item 2)
    delivery = next((d for d in store.deliveries(tenant, slot_id) if d.channel_id == channel_id), None)
    if delivery is None:
        return ["delivery_missing"]  # the factory never started this delivery: UI, Public API, MCP or agent
    if delivery.state not in OPEN_DELIVERY:
        return [f"delivery_{delivery.state.value}"]  # published/unknown/failed/deferred is never admitted again
    return []


def _attempt_reasons(store: Store, request: AdmitRequest, attempts: Sequence[sqlite3.Row], mine: str | None) -> list[str]:
    """The one-shot rules (7.5 items 2a, 3a, 6) over the whole journal of this post. `attempts` is every row of the
    post (all steps), `mine` the state of this (step, attempt_id)."""
    reasons = []
    if mine in ("unknown", "done"):
        reasons.append("attempt_closed")
    elif mine == "denied":
        reasons.append("attempt_denied")
    if any(r["state"] in EFFECT_STATES and r["step"] == request.step and r["attempt_id"] != request.attempt_id
           for r in attempts):
        reasons.append("attempt_in_effect")
    # A step in doubt anywhere stops the whole post until the reconciler resolves it: no other step may go on
    # with a half-published post.
    if any(r["state"] == "unknown" and r["step"] != request.step for r in attempts):
        reasons.append("post_unknown")
    if request.step == AttemptStep.FINALIZE:
        send = next((r["state"] for r in attempts if r["step"] == AttemptStep.SEND and r["attempt_id"] == request.attempt_id), None)
        if send not in ("sent", "done", "unknown"):  # `unknown` is already named by post_unknown
            reasons.append("finalize_without_send")  # nothing of this attempt was uploaded, or its send was refused
    if store.db.execute("SELECT 1 FROM attempt_op WHERE postiz_post_id=? AND step=? AND attempt_id=? AND op_id=?",
                        (request.post_id, request.step, request.attempt_id, request.op_id)).fetchone():
        reasons.append("op_repeated")
    return reasons


def _journal_attempt(store: Store, tenant: str, slot_id: str, channel_id: str, request: AdmitRequest,
                     mine: str | None, allowed: bool, now: datetime) -> None:
    ts = utc_text(now)
    key = (request.post_id, request.step, request.attempt_id)
    if mine is None:
        state = "sent" if allowed else "denied"
        store.db.execute("""INSERT INTO attempt(tenant_slug,slot_id,channel_id,attempt_id,postiz_post_id,step,state,
            created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (tenant, slot_id, channel_id, request.attempt_id, request.post_id, request.step, state, ts, ts))
    elif allowed:  # `sent` again (next mutation of the same attempt) or `reserved` by another writer
        store.db.execute("UPDATE attempt SET state='sent',updated_at=? WHERE postiz_post_id=? AND step=? AND attempt_id=?",
                         (ts, *key))
    elif mine == "reserved":
        store.db.execute("UPDATE attempt SET state='denied',updated_at=? WHERE postiz_post_id=? AND step=? AND attempt_id=?",
                         (ts, *key))
    if allowed:
        store.db.execute("INSERT INTO attempt_op(tenant_slug,postiz_post_id,step,attempt_id,op_id,ts) VALUES(?,?,?,?,?,?)",
                         (tenant, request.post_id, request.step, request.attempt_id, request.op_id, ts))
    else:
        # A refusal inside an attempt that already began (any of its steps: a later album item, a finalize after the
        # send) leaves a post published in part: what was allowed may have had effect and is never retried
        # automatically. Only `sent` moves; `denied`, `unknown` and `done` are final.
        store.db.execute("UPDATE attempt SET state='unknown',updated_at=? WHERE postiz_post_id=? AND attempt_id=? AND state='sent'",
                         (ts, request.post_id, request.attempt_id))


def _record(store: Store, request: AdmitRequest, tenant_slug: str | None, slot_id: str | None, verdict: str,
            reasons: Sequence[str], now: datetime) -> None:
    store.db.execute("""INSERT INTO guard_event(id,ts,tenant_slug,postiz_org_id,postiz_post_id,slot_id,path,step,
        attempt_id,verdict,reasons) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     (new_id(), utc_text(now), tenant_slug, request.org_id, request.post_id, slot_id, request.path,
                      request.step, request.attempt_id, verdict, json.dumps(list(reasons))))


def _refuse(store: Store, request: AdmitRequest, tenant_slug: str | None, reason: str,
            clock: Callable[[], datetime]) -> Decision:
    with store.db:
        _record(store, request, tenant_slug, None, "deny", [reason], clock())
    return Decision(False, (reason,), tenant_slug)


def link_post(store: Store, tenant: str, slot_id: str, channel_id: str, postiz_post_id: str,
              media_paths: Sequence[str]) -> None:
    """Record that `postiz_post_id` is the Postiz post of this slot x channel and where each asset was uploaded.

    The factory calls it BEFORE the Postiz workflow can start. Calling it again for the same post replaces the
    media paths (a draft re-upload); a second post for the same slot x channel is refused.
    """
    slot = store.get_slot(tenant, slot_id)
    if channel_id not in slot.channel_ids:
        raise ValueError(f"slot {slot_id} does not target channel {channel_id}")
    if len(media_paths) != len(slot.media_ids) or any(not p for p in media_paths):
        raise ValueError("one non-empty Postiz media path per slot asset is required")
    try:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            row = store.db.execute("SELECT postiz_post_id FROM postiz_post WHERE tenant_slug=? AND slot_id=? AND channel_id=?",
                                   (tenant, slot_id, channel_id)).fetchone()
            if row is None:
                store.db.execute("INSERT INTO postiz_post VALUES(?,?,?,?,?)",
                                 (postiz_post_id, tenant, slot_id, channel_id, utc_text(datetime.now(timezone.utc))))
            elif row[0] != postiz_post_id:
                raise ValueError(f"{slot_id}/{channel_id} is already linked to Postiz post {row[0]}")
            else:
                store.db.execute("DELETE FROM postiz_post_media WHERE postiz_post_id=?", (postiz_post_id,))
            store.db.executemany("INSERT INTO postiz_post_media VALUES(?,?,?,?,?)",
                                 [(postiz_post_id, i, tenant, asset_id, path)
                                  for i, (asset_id, path) in enumerate(zip(slot.media_ids, media_paths))])
            store._event(tenant, "postiz_post_linked", slot_id=slot_id,
                         details={"channel_id": channel_id, "postiz_post_id": postiz_post_id})
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"cannot link Postiz post {postiz_post_id}: {exc}") from exc
