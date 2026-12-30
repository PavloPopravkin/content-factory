from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import sqlite3

import httpx

from . import admission, guard_journal, shabbat
from .config import Channel, Tenant
from .models import ActivePublisher, Asset, Delivery, Result, Slot, State, is_imported_delivery_key
from .planner import admit, blackout_violations, shabbat_violations
from .publishers import DryPublisher, MetaPublisher, PostizPublisher, TelegramPublisher
from .publishers.base import PolicyBlocked, PublishDeferred, Publisher, PublisherError, PublishRejected
from .publishers.postiz import (DraftRef, PROMOTION_REJECTED, PROMOTION_STAGES, STAGE_VERIFIED,
                                 draft_caption_fingerprint, guard_doubt_error, minute)
from .storage import Store, YOURHELP_TGCAMP, utc_text

log = logging.getLogger(__name__)
BEAT_SERVICE = "tick"  # service_beat.service of this loop; health.py reads it (PLAN 7.5 item 6, T5.3)


@dataclass
class MirrorReport:
    synced: int = 0
    removed: int = 0
    deferred: int = 0
    failed: int = 0


@dataclass
class TickReport:
    published: int = 0
    accepted: int = 0
    failed: int = 0
    unknown: int = 0
    blocked: int = 0
    skipped: int = 0
    reconciled: int = 0
    deferred: int = 0
    missed: int = 0
    mirror: MirrorReport | None = None

    def __str__(self) -> str:
        counts = [f"{key}={value}" for key, value in vars(self).items() if key != "mirror"]
        if self.mirror is not None:
            counts.extend(f"mirror_{key}={value}" for key, value in vars(self.mirror).items())
        return " ".join(counts)


def publisher_for(channel: Channel, client: httpx.Client, gate: Callable[[], None],
                  checkpoint: Callable[[Result], None]) -> Publisher:
    options = {"gate": gate, "checkpoint": checkpoint}
    if channel.publisher == "dry":
        return DryPublisher(client, **options)
    secret = os.environ.get(channel.secret_ref)
    if not secret:
        raise ValueError(f"missing publisher credential env var {channel.secret_ref}")
    if channel.publisher == "telegram":
        return TelegramPublisher(client, secret, channel.external_id, **options)
    if channel.publisher == "meta":
        return MetaPublisher(client, secret, graph_version=os.environ.get("CF_META_GRAPH_VERSION", "v25.0"), **options)
    url = os.environ.get("CF_POSTIZ_URL")
    if not url:
        raise ValueError("CF_POSTIZ_URL is required for postiz publisher")
    return PostizPublisher(client, secret, url, **options)


Factory = Callable[[Channel, httpx.Client, Callable[[], None], Callable[[Result], None]], Publisher]


_DRAFT_KEY = "tenant_slug=? AND slot_id=? AND channel_id=?"
_MIRROR_INTERVAL = timedelta(minutes=2)
_MIRROR_REJECTION_BACKOFF = timedelta(minutes=15)
_MIRROR_MAX_WRITE_BACKOFF = timedelta(hours=1)
_warned_postiz_scopes: set[str] = set()


def _draft_ref(row: sqlite3.Row) -> DraftRef:
    assert row["post_id"] is not None
    return DraftRef(row["post_id"], row["publish_date"], row["fingerprint"], pending_date=row["pending_date"])


def _wire_draft_update(store: Store, adapter: PostizPublisher, key: tuple[str, str, str]) -> None:
    def after(post_id: str, date: str, caption: str) -> None:
        # A successful rewrite invalidates the old wire fingerprint. GET /posts determines the new one
        # after Postiz normalizes the content. A 429 on that read must leave the rewrite retryable.
        with store.db:
            store.db.execute(f"""UPDATE postiz_draft SET publish_date=?,pending_date=NULL,fingerprint=?,slot_hash=NULL
                WHERE {_DRAFT_KEY} AND post_id=?""", (date, draft_caption_fingerprint(caption), *key, post_id))

    def verified(post_id: str, digest: str) -> None:
        with store.db:
            store.db.execute(f"UPDATE postiz_draft SET fingerprint=? WHERE {_DRAFT_KEY} AND post_id=?",
                             (digest, *key, post_id))

    def replace(old_id: str, post_id: str, date: str) -> None:
        with store.db:
            store.db.execute(f"""UPDATE postiz_draft SET post_id=?,publish_date=?,pending_date=NULL,
                fingerprint=NULL,slot_hash=NULL WHERE {_DRAFT_KEY} AND post_id=?""", (post_id, date, *key, old_id))

    adapter.after_draft_update = after
    adapter.record_draft_fingerprint = verified
    adapter.record_replacement = replace


