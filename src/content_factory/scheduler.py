from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import sqlite3

import httpx

from . import admission, guard_journal
from .config import Channel, Tenant
from .models import ActivePublisher, Delivery, Result, Slot, State, is_imported_delivery_key
from .planner import admit, blackout_violations
from .publishers import DryPublisher, MetaPublisher, PostizPublisher, TelegramPublisher
from .publishers.base import PolicyBlocked, PublishDeferred, Publisher, PublisherError
from .publishers.postiz import PROMOTION_REJECTED, PROMOTION_STAGES, guard_doubt_error
from .storage import Store

log = logging.getLogger(__name__)
BEAT_SERVICE = "tick"  # service_beat.service of this loop; health.py reads it (PLAN 7.5 item 6, T5.3)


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

    def __str__(self) -> str:
        return " ".join(f"{key}={value}" for key, value in vars(self).items())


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


def tick(store: Store, tenant: Tenant, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
         factory: Factory = publisher_for, client: httpx.Client | None = None,
         emit: Callable[[str], None] = lambda text: None,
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
            if client is None:
                with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as session:
                    return _tick(store, tenant, clock, factory, session, emit, wire)
            return _tick(store, tenant, clock, factory, client, emit, wire)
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
    report = TickReport()
    # A process may have died at any point after its committed submitting fence.
    for delivery in store.deliveries(tenant.slug):
        if delivery.state == State.SUBMITTING:
            store.checkpoint(delivery, Result(state=State.UNKNOWN, error="interrupted submitting; never auto retry"))

    for delivery in store.deliveries(tenant.slug):
        # A legacy receipt can record uncertainty. Reconciliation belongs to the old publisher.
        if delivery.state not in (State.ACCEPTED, State.UNKNOWN) or is_imported_delivery_key(delivery.delivery_key):
            continue
        def read_gate() -> None:
            violations = blackout_violations(clock(), tenant)
            if violations:
                raise PolicyBlocked(", ".join(violations))

        try:
            adapter = factory(tenant.channel(delivery.channel_id), client, read_gate,
                              lambda result, d=delivery: store.checkpoint(d, result))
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
        owned = [c for c in slot.channel_ids if store.active_publisher(tenant.slug, c) == ActivePublisher.FACTORY]
        deliveries = {d.channel_id: d for d in store.deliveries(tenant.slug, slot.id)}
        pending = [c for c in owned if c not in deliveries or deliveries[c].state == State.DEFERRED]
        if pending and clock() - slot.at > timedelta(minutes=tenant.schedule.max_lateness_minutes):
            store.miss(slot)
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
                        or fresh.media_ids != slot.media_ids or set(fresh.channel_ids) != set(slot.channel_ids)
                        or (fingerprint is not None and store.content_hash(fresh) != fingerprint)):
                    raise PolicyBlocked("slot content changed during submission")
                if clock() - fresh.at > timedelta(minutes=tenant.schedule.max_lateness_minutes):
                    raise PolicyBlocked("maximum lateness exceeded")
                candidate = fresh.model_copy(update={"at": clock(), "channel_ids": [channel_id]})
                violations = admit(candidate, tenant, store.history(tenant.slug),
                                   channel_attempts=store.channel_attempts(tenant.slug))
                if violations:
                    raise PolicyBlocked(", ".join(violations))

            def checkpoint(result: Result) -> None:
                if delivery is None:
                    raise RuntimeError("publisher checkpoint before delivery fence")
                store.checkpoint(delivery, result)

            try:
                channel = tenant.channel(channel_id)
                media = store.media(slot)
                send_gate()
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
                        emit(f"blocked {slot.id}/{channel_id}: {exc}")
                    else:
                        report.failed += 1
                        store.event(tenant.slug, "preflight_failed", slot_id=slot.id,
                                    details={"channel_id": channel_id, "error": str(exc)})
                        emit(f"preflight failed {slot.id}/{channel_id}: {exc}")
                    continue
                uncertain = (getattr(exc, "uncertain", False) or bool(delivery.external_ids)
                             or bool(store.parts(tenant.slug, delivery.id)))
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
