"""Admission: the factory's answers to the Postiz guard (PLAN 7.5, docs/guard-contract.md).

The guard (fork patch P1) delegates these decisions to the factory:

* `phase: reserve` before a provider method that can publish (`post`, `postPending`, `finalizePost`). `decide` is the
  ONLY place where Shabbat, approval, planner limits, facts of the post and the content check meet. An allow opens a
  reservation (attempt) with a lease that holds the fence of (post, step) until the report.
* `phase: step` before EVERY non-GET request inside that method. `decide_step` journals the step and its verdict in
  one transaction BEFORE answering. The lease bounds the first step. The journal and live slot policy decide
  whether the attempt can continue.
* `phase: step` with `context` (`connect`, `unclassified`): requests outside any attempt. `decide_context`.
* `phase: automation`: agent tool and nonpublishing email checks, outside any attempt. `decide_automation`.

The report (`POST /policy/report`) is stored by guard_journal.record_report. Any unexpected exception here is turned
into a deny by the caller (api/policy.py).

Content check (reserve of `send`): what Postiz is about to send (text, date, integration, settings, media paths) is
put into the approved canonical payload (`Store.payload`) in place of the approved values and hashed again. Equal
hashes mean "what goes out is what was approved"; a difference is named by field path, never by value.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, Field

from . import guard_journal
from .config import Tenant
from .guard_journal import LEASE, STEP_OF_METHOD
from .models import ActivePublisher, Asset, Kind, Model, Slot, new_id
from .planner import admit as plan_admit
from .publishers.postiz import PROMOTION_REJECTED, PROMOTION_STAGES, PROVIDERS
from .shabbat import Code, Verdict, check as shabbat_check
from .storage import Store, media_digest, payload_hash, utc_text

PLATFORM_KEY_ID = "platform"
TELEGRAM_BOT_API_HOST = "api.telegram.org"
CONNECT_PATHS = ("/sendMessage", "/deleteMessage")  # docs/guard-contract.md section 5
WHEN_FORMAT = "%Y-%m-%dT%H:%MZ"  # same minute precision as storage.execution_payload
ENTRY_PATHS = ("ui", "api", "mcp", "agent")
MEDIA_KIND = {"image": "photo", "video": "video"}

IdStr = Annotated[str, Field(min_length=1, max_length=128)]


# --- the wire (docs/guard-contract.md "Request bodies") ----------------------------------------------------------

class Integration(Model):
    id: str | None = Field(max_length=128)
    providerIdentifier: str = Field(min_length=1, max_length=64)
    internalId: str | None = Field(max_length=256)


class PostFacts(Model):
    """The Postiz `Post` row as the guard read it from Postiz's database (not from the caller)."""
    id: IdStr
    organizationId: str | None = Field(default=None, max_length=128)
    publishDate: AwareDatetime | None = None
    intervalInDays: int | None = None
    state: str | None = Field(default=None, max_length=32)
    creationMethod: str | None = Field(default=None, max_length=32)
    deletedAt: AwareDatetime | None = None


class Temporal(Model):
    workflowId: str = Field(max_length=256)
    runId: str = Field(max_length=256)
    activityId: str = Field(max_length=256)
    attempt: int = Field(ge=0)


class ReserveRequest(Model):
    phase: Literal["reserve"]
    org: str | None = Field(max_length=128)
    integration: Integration
    post: PostFacts | None
    method: str = Field(min_length=1, max_length=64)
    payload: Any
    temporal: Temporal | None
    guard_flags: list[str] = Field(max_length=20)


class EgressRequest(Model):
    method: str = Field(min_length=1, max_length=16)
    host: str = Field(max_length=255)
    path: str = Field(max_length=2048)


class StepRequest(Model):
    phase: Literal["step"]
    attempt_id: IdStr
    seq: int = Field(ge=1, le=100_000)
    request: EgressRequest
    prev_outcome: Literal["ok", "throttled", "rejected", "ambiguous", "denied", "pending"] | None


class ContextRequest(Model):
    phase: Literal["step"]
    context: Literal["connect", "unclassified"]
    provider: str | None = Field(default=None, max_length=64)
    method: str | None = Field(default=None, max_length=128)
    request: EgressRequest