def _sync_draft(store: Store, adapter: PostizPublisher, slot: Slot, channel: Channel,
                row: sqlite3.Row | None, media: list[Asset], slot_hash: str,
                work: sqlite3.Row | None) -> None:
    key = (slot.tenant_slug, slot.id, channel.id)
    db = store.db
    uploads = tuple(json.loads(work["uploads"])) if (
        work is not None and work["slot_hash"] == slot_hash and work["upload_scope"] == adapter.rate_scope
        and work["uploads"] is not None) else ()

    def before_create() -> None:
        with db:
            db.execute("""INSERT INTO postiz_draft (tenant_slug,slot_id,channel_id,publish_date,fingerprint)
                          VALUES (?,?,?,?,?)""",
                       (*key, minute(slot.at), draft_caption_fingerprint(slot.for_channel(channel.id).caption)))

    def before_update(post_id: str, current_date: str, date: str) -> None:
        with db:
            db.execute(f"""UPDATE postiz_draft SET publish_date=?,pending_date=?,slot_hash=NULL
                WHERE {_DRAFT_KEY} AND post_id=?""", (current_date, date, *key, post_id))

    def note(ids: dict) -> None:
        with db:
            if "uploads" in ids:
                db.execute("""INSERT INTO postiz_mirror_work
                    (tenant_slug,slot_id,channel_id,slot_hash,upload_scope,uploads)
                    VALUES (?,?,?,?,?,?) ON CONFLICT(tenant_slug,slot_id,channel_id)
                    DO UPDATE SET slot_hash=excluded.slot_hash,upload_scope=excluded.upload_scope,
                    uploads=excluded.uploads""", (*key, slot_hash, adapter.rate_scope, json.dumps(ids["uploads"])))
            elif ids.get("stage") == STAGE_VERIFIED:
                db.execute(f"""UPDATE postiz_draft SET fingerprint=?,slot_hash=? WHERE {_DRAFT_KEY}""",
                           (ids["fingerprint"], slot_hash, *key))
            elif row is None and "post_id" in ids:
                db.execute(f"UPDATE postiz_draft SET post_id=?,publish_date=? WHERE {_DRAFT_KEY}",
                           (ids["post_id"], ids["publish_date"], *key))

    existing = _draft_ref(row) if row is not None else None
    try:
        adapter.upsert_draft(slot, channel, media, note=note, existing=existing, showcase=True,
                             uploaded_images=uploads, before_create=before_create,
                             before_update=before_update, after_update=adapter.after_draft_update)
    except (PublishRejected, PublishDeferred, PolicyBlocked):
        with db:
            if row is None:
                db.execute(f"DELETE FROM postiz_draft WHERE {_DRAFT_KEY} AND post_id IS NULL", key)
            # A refused update never moved the draft. Restore the earlier evidence, including any
            # unresolved move. A successful update already cleared pending_date before its verification GET.
            previous = (minute(slot.at), None, None) if row is None else (
                row["publish_date"], row["pending_date"], row["slot_hash"])
            db.execute(f"""UPDATE postiz_draft SET publish_date=?,pending_date=?,slot_hash=?
                WHERE {_DRAFT_KEY} AND pending_date IS NOT NULL""", (*previous, *key))
        raise


def _late(slot: Slot, tenant: Tenant, at: datetime) -> bool:
    return at - slot.at > timedelta(minutes=tenant.schedule.max_lateness_minutes)


def mirror_drafts(store: Store, tenant: Tenant, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                  factory: Factory = publisher_for, client: httpx.Client | None = None,
                  emit: Callable[[str], None] = lambda text: None) -> MirrorReport:
    """Synchronize the showcase independently of tick, under the same lock as publication."""
    if client is None:
        with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as session:
            return mirror_drafts(store, tenant, clock=clock, factory=factory, client=session, emit=emit)
    with store.lock():
        store.register(tenant)
        return _mirror_drafts(store, tenant, clock, factory, client, emit)


def _mirror_drafts(store: Store, tenant: Tenant, clock: Callable[[], datetime], factory: Factory,
                   client: httpx.Client, emit: Callable[[str], None]) -> MirrorReport:
    report = MirrorReport()
    deliveries = {(d.slot_id, d.channel_id): d for d in store.deliveries(tenant.slug)}
    channels = {c.id: c for c in tenant.channels if c.publisher == "postiz"}
    drafts = {(r["slot_id"], r["channel_id"]): r for r in store.db.execute(
        "SELECT * FROM postiz_draft WHERE tenant_slug=?", (tenant.slug,))}
    # Read the slot version before its pause. A later revision is caught by gate() and schedule().
    slots = store.slots(tenant.slug)
    work = {(r["slot_id"], r["channel_id"]): r for r in store.db.execute(
        "SELECT * FROM postiz_mirror_work WHERE tenant_slug=?", (tenant.slug,))}
    targets = [(slot, channel_id) for slot in slots for channel_id in slot.channel_ids if channel_id in channels]

    def next_attempt(target: tuple[Slot, str]) -> datetime:
        slot, channel_id = target
        row = work.get((slot.id, channel_id))
        if row is not None and row["next_attempt_at"] is not None:
            return datetime.fromisoformat(row["next_attempt_at"])
        return datetime.min.replace(tzinfo=timezone.utc)

    def schedule(slot: Slot, channel_id: str, delay: timedelta, *, clear_uploads: bool = False,
                 write_failed: bool = False, retry_create: bool = False) -> None:
        key = (tenant.slug, slot.id, channel_id)
        previous = work.get((slot.id, channel_id))
        failures = previous["write_failures"] if previous is not None else 0
        if clear_uploads:
            failures = 0
        elif write_failed:
            failures += 1
        if failures > 1 and (write_failed or retry_create):
            # A pending create blocks publication. Search promptly and delay the next write instead.
            fence = store.db.execute(f"SELECT 1 FROM postiz_draft WHERE {_DRAFT_KEY} AND post_id IS NULL",
                                     key).fetchone()
            if fence is None:
                delay = max(delay, min(delay * 2 ** min(failures - 1, 5), _MIRROR_MAX_WRITE_BACKOFF))
        with store.db:
            # A concurrent edit, cancellation or miss reset the pause. Only schedule for the slot we read.
            changed = store.db.execute("""INSERT INTO postiz_mirror_work
                (tenant_slug,slot_id,channel_id,next_attempt_at,write_failures)
                SELECT tenant_slug,id,?,?,? FROM slot
                WHERE tenant_slug=? AND id=? AND version=? AND cancelled=? AND missed=?
                ON CONFLICT(tenant_slug,slot_id,channel_id)
                DO UPDATE SET next_attempt_at=excluded.next_attempt_at,write_failures=excluded.write_failures""",
                (channel_id, utc_text(clock() + delay), failures, tenant.slug, slot.id,
                 slot.version, slot.cancelled, slot.missed)).rowcount
            if changed and clear_uploads:
                store.db.execute(f"""UPDATE postiz_mirror_work SET slot_hash=NULL,upload_scope=NULL,uploads=NULL
                                     WHERE {_DRAFT_KEY}""", key)

    configs = {tenant.slug: tenant}
    scopes: dict[tuple[str, str], str] = {}

    def publication_waits(scope: str, now: datetime) -> bool:
        # Match the same URL/key scope as the persistent bucket, including env aliases in other tenants.
        candidates = store.db.execute("""SELECT s.tenant_slug,s.id,c.id,t.config FROM slot s
            JOIN tenant t ON t.tenant_slug=s.tenant_slug
            JOIN slot_channel sc ON sc.tenant_slug=s.tenant_slug AND sc.slot_id=s.id
            JOIN channel c ON c.tenant_slug=sc.tenant_slug AND c.id=sc.channel_id
            LEFT JOIN delivery d ON d.tenant_slug=sc.tenant_slug AND d.slot_id=sc.slot_id AND d.channel_id=sc.channel_id
            LEFT JOIN postiz_draft p ON p.tenant_slug=sc.tenant_slug AND p.slot_id=sc.slot_id AND p.channel_id=sc.channel_id
            WHERE s.at<=? AND NOT s.cancelled AND NOT s.missed AND c.active_publisher='factory'
                AND json_extract(c.config,'$.publisher')='postiz' AND (d.id IS NULL OR d.state='deferred')
                AND (p.slot_id IS NULL OR p.post_id IS NOT NULL)""", (utc_text(now),))
        for slug, slot_id, channel_id, config in candidates:
            key = (slug, channel_id)
            credential_ref = None
            try:
                if slug not in configs:
                    data = json.loads(config)
                    # The tenant snapshot excludes active_publisher; restore it from runtime state.
                    owners = dict(store.db.execute("SELECT id,active_publisher FROM channel WHERE tenant_slug=?", (slug,))
                                  .fetchall())
                    for channel in data["channels"]:
                        channel["active_publisher"] = owners[channel["id"]]
                    configs[slug] = Tenant.model_validate(data)
                owner = configs[slug]
                due = store.get_slot(slug, slot_id)
                if _late(due, owner, now):
                    continue
                channel = owner.channel(channel_id)
                credential_ref = channel.secret_ref
                if key not in scopes:
                    publisher = factory(channel, client, lambda: None, lambda _: None)
                    if not isinstance(publisher, PostizPublisher):
                        continue
                    scopes[key] = publisher.rate_scope
            except (PublisherError, ValueError, OSError, KeyError):
                warning_key = credential_ref or f"{slug}/{channel_id}"
                if warning_key not in _warned_postiz_scopes:
                    _warned_postiz_scopes.add(warning_key)
                    log.warning("Cannot resolve Postiz scope for tenant %s channel %s (check %s); "
                                "reserving budget for its due slot", slug, channel_id,
                                credential_ref or "tenant configuration")
                return True
            if scopes[key] != scope:
                continue
            candidate = due.model_copy(update={"at": now, "channel_ids": [channel_id]})
            if not admit(candidate, owner, store.history(slug), channel_attempts=store.channel_attempts(slug)):
                return True
        return False

    def queue_order(target: tuple[Slot, str]) -> tuple[int, datetime]:
        slot, channel_id = target
        row = drafts.get((slot.id, channel_id))
        eligible = next_attempt(target)
        if slot.cancelled or slot.missed or (row is not None and row["post_id"] is None):
            return 0, eligible
        retry = work.get((slot.id, channel_id))
        if retry is not None and retry["write_failures"]:
            return 4, eligible
        if row is None:
            return 2, eligible
        try:
            if row["slot_hash"] is not None and row["slot_hash"] == store.content_hash(slot, media=store.media(slot)):
                return 3, eligible
        except (ValueError, OSError):
            pass  # The sync reports and backs off on the error.
        return 1, eligible

    for slot, channel_id in sorted(targets, key=queue_order):
        channel = channels[channel_id]
        key = (tenant.slug, slot.id, channel_id)
        row = drafts.get((slot.id, channel_id))
        delivery = deliveries.get((slot.id, channel_id))
        remove = slot.cancelled or slot.missed
        if remove and row is None:
            continue
        if delivery is not None and (not remove or delivery.state not in (State.DEFERRED, State.FAILED)
                                     or (delivery.external_ids.get("stage") in PROMOTION_STAGES
                                         and not delivery.external_ids.get(PROMOTION_REJECTED))):
            continue
        if not remove and store.active_publisher(tenant.slug, channel_id) != ActivePublisher.FACTORY:
            continue
        if next_attempt((slot, channel_id)) > clock():
            report.deferred += 1
            continue

        slot_hash = None

        def gate() -> None:
            # Every read and hash comes first and the clock is taken after them: a read that outlasts the opening of
            # the window must not let a DRAFT write through on a time taken before it. A closed window is named
            # before a changed slot, as it always was.
            fresh = store.get_slot(tenant.slug, slot.id)
            changed = (fresh.version != slot.version or (fresh.cancelled or fresh.missed) != remove
                       or (slot_hash is not None and store.content_hash(fresh, media=store.media(fresh)) != slot_hash)
                       or (not remove and store.active_publisher(tenant.slug, channel_id) != ActivePublisher.FACTORY))
            now = clock()
            verdict = shabbat.check(now, tenant.shabbat_locations)
            violations = blackout_violations(now, tenant)
            if not verdict.allowed or violations:
                raise PolicyBlocked(verdict.reason if not verdict.allowed else ", ".join(violations))
            if changed:
                raise PolicyBlocked("slot changed during draft sync")

        adapter = None
        reserved = False
        try:
            if not remove:
                media = store.media(slot.for_channel(channel_id))
                slot_hash = store.content_hash(slot, media=store.media(slot))
            gate()
            adapter = factory(channel, client, gate, lambda _: None)
            if not isinstance(adapter, PostizPublisher):
                raise ValueError("draft mirror needs a Postiz publisher")
            scopes[(tenant.slug, channel_id)] = adapter.rate_scope
            _wire_draft_update(store, adapter, key)

            if row is not None and row["post_id"] is None:
                def remember(post_id: str) -> None:
                    with store.db:
                        store.db.execute(f"UPDATE postiz_draft SET post_id=? WHERE {_DRAFT_KEY}", (post_id, *key))

                post_id = adapter.recover_showcase_draft(slot, channel, row["publish_date"], remember, row["fingerprint"])
                if post_id is None:
                    with store.db:
                        store.db.execute(f"DELETE FROM postiz_draft WHERE {_DRAFT_KEY}", key)
                    # Only a successful search can clear the fence. Leave creation to a later pass.
                    drafts.pop((slot.id, channel_id))
                    report.deferred += 1
                    emit(f"draft fence cleared {slot.id}/{channel_id}: no matching Postiz post")
                    # Preserve the failed write count and reusable uploads until creation succeeds.
                    schedule(slot, channel_id, _MIRROR_INTERVAL, clear_uploads=remove, retry_create=not remove)
                    continue
                row = store.db.execute(f"SELECT * FROM postiz_draft WHERE {_DRAFT_KEY}", key).fetchone()
                drafts[(slot.id, channel_id)] = row

            if remove:
                ref = _draft_ref(row)
                pending_date = ref.pending_date
                if delivery is not None and delivery.external_ids.get("post_id") == ref.post_id:
                    pending_date = delivery.external_ids.get("publish_date") or pending_date
                adapter.delete_draft(ref.post_id, ref.publish_date, channel, pending_date=pending_date, slot=slot)
                with store.db:
                    store.db.execute(f"DELETE FROM postiz_draft WHERE {_DRAFT_KEY}", key)
                    store.db.execute(f"DELETE FROM postiz_mirror_work WHERE {_DRAFT_KEY}", key)
                report.removed += 1
                continue

            assert slot_hash is not None
            missing = False
            if row is not None:
                missing = not adapter.draft_exists(_draft_ref(row), slot, channel)
                if not missing and row["slot_hash"] is None:
                    row = store.db.execute(f"SELECT * FROM postiz_draft WHERE {_DRAFT_KEY}", key).fetchone()
                if not missing and row["slot_hash"] == slot_hash:
                    schedule(slot, channel_id, _MIRROR_INTERVAL, clear_uploads=True)
                    continue
            # Only writes to POST /posts count towards API_LIMIT. A read or DELETE can run even
            # while the bucket is empty or reserved for a due publication.
            now = clock()
            if publication_waits(adapter.rate_scope, now) or store.consume_postiz_token(
                    tenant.slug, adapter.rate_scope, adapter.api_limit, now):
                report.deferred += 1
                continue
            reserved = True
            if missing:
                with store.db:
                    store.db.execute(f"DELETE FROM postiz_draft WHERE {_DRAFT_KEY}", key)
                    store.db.execute(f"DELETE FROM postiz_mirror_work WHERE {_DRAFT_KEY}", key)
                row = None
            _sync_draft(store, adapter, slot, channel, row, media, slot_hash,
                        None if missing else work.get((slot.id, channel_id)))
            schedule(slot, channel_id, _MIRROR_INTERVAL, clear_uploads=True)
            report.synced += 1
        except PolicyBlocked as exc:
            report.deferred += 1
            emit(f"draft deferred {slot.id}/{channel_id}: {exc}")
        except PublishDeferred as exc:
            if reserved:
                assert isinstance(adapter, PostizPublisher)
                store.postpone_postiz(tenant.slug, adapter.rate_scope, adapter.api_limit, clock(), exc.retry_after)
            schedule(slot, channel_id, max(_MIRROR_INTERVAL, timedelta(seconds=exc.retry_after)), write_failed=reserved)
            report.deferred += 1
            emit(f"draft deferred {slot.id}/{channel_id}: {exc}")
        except (PublisherError, ValueError, OSError) as exc:
            delay = _MIRROR_REJECTION_BACKOFF if isinstance(exc, PublishRejected) else _MIRROR_INTERVAL
            schedule(slot, channel_id, delay, write_failed=reserved)
            report.failed += 1
            emit(f"draft sync failed {slot.id}/{channel_id}: {exc}")
    return report