class ProbeRequest(Model):
    phase: Literal["probe"]


class AutomationRequest(Model):
    phase: Literal["automation"]
    org: str | None = Field(max_length=128)
    surface: Literal["agent_tool", "email"]
    action: str = Field(min_length=1)
    features: list[Literal["comments"]]


AdmitBody = ReserveRequest | StepRequest | ContextRequest | ProbeRequest | AutomationRequest


def parse_admit(body: bytes) -> AdmitBody:
    """Pick the model by `phase` (and `context`), then validate strictly. Raises ValueError on anything else."""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    phase = data.get("phase")
    if phase == "reserve":
        return ReserveRequest.model_validate(data)
    if phase == "step":
        return (ContextRequest if "context" in data else StepRequest).model_validate(data)
    if phase == "probe":
        return ProbeRequest.model_validate(data)
    if phase == "automation":
        return AutomationRequest.model_validate(data, strict=True)
    raise ValueError("unknown phase")


@dataclass(frozen=True)
class Decision:
    allow: bool
    reasons: tuple[str, ...] = ()
    tenant_slug: str | None = None
    slot_id: str | None = None
    content_hash: str | None = None  # reserve of `send`: the hash recomputed from the guard's view
    attempt_id: str | None = None
    lease_until: datetime | None = None
    step: str | None = None


# --- the content check ---------------------------------------------------------------------------------------------

@dataclass
class GuardView:
    """What Postiz will send for a `send` reservation: `payload.posts[0]` plus the post's date and integration."""
    text: Any = None
    settings: Any = None
    media: list[dict[str, Any]] = field(default_factory=list)
    publish_date: datetime | None = None
    integration_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def guard_view(request: ReserveRequest) -> tuple[GuardView, list[str]]:
    """Parse `payload` leniently (Postiz may add fields over versions) but every content-bearing field is checked."""
    view = GuardView(publish_date=request.post.publishDate if request.post else None,
                     integration_id=request.integration.id)
    payload = request.payload
    posts = payload.get("posts") if isinstance(payload, dict) else None
    if not isinstance(posts, list) or len(posts) != 1 or not isinstance(posts[0], dict):
        return view, ["content_mismatch:posts"]  # a factory post is exactly one value, no thread, no comments
    post = posts[0]
    view.text, view.settings = post.get("message"), post.get("settings")
    media = post.get("media") or []
    if not isinstance(media, list) or not all(isinstance(m, dict) and isinstance(m.get("path"), str) for m in media):
        return view, ["content_mismatch:media"]
    view.media = media
    if post.get("poll"):
        view.extra["poll"] = True
    return view, []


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