def tick(store: Store, tenant: Tenant, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
         factory: Factory = publisher_for, client: httpx.Client | None = None,
         emit: Callable[[str], None] = lambda text: None,
         mirror: bool = False,
         decision_clock: Callable[[], datetime] = guard_journal.decision_clock) -> TickReport:
    """`clock` drives the tick's own gates (due slots, lateness, blackout). `decision_clock` is the clock the policy
    app wrote the guard attempt journal with (leases): the tick reads that journal by it, never by `clock`. Both
    default to the real clock; a stand that moves the policy app's decision clock passes the same callable here."""
    with store.lock():
        store.register(tenant)
        # The heartbeat is a diagnostic: failing to write it must not stop a publish tick. The watchdog treats a
        # missing or old beat as "the factory is silent" and says so.
        _beat(lambda: store.beat_start(tenant.slug, BEAT_SERVICE, clock()))
        error: str | None = None
        wire = lambda adapter: _wire_guard_journal(adapter, store, tenant, decision_clock)  # noqa: E731
        try:
            def run(session: httpx.Client) -> TickReport:
                report = _tick(store, tenant, clock, factory, session, emit, wire)
                if mirror:
                    report.mirror = _mirror_drafts(store, tenant, clock, factory, session, emit)
                return report

            if client is None:
                with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as session:
                    return run(session)
            return run(client)
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            _beat(lambda: store.beat_end(tenant.slug, BEAT_SERVICE, clock(), error))


def _wire_guard_journal(adapter: Publisher, store: Store, tenant: Tenant,
                        decision_clock: Callable[[], datetime]) -> None:
    """The delivery journal reads the guard's attempt journal (docs/guard-contract.md "Feeding the delivery
    journal"): a Postiz ERROR is `failed` only when the guard journal proves no effect, and a post still live in Postiz
    is `unknown` while an attempt of it is in doubt. A late effect keeps the post uncertain even with a release.
    Leases are read on the decision clock, the one that wrote them."""
    if isinstance(adapter, PostizPublisher):
        adapter.guard_denied = lambda post_id: guard_journal.no_effect_proven(store, tenant.slug, post_id,
                                                                             decision_clock())
        adapter.guard_doubt = lambda post_id: guard_journal.doubt(store, tenant.slug, post_id, decision_clock())
        adapter.guard_late_effect = lambda post_id: guard_journal.late_effect(store, tenant.slug, post_id)


def _beat(write: Callable[[], None]) -> None:
    try:
        write()
    except sqlite3.Error as exc:
        log.warning("tick heartbeat not written: %s", type(exc).__name__)


def _repair_terminal_postiz_deliveries(store: Store, tenant_slug: str) -> None:
    """Catch late effects committed since reconciliation read the journal or since the previous tick."""
    error = guard_doubt_error("unknown after a late effect")
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        for delivery in guard_journal.terminal_deliveries_with_late_effect(store, tenant_slug):
            store.db.execute("""UPDATE delivery SET state='unknown',error=?
                WHERE tenant_slug=? AND id=? AND state=?""", (error, tenant_slug, delivery["id"], delivery["state"]))
            store._event(tenant_slug, "delivery_guard_late_effect", slot_id=delivery["slot_id"],
                         delivery_id=delivery["id"], details={
                             "previous_state": delivery["state"], "postiz_post_id": delivery["postiz_post_id"],
                             "error": error,
                         })