def _observed_media(assets: Sequence[Asset], linked: Sequence[str], shown: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Media are bound by path: the factory recorded the Postiz upload path of each pinned asset (`link_post`), and
    Postiz never overwrites an uploaded path (FACTORY-PATCHES 13.6.4, 13.6.12). A sha256 the guard adds is compared too."""
    entries = []
    for index, item in enumerate(shown):
        if index >= len(assets):
            entries.append({"unexpected_path": item["path"]})
            continue
        asset = assets[index]
        entry = media_digest(asset)
        if index >= len(linked) or linked[index] != item["path"]:
            entry["postiz_path"] = item["path"]  # another upload than the one the factory made for this asset
        if item.get("sha256") is not None and item.get("sha256") != asset.sha256:
            entry["sha256"] = item.get("sha256")
        shown_kind = MEDIA_KIND.get(item.get("type"), item.get("type")) if item.get("type") is not None else None
        if shown_kind is not None and shown_kind != asset.kind:
            entry["kind"] = shown_kind
        for key in ("alt", "thumbnail"):  # the factory never sets them: any value is content nobody approved
            if item.get(key):
                entry[key] = item[key]
        entries.append(entry)
    return entries


def observed_payload(expected: dict[str, Any], view: GuardView, channel_id: str, kind: Kind,
                     assets: Sequence[Asset], linked: Sequence[str]) -> dict[str, Any]:
    """The approved payload with the guard's channel replaced by what the guard reports. Hashing it is the
    plan's "recompute the hash from what goes out"; only the fields Postiz can show are replaced."""
    observed = copy.deepcopy(expected)
    observed["when_utc"] = (view.publish_date.astimezone(timezone.utc).strftime(WHEN_FORMAT)
                            if view.publish_date is not None else None)
    entry = next(c for c in observed["channels"] if c["config"]["id"] == channel_id)
    config = entry["config"]
    entry["text"] = view.text
    config["external_id"] = view.integration_id
    if view.settings != postiz_wire_settings(config["type"], config["settings"], kind):
        # Not the wire form of the approved settings: carried verbatim, so the payload (and its hash) differs.
        config["settings"] = {"unverified_wire_settings": view.settings}
    entry["media"] = _observed_media(assets, linked, view.media)
    entry.update(view.extra)
    return observed


# --- shared rules ------------------------------------------------------------------------------------------------

def entry_path(post: PostFacts | None) -> str:
    method = (post.creationMethod or "").lower() if post else ""
    if method == "web":
        return "ui"  # Postiz stores WEB for posts created in its browser composer.
    return method if method in ENTRY_PATHS else "unknown"


def _shabbat_reasons(verdict: Verdict) -> list[str]:
    """Stable codes from docs/automation-inventory.md CF-5. A computation error is told apart from a real Shabbat."""
    if verdict.is_error:
        return ["shabbat_unknown", f"shabbat_error:{verdict.code.value}"]
    return ["shabbat_deadline" if verdict.code == Code.SEND_DEADLINE else "shabbat_window"]


def _shabbat(now: datetime, tenant: Tenant, step: str, media: Sequence[Asset]) -> list[str]:
    # The send lead covers a transfer that may end after the window opens, so it applies to the reservation of
    # `send` AND to every step of it (a later album item uploads again). `finalize` publishes what an earlier send
    # uploaded: only the window holds it.
    lead = None if step != "send" or not media else "video" if any(a.kind == "video" for a in media) else "photo"
    verdict = shabbat_check(now, tenant.shabbat_locations, lead)
    return [] if verdict.allowed else _shabbat_reasons(verdict)


def _owner_reasons(store: Store, tenant: str, channel_id: str) -> list[str]:
    owner = store.active_publisher(tenant, channel_id)
    return [] if owner == ActivePublisher.FACTORY else [f"channel_owner:{owner.value}"]


def _live_rules(store: Store, tenant: Tenant, slot: Slot, channel_id: str, post_id: str, step: str,
                media: Sequence[Asset], now: datetime) -> list[str]:
    """What can change between two HTTP requests of one attempt, checked before EACH of them (MANIFEST: Shabbat,
    approval and limits before every publishing request): the Shabbat window and lead, the owner of the channel,
    the promotion evidence, and the planner (approval, caps, gap, working hours, blackout, cancel, missed).
    Runs inside the caller's BEGIN IMMEDIATE, on the decision clock."""
    row = store.db.execute("SELECT external_ids FROM delivery WHERE tenant_slug=? AND slot_id=? AND channel_id=?",
                           (tenant.slug, slot.id, channel_id)).fetchone()
    reasons = []
    if row is None:
        reasons.append("delivery_missing")
    else:
        ids = json.loads(row["external_ids"])
        if (not isinstance(ids, dict) or ids.get("post_id") != post_id or ids.get("stage") not in PROMOTION_STAGES
                or ids.get(PROMOTION_REJECTED, False) is not False):
            reasons.append("promotion_unproven")
    reasons += _shabbat(now, tenant, step, media)
    reasons += _owner_reasons(store, tenant.slug, channel_id)
    candidate = slot.model_copy(update={"at": now, "channel_ids": [channel_id]})
    reasons += [f"policy:{v}" for v in plan_admit(candidate, tenant, store.history(tenant.slug),
                                                  channel_attempts=store.channel_attempts(tenant.slug))]
    return reasons


def _needs_approval(tenant: Tenant, slot: Slot) -> bool:
    return tenant.approval.mode == "manual" or slot.kind in tenant.approval.require_for_kinds


def _record(store: Store, *, tenant_slug: str | None, org: str, post_id: str, slot_id: str | None, path: str,
            step: str, attempt_id: str, verdict: str, reasons: Sequence[str], now: datetime) -> None:
    store.db.execute("""INSERT INTO guard_event(id,ts,tenant_slug,postiz_org_id,postiz_post_id,slot_id,path,step,
        attempt_id,verdict,reasons) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     (new_id(), utc_text(now), tenant_slug, org, post_id, slot_id, path, step, attempt_id, verdict,
                      json.dumps(list(reasons))))


def _refuse(store: Store, clock: Callable[[], datetime], reasons: Sequence[str], *, tenant_slug: str | None,
            org: str, post_id: str = "", slot_id: str | None = None, path: str = "unknown", step: str = "unknown",
            attempt_id: str = "") -> Decision:
    with store.db:
        _record(store, tenant_slug=tenant_slug, org=org, post_id=post_id, slot_id=slot_id, path=path, step=step,
                attempt_id=attempt_id, verdict="deny", reasons=reasons, now=clock())
    return Decision(False, tuple(reasons), tenant_slug, slot_id)


def _links(store: Store, post_id: str) -> list[tuple[str, str]]:
    return [(r["asset_id"], r["media_path"]) for r in store.db.execute(
        "SELECT asset_id,media_path FROM postiz_post_media WHERE postiz_post_id=? ORDER BY position", (post_id,))]


# --- phase: reserve --------------------------------------------------------------------------------------------

def decide(store: Store, tenants: Mapping[str, Tenant], request: ReserveRequest, clock: Callable[[], datetime], *,
           key_id: str, lease: timedelta = LEASE) -> Decision:
    """Journal and return the verdict for one reservation. `tenants` maps Postiz organisation id -> Tenant and
    `key_id` is the AUTHENTICATED key (api/policy.py checked the signature with it). Raises on anything unexpected
    (database error included): the caller turns that into a deny."""
    post_id = request.post.id if request.post else ""
    path = entry_path(request.post)
    step = STEP_OF_METHOD.get(request.method, "unknown")
    tenant = tenants.get(key_id)
    if tenant is None:  # the platform key signs no post: it can never reserve
        return _refuse(store, clock, ["platform_key"], tenant_slug=None, org=key_id, post_id=post_id, path=path,
                       step=step)
    early: list[str] = []
    if request.org != key_id:
        early.append("org_key_mismatch")  # one organisation's key never speaks for another's post
    early += [f"guard_flag:{flag}"[:64] for flag in request.guard_flags]  # the guard refuses these itself
    if step == "comment":
        early.append("step_disabled:comment")  # comments, plugs and repeat stay off for factory organisations
    elif step == "unknown":
        early.append(f"method_disabled:{request.method}")
    if request.post is None:
        early.append("unknown_post")
    if early:
        return _refuse(store, clock, early, tenant_slug=tenant.slug, org=key_id, post_id=post_id, path=path,
                       step=step)
    link = store.db.execute("SELECT * FROM postiz_post WHERE postiz_post_id=?", (post_id,)).fetchone()
    if link is None:
        return _refuse(store, clock, ["unknown_post"], tenant_slug=tenant.slug, org=key_id, post_id=post_id,
                       path=path, step=step)
    if link["tenant_slug"] != tenant.slug:
        return _refuse(store, clock, ["post_tenant_mismatch"], tenant_slug=tenant.slug, org=key_id, post_id=post_id,
                       path=path, step=step)
    facts = request.post
    reasons: list[str] = []
    if facts.organizationId is not None and facts.organizationId != key_id:
        reasons.append("post_org_mismatch")
    if facts.deletedAt is not None:
        reasons.append("post_deleted")
    if facts.intervalInDays:
        reasons.append("post_repeat")

    # Phase A: the slow, possibly self-correcting reads (the approval re-check hashes files and may reset an
    # approval) happen before the writer lock is taken.
    slot = store.get_slot(tenant.slug, link["slot_id"])
    channel_id = link["channel_id"]
    needs_approval = _needs_approval(tenant, slot)
    if needs_approval:
        slot = store.check_approval(slot)
    media = store.media(slot)
    links = _links(store, post_id)
    expected = store.payload(slot, media=media)
    content_hash = payload_hash(expected)
    if step == "send":
        view, problems = guard_view(request)
        reasons += problems
        observed = observed_payload(expected, view, channel_id, slot.kind, media, [p for _, p in links])
        content_hash = payload_hash(observed)
        mismatch = [f"content_mismatch:{p}" for p in diff_paths(_keyed(expected), _keyed(observed))]
        if not mismatch and content_hash != payload_hash(expected):
            mismatch.append("content_mismatch")
        reasons += [r for r in mismatch if r not in reasons]
        if [asset_id for asset_id, _ in links] != slot.media_ids:
            reasons.append("media_link_stale")
    if needs_approval and slot.approved_version == slot.version and slot.approved_hash != content_hash:
        reasons.append("approval_hash_mismatch")
    return _settle(store, tenant, request, clock, reasons, slot=slot, media=media, expected=expected, links=links,
                   channel_id=channel_id, step=step, path=path, key_id=key_id, content_hash=content_hash,
                   needs_approval=needs_approval, lease=lease)


def _settle(store: Store, tenant: Tenant, request: ReserveRequest, clock: Callable[[], datetime], reasons: list[str], *,
            slot: Slot, media: list[Asset], expected: dict[str, Any], links: list[tuple[str, str]], channel_id: str,
            step: str, path: str, key_id: str, content_hash: str, needs_approval: bool, lease: timedelta) -> Decision:
    # Phase B: everything that depends on mutable state is read and written under one writer lock, and the decision
    # clock is read at the atomic step. The WHOLE canonical payload is compared again, not only the slot and its
    # assets: a channel's config and the Postiz media links live in other rows and can change meanwhile.
    post_id = request.post.id
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        now = clock()
        if (store.get_slot(tenant.slug, slot.id) != slot or store.media(slot) != media
                or store.payload(slot, media=media) != expected or _links(store, post_id) != links):
            reasons.append("slot_changed")
        reasons += _live_rules(store, tenant, slot, channel_id, post_id, step, media, now)
        if step == "send" and now - slot.at > timedelta(minutes=tenant.schedule.max_lateness_minutes):
            reasons.append("max_lateness")  # a late START is refused; a finalize continues what started in time
        reasons += guard_journal.fence_reasons(store, tenant.slug, post_id, step, now)
        if step == "finalize":
            reasons += [r for r in _finalize_reasons(store, tenant, request, slot, post_id) if r not in reasons]
        attempt_id, lease_until = "", None
        if not reasons:
            attempt_id, lease_until = guard_journal.open_attempt(
                store, tenant_slug=tenant.slug, post_id=post_id, slot_id=slot.id, channel_id=channel_id, step=step,
                method=request.method, path=path, integration_id=request.integration.id, slot_version=slot.version,
                approved_hash=slot.approved_hash if needs_approval else None, content_hash=content_hash,
                temporal=request.temporal.model_dump() if request.temporal else None, now=now, lease=lease)
        _record(store, tenant_slug=tenant.slug, org=key_id, post_id=post_id, slot_id=slot.id, path=path, step=step,
                attempt_id=attempt_id, verdict="deny" if reasons else "allow", reasons=reasons, now=now)
    return Decision(not reasons, tuple(reasons), tenant.slug, slot.id, content_hash, attempt_id or None, lease_until, step)


def _finalize_reasons(store: Store, tenant: Tenant, request: ReserveRequest, slot: Slot, post_id: str) -> list[str]:
    """A finalize publishes what a send of THIS tenant uploaded: the send must be published, of the current slot
    version, and the finalize must go to the same Postiz integration (the fork takes the target from it) under the
    same organisation (`org` = key, checked earlier; the post row's organisation, when the guard sends it)."""
    sends = [r for r in guard_journal.attempts_of_post(store, tenant.slug, post_id)
             if r["step"] == "send" and r["state"] == "published"]
    if not sends:
        return ["finalize_without_send"]
    reasons: list[str] = []
    if not any(r["slot_version"] == slot.version for r in sends):
        reasons.append("slot_changed")  # the send that was published was another version of the slot
    if request.integration.id is None or all(r["integration_id"] != request.integration.id for r in sends):
        reasons.append("integration_mismatch")
    return reasons


# --- phase: step -------------------------------------------------------------------------------------------------

def decide_step(store: Store, tenants: Mapping[str, Tenant], request: StepRequest, clock: Callable[[], datetime], *,
                key_id: str, lease: timedelta = LEASE) -> Decision:
    """One non-GET request of a reserved attempt. The step row and its verdict are written in the same transaction,
    before the answer: a worker that dies after an allow leaves a step without outcome, which reads as unknown.

    The rules of the reservation that can change between two requests run again here, the same code as `decide`:
    the approval is re-checked against the files (`Store.check_approval`), the content hash of the slot is taken
    again and compared with the reserved one, and `_live_rules` rechecks promotion, Shabbat, owner and the planner.

    Everything the database holds (slot, approval columns and record, asset rows, channel config) is read INSIDE the
    BEGIN IMMEDIATE that journals the step: a write committed after any earlier read cannot slip past (Sol A2). Only
    the file re-hash runs before the lock: the bytes on disk are outside the database, and hashing a video under the
    writer lock would hold every other writer; it resets a stale approval, which the locked read then sees."""
    tenant = tenants.get(key_id)
    if tenant is None:
        return _refuse(store, clock, ["platform_key"], tenant_slug=None, org=key_id, attempt_id=request.attempt_id)
    row = store.db.execute("SELECT * FROM guard_attempt WHERE tenant_slug=? AND attempt_id=?",
                           (tenant.slug, request.attempt_id)).fetchone()
    if row is None:  # also another organisation's attempt: its existence is not revealed
        return _refuse(store, clock, ["unknown_attempt"], tenant_slug=tenant.slug, org=key_id,
                       attempt_id=request.attempt_id)
    slot = store.get_slot(tenant.slug, row["slot_id"])
    if _needs_approval(tenant, slot):
        store.check_approval(slot)  # the files: may reset the approval (its own commit), outside the writer lock
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        now = clock()
        row = store.db.execute("SELECT * FROM guard_attempt WHERE attempt_id=?", (request.attempt_id,)).fetchone()
        reasons = guard_journal.step_reasons(store, row, request.seq, request.prev_outcome, now)
        fresh = store.get_slot(tenant.slug, row["slot_id"])
        media = store.media(fresh)
        current_hash = payload_hash(store.payload(fresh, media=media))
        if fresh.cancelled:
            reasons.append("slot_cancelled")  # the operator's cancel stops the next request, not only the next post
        elif fresh.version != row["slot_version"] or current_hash != row["content_hash"]:
            reasons.append("slot_changed")  # another version, other files, or a changed channel config
        if row["approved_hash"] is not None and (
                fresh.approved_version != fresh.version or fresh.approved_hash != row["approved_hash"]
                or current_hash != fresh.approved_hash or not store._journaled(fresh)):
            reasons.append("approval_withdrawn")  # withdrawn, reset (other bytes), or no longer covering the payload
        reasons += [r for r in _live_rules(store, tenant, fresh, row["channel_id"], row["postiz_post_id"],
                                          row["step"], media, now)
                    if r not in reasons]
        allowed = not reasons
        guard_journal.journal_step(store, row, seq=request.seq, method=request.request.method,
                                   host=request.request.host, path=request.request.path,
                                   prev_outcome=request.prev_outcome, allowed=allowed, reasons=reasons, now=now,
                                   lease=lease)
        _record(store, tenant_slug=tenant.slug, org=key_id, post_id=row["postiz_post_id"], slot_id=row["slot_id"],
                path=row["path"], step=row["step"], attempt_id=row["attempt_id"],
                verdict="allow" if allowed else "deny", reasons=reasons, now=now)
    return Decision(allowed, tuple(reasons), tenant.slug, row["slot_id"], attempt_id=row["attempt_id"],
                    step=row["step"])


# --- phase: step with a context ------------------------------------------------------------------------------------

def is_connect_call(request: ContextRequest) -> bool:
    """The only requests `context: connect` may allow: the Telegram Bot API methods of the channel connect flow
    (telegram.provider.ts: the "Connection Successful" message and the deletes around it), POST to the Bot API host."""
    egress = request.request
    return (request.context == "connect" and egress.method.upper() == "POST"
            and egress.host.lower() == TELEGRAM_BOT_API_HOST and egress.path in CONNECT_PATHS)


def decide_context(store: Store, tenants: Sequence[Tenant], request: ContextRequest,
                   clock: Callable[[], datetime], *, key_id: str) -> Decision:
    """`connect`: a mutating Telegram Bot API call while a channel is connected, outside any post. It publishes
    nothing of a tenant, so the platform window decides: the union of the places of EVERY tenant (with or without a
    Postiz organisation) and the platform's own (`shabbat.check` adds them). Only the connect methods are allowed;
    any other request under `connect` is a deny. `unclassified`: a provider method nobody classified made a non-GET;
    always a deny, journaled for the operator."""
    with store.db:
        now = clock()
        if request.context == "connect":
            locations = [place for tenant in tenants for place in tenant.shabbat_locations]
            verdict = shabbat_check(now, locations)
            reasons = [] if is_connect_call(request) else ["connect_method_disabled"]
            if key_id != PLATFORM_KEY_ID:
                reasons.append("connect_needs_platform_key")  # an organisation key speaks only inside its attempts
            reasons += [] if verdict.allowed else _shabbat_reasons(verdict)
        else:
            reasons = [f"unclassified_method:{request.method or 'unknown'}"[:128]]
        _record(store, tenant_slug=None, org=key_id, post_id="", slot_id=None, path="unknown", step=request.context,
                attempt_id="", verdict="deny" if reasons else "allow", reasons=reasons, now=now)
    return Decision(not reasons, tuple(reasons))


# --- phase: automation --------------------------------------------------------------------------------------------

def is_platform_email_call(request: AutomationRequest) -> bool:
    return (request.surface == "email" and request.org is None and request.action == "send"
            and not request.features)


def decide_automation(store: Store, tenants: Mapping[str, Tenant], everyone: Sequence[Tenant],
                      request: AutomationRequest, clock: Callable[[], datetime], *, key_id: str) -> Decision:
    """Check automation before the tool or email runs. Publishing still goes through reserve and step."""
    tenant = tenants.get(key_id)
    reasons: list[str] = []
    if request.surface == "agent_tool":
        if tenant is None:
            reasons.append("platform_key")
        elif request.org != key_id:
            reasons.append("org_key_mismatch")
        if request.features:
            reasons.append("comments_disabled")
    elif key_id != PLATFORM_KEY_ID:
        reasons.append("email_needs_platform_key")
    elif not is_platform_email_call(request):
        reasons.append("email_request_disabled")

    now = clock()
    if not reasons:
        locations = (tenant.shabbat_locations if tenant is not None
                     else [place for owner in everyone for place in owner.shabbat_locations])
        verdict = shabbat_check(now, locations)
        if not verdict.allowed:
            reasons = _shabbat_reasons(verdict)
    if reasons:
        with store.db:
            _record(store, tenant_slug=tenant.slug if tenant is not None else None, org=key_id, post_id="",
                    slot_id=None, path="agent" if request.surface == "agent_tool" else "unknown", step="unknown",
                    attempt_id="", verdict="deny", reasons=reasons, now=now)
    return Decision(not reasons, tuple(reasons))


# --- linking a Postiz post to its slot x channel ---------------------------------------------------------------------

def link_post(store: Store, tenant: str, slot_id: str, channel_id: str, postiz_post_id: str,
              media_paths: Sequence[str]) -> None:
    """Record that `postiz_post_id` is the Postiz post of this slot x channel and where each asset was uploaded.

    The factory calls it BEFORE the Postiz workflow can start. Calling it again for the same post replaces the
    media paths (a draft re-upload); a second post for the same slot x channel is refused.
    """
    try:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            slot = store.get_slot(tenant, slot_id)
            if channel_id not in slot.channel_ids:
                raise ValueError(f"slot {slot_id} does not target channel {channel_id}")
            if len(media_paths) != len(slot.media_ids) or any(not p for p in media_paths):
                raise ValueError("one non-empty Postiz media path per slot asset is required")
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