def _tick(store: Store, tenant: Tenant, clock: Callable[[], datetime], factory: Factory,
          client: httpx.Client, emit: Callable[[str], None], wire: Callable[[Publisher], None]) -> TickReport:
    # Lateness is judged by the start of the tick: a slot in time now is sent in this tick, however long the sends before
    # it take. Shabbat is always asked on the live clock.
    at = clock()
    report = TickReport()
    slug, managed = YOURHELP_TGCAMP
    if (slug == tenant.slug and any(c.id == managed and c.publisher == "dry" for c in tenant.channels)
            and store.active_publisher(slug, managed) == ActivePublisher.FACTORY):
        # The dry publisher records "published" without sending, and legacy would then skip the post too.
        raise ValueError(f"channel {managed} is owned by the factory but its publisher is dry: nothing would be sent")
    # A process may have died at any point after its committed submitting fence.
    for delivery in store.deliveries(tenant.slug):
        if delivery.state == State.SUBMITTING:
            store.checkpoint(delivery, Result(state=State.UNKNOWN, error="interrupted submitting; never auto retry"))

    for delivery in store.deliveries(tenant.slug):
        # A legacy receipt can record uncertainty. Reconciliation belongs to the old publisher.
        if delivery.state not in (State.ACCEPTED, State.UNKNOWN) or is_imported_delivery_key(delivery.delivery_key):
            continue
        def read_gate() -> None:
            # A provider GET is a request too: the platform window holds with `schedule.blackout: []` and an unreadable
            # window denies, as for a send. No lead: a read uploads nothing.
            now = clock()
            violations = shabbat_violations(now, tenant, "reconcile", []) + blackout_violations(now, tenant)
            if violations:
                raise PolicyBlocked(", ".join(violations))

        try:
            channel = tenant.channel(delivery.channel_id)
            # The direct Bot API has no lookup for a lost reply. Only delivery-resolve can add evidence.
            if delivery.state == State.UNKNOWN and channel.publisher == "telegram":
                continue
            adapter = factory(channel, client, read_gate, lambda result, d=delivery: store.checkpoint(d, result))
            wire(adapter)
            read_gate()
            result = adapter.reconcile(delivery)
            store.checkpoint(delivery, result)
            report.reconciled += 1
            emit(f"reconcile {delivery.id} {result.state}")
        except PolicyBlocked:
            continue
        except (PublisherError, ValueError) as exc:
            # Failure of a read cannot prove that an accepted write failed.
            store.event(tenant.slug, "reconcile_error", slot_id=delivery.slot_id, delivery_id=delivery.id,
                        details={"error": str(exc)})

    _repair_terminal_postiz_deliveries(store, tenant.slug)

    for slot in store.slots(tenant.slug):
        if slot.cancelled or slot.missed or slot.at > clock():
            continue
        # A channel owned by a legacy engine is never sent, fenced or marked missed by the factory.
        owned = [c for c in slot.channel_ids if store.active_publisher(tenant.slug, c) == ActivePublisher.FACTORY
                 and store.slot_in_publisher_window(slot, c)]
        deliveries = {d.channel_id: d for d in store.deliveries(tenant.slug, slot.id)}
        pending = [c for c in owned if c not in deliveries or deliveries[c].state == State.DEFERRED]
        if pending and _late(slot, tenant, at):
            if store.miss(slot):
                report.missed += 1
                emit(f"missed {slot.id}: maximum lateness exceeded")
            continue
        for channel_id in owned:
            previous = deliveries.get(channel_id)
            if previous and (previous.state != State.DEFERRED or previous.next_attempt_at > clock()):
                report.skipped += 1
                continue
            delivery: Delivery | None = None
            fingerprint: str | None = None

            def send_gate() -> None:
                fresh = store.check_approval(store.get_slot(tenant.slug, slot.id))
                if (fresh.version != slot.version or fresh.caption != slot.caption
                        or fresh.media_ids != slot.media_ids or fresh.channel_content != slot.channel_content
                        or set(fresh.channel_ids) != set(slot.channel_ids)
                        or (fingerprint is not None and store.content_hash(fresh) != fingerprint)):
                    raise PolicyBlocked("slot content changed during submission")
                if (tenant.slug, channel_id) == YOURHELP_TGCAMP and (
                        store.active_publisher(tenant.slug, channel_id) != ActivePublisher.FACTORY
                        or not store.slot_in_publisher_window(fresh, channel_id)):
                    raise PolicyBlocked("publisher handoff no longer allows this delivery")
                # The platform window is not a tenant blackout: it holds with `schedule.blackout: []`, and a window
                # that cannot be computed denies. Every request of every adapter passes here (MANIFEST: Shabbat,
                # approval and limits before every publishing HTTP request), and so does the selection before the
                # delivery fence. The media of the fresh slot set the send lead (a transfer may end after the
                # window opens).
                media = store.media(fresh.for_channel(channel_id))
                history = store.history(tenant.slug)
                attempts = store.channel_attempts(tenant.slug)
                late = _late(fresh, tenant, at)
                violations = admit(fresh.model_copy(update={"at": clock(), "channel_ids": [channel_id]}), tenant,
                                   history, channel_attempts=attempts)
                # LAST step, after every read, hash and history load above: a read that outlasts the opening of the
                # window must not let a request through on a time taken before it. A closed window is named first.
                closed = shabbat_violations(clock(), tenant, "send", media)
                if closed:
                    raise PolicyBlocked(", ".join(closed))
                if late:
                    raise PolicyBlocked("maximum lateness exceeded")
                if violations:
                    raise PolicyBlocked(", ".join(violations))

            def checkpoint(result: Result) -> None:
                if delivery is None:
                    raise RuntimeError("publisher checkpoint before delivery fence")
                store.checkpoint(delivery, result)

            try:
                channel = tenant.channel(channel_id)
                media = store.media(slot.for_channel(channel_id))
                send_gate()  # selection: a deny hashes nothing, builds no adapter and writes no delivery
                fingerprint = store.content_hash(slot)
                adapter = factory(channel, client, send_gate, checkpoint)
                wire(adapter)
                if isinstance(adapter, PostizPublisher):
                    def link_post(draft_slot: Slot, draft_channel: Channel, post_id: str,
                                  paths: tuple[str, ...]) -> None:
                        admission.link_post(store, tenant.slug, draft_slot.id, draft_channel.id, post_id, paths)

                    def reserve_post() -> None:
                        send_gate()
                        wait = store.consume_postiz_token(tenant.slug, adapter.rate_scope, adapter.api_limit, clock())
                        if wait:
                            raise PublishDeferred("Postiz org API_LIMIT budget exhausted", wait)
                    adapter.link_post = link_post
                    adapter.reserve_post = reserve_post
                    key = (tenant.slug, slot.id, channel_id)
                    row = store.db.execute(f"SELECT * FROM postiz_draft WHERE {_DRAFT_KEY}", key).fetchone()
                    if row is not None:
                        if row["post_id"] is None:
                            report.deferred += 1
                            reason = "Postiz draft fence awaits mirror recovery"
                            if store.log_postiz_draft_fence(tenant.slug, slot.id, channel_id, reason):
                                emit(f"publish deferred {slot.id}/{channel_id}: {reason}")
                            continue
                        ref = _draft_ref(row)
                        adapter.lookup_draft = lambda slot, channel: ref
                        _wire_draft_update(store, adapter, key)
                adapter.preflight(slot, channel, media)
                # LAST step before the fence: the hash, the adapter and the draft lookup above took time, and a
                # delivery written after the window opened would only be stopped at its first request.
                send_gate()
                if previous:
                    ids = previous.external_ids
                    # Once linked, retries must keep using the same draft. Keep ambiguous
                    # promotion checkpoints too so the adapter can still refuse a resend.
                    keep_ids = isinstance(adapter, PostizPublisher) and (
                        ids.get("stage") in PROMOTION_STAGES or ids.get(PROMOTION_REJECTED) is True)
                    delivery = store.retry_delivery(previous, at=clock(), keep_external_ids=keep_ids)
                else:
                    delivery = store.begin_delivery(slot, channel_id, at=clock())
                result = adapter.publish(delivery, slot, channel, media)
                if result.state == State.SUBMITTING:
                    raise ValueError("publisher returned nonterminal submitting result")
                store.checkpoint(delivery, result)
            except PublishDeferred as exc:
                if delivery is None:
                    raise
                if isinstance(adapter, PostizPublisher):
                    store.postpone_postiz(tenant.slug, adapter.rate_scope, adapter.api_limit, clock(), exc.retry_after)
                if store.parts(tenant.slug, delivery.id):
                    # Earlier public effects cannot be replayed with a fresh publish call.
                    result = Result(state=State.UNKNOWN, error=str(exc))
                    store.checkpoint(delivery, result)
                else:
                    store.defer(delivery, at=clock() + timedelta(seconds=exc.retry_after), error=str(exc))
                    result = Result(state=State.DEFERRED, error=str(exc))
            except (PublisherError, ValueError, OSError) as exc:
                if delivery is None:
                    if isinstance(exc, PolicyBlocked):
                        report.blocked += 1
                        store.event(tenant.slug, "publish_blocked", slot_id=slot.id,
                                    details={"channel_id": channel_id, "error": str(exc)})
                        emit(f"blocked {slot.id}/{channel_id}: {exc}")
                    else:
                        report.failed += 1
                        store.event(tenant.slug, "preflight_failed", slot_id=slot.id,
                                    details={"channel_id": channel_id, "error": str(exc)})
                        emit(f"preflight failed {slot.id}/{channel_id}: {exc}")
                    continue
                uncertain = (getattr(exc, "uncertain", False) or bool(delivery.external_ids)
                             or bool(store.parts(tenant.slug, delivery.id)))
                if isinstance(exc, PolicyBlocked) and not uncertain:
                    # The gate stopped the send and nothing public came before it: the same as a refusal before the fence.
                    # The next tick asks the gate again, `missed` ends it.
                    store.event(tenant.slug, "publish_blocked", slot_id=slot.id, delivery_id=delivery.id,
                                details={"channel_id": channel_id, "error": str(exc)})
                    store.defer(delivery, at=clock(), error=str(exc))
                    result = Result(state=State.DEFERRED, error=str(exc))
                else:
                    state = State.UNKNOWN if uncertain else State.FAILED
                    store.checkpoint(delivery, Result(state=state, error=str(exc)))
                    result = Result(state=state, error=str(exc))
            except Exception:
                if delivery is not None:
                    store.checkpoint(delivery, Result(state=State.UNKNOWN, error="unexpected publisher failure"))
                raise
            setattr(report, result.state.value, getattr(report, result.state.value) + 1)
            emit(f"delivery {delivery.id} {result.state} channel={channel_id}")
    return report
