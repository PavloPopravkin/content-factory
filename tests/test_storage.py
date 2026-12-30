from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import shutil
import sqlite3

import pytest

from content_factory import storage
from content_factory.models import Asset, Delivery, Part, Result, Slot, State
from content_factory.scheduler import tick
from content_factory.storage import (ApprovalDenied, ApprovalError, LockedError, Store, Via,
                                     execution_payload, payload_hash)


MIGRATIONS = Path(__file__).parents[1] / "migrations"
# Bot-scoped tables: one bot serves several tenants, and an ingress row precedes the batch tenant choice.
# Tenancy is carried by bot_binding_tenant (NOT NULL tenant_slug, FK) and by ingress_update's composite FK.
# policy_nonce is checked before any tenant is known; guard_event also records calls of an unknown organisation
# (tenant_slug NULL), and once set it is a composite FK into slot. The bot gateway tables (migration 006) are
# platform-scoped too: the tenant is unknown until the person chooses it, and the outbox serves a bot, not a
# tenant. bot_choice names its tenant and so needs no exemption.
# admin_token_use burns a JWT id before any tenant is known; admin_session.tenant_slug is NULL only for a platform
# administrator whose Postiz organisation is not a tenant (migration 010).
# health_state is the watchdog's own state about the platform (migration 011); it lives in the watchdog's database.
PLATFORM_SCOPED = {"bot_binding", "ingress_update", "policy_nonce", "guard_event",
                   "ingress_raw", "bot_batch", "bot_session", "bot_outbox",
                   "admin_token_use", "admin_session", "health_state"}


def test_migrations_wal_idempotence_and_tenant_columns(store):
    store.migrate()
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert store.db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == len(list(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")))
    tables = [r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        columns = {r[1]: r for r in store.db.execute(f"PRAGMA table_info({table})")}
        if table in PLATFORM_SCOPED:
            # No half-hearted scope: the table has no tenant column, or only a nullable FK-guarded one.
            assert "tenant_slug" not in columns or columns["tenant_slug"][3] == 0, table
        else:
            assert columns["tenant_slug"][3] == 1, table
    assert not store.db.execute("PRAGMA foreign_key_check").fetchall()


def test_migration_rollback_and_checksum(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    first = migrations / "001_one.sql"
    first.write_text("CREATE TABLE example (tenant_slug TEXT NOT NULL);")
    second = migrations / "002_broken.sql"
    second.write_text("CREATE TABLE rolled_back (tenant_slug TEXT NOT NULL); INVALID SQL;")
    with Store(tmp_path / "db.sqlite") as db:
        with pytest.raises(sqlite3.OperationalError):
            db.migrate(migrations)
        assert db.db.execute("SELECT version FROM schema_migrations").fetchall()[0][0] == 1
        assert not db.db.execute("SELECT name FROM sqlite_master WHERE name='rolled_back'").fetchall()
        first.write_text("CREATE TABLE example (tenant_slug TEXT NOT NULL, x INTEGER);")
        with pytest.raises(ValueError, match="changed"):
            db.migrate(migrations)


def test_ordered_migrations(tmp_path):
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "002_second.sql").write_text("ALTER TABLE first ADD COLUMN n INTEGER;")
    (directory / "001_first.sql").write_text("CREATE TABLE first (tenant_slug TEXT NOT NULL);")
    with Store(tmp_path / "db.sqlite") as db:
        db.migrate(directory)
        assert [r[0] for r in db.db.execute("SELECT version FROM schema_migrations ORDER BY version")] == [1, 2]


def test_roundtrip_approval_revision_cancel(store, slot, photo, approver):
    store.add_asset(photo)
    slot.media_ids = [photo.id]
    store.add_slot(slot)
    assert store.get_slot(slot.tenant_slug, slot.id).model_dump() == slot.model_dump()
    assert store.media(slot) == [photo]
    store.approve(slot.tenant_slug, slot.id, actor=approver, via="cli")
    assert store.get_slot(slot.tenant_slug, slot.id).approved_version == 1
    updated = store.revise(slot.tenant_slug, slot.id, caption="Changed", at=slot.at + timedelta(hours=1))
    assert updated.version == 2 and updated.approved_version is None
    assert store.get_slot(slot.tenant_slug, slot.id) == updated
    store.cancel(slot.tenant_slug, slot.id)
    assert store.get_slot(slot.tenant_slug, slot.id).cancelled
    events = [r[0] for r in store.db.execute("SELECT event FROM event_log ORDER BY rowid")]
    assert events == ["approver_added", "slot_added", "slot_approved", "slot_revised", "slot_cancelled"]


def second_writer(store):
    """Another connection to the same file that fails fast on a locked database instead of waiting 10 s."""
    writer = Store(store.path)
    writer.db.execute("PRAGMA busy_timeout=50")
    return writer


def test_revise_keeps_the_write_lock_from_the_delivery_check_to_the_bump(store, slot, monkeypatch):
    """The review probe: a worker began a delivery right after revise saw none, and the slot became v2 with a v1
    delivery. The check and the bump now share one write transaction, so the worker is locked out until the commit."""
    store.add_slot(slot)
    outcome = []
    original = Store.deliveries
    with second_writer(store) as worker:
        def interleave(self, tenant, slot_id=None):
            rows = original(self, tenant, slot_id)
            if self is store and not rows and not outcome:
                try:
                    worker.begin_delivery(slot, slot.channel_ids[0])
                    outcome.append("began")
                except sqlite3.OperationalError:
                    outcome.append("locked")
            return rows
        with monkeypatch.context() as patched:
            patched.setattr(Store, "deliveries", interleave)
            revised = store.revise(slot.tenant_slug, slot.id, caption="Moved", at=slot.at + timedelta(hours=1))
        assert outcome == ["locked"]
        assert revised.version == 2 and store.deliveries(slot.tenant_slug, slot.id) == []
        with pytest.raises(ValueError, match="stale slot"):
            worker.begin_delivery(slot, slot.channel_ids[0])  # the worker still holds v1


def test_begin_delivery_keeps_the_write_lock_from_the_version_check_to_the_insert(store, slot, monkeypatch):
    """The other side of the same race: a revise must not commit between the version check and the insert."""
    store.add_slot(slot)
    outcome = []
    original = Store.get_slot
    with second_writer(store) as editor:
        def interleave(self, tenant, slot_id):
            found = original(self, tenant, slot_id)
            if self is store and not outcome:
                try:
                    editor.revise(tenant, slot_id, caption="Edited", at=slot.at)
                    outcome.append("revised")
                except sqlite3.OperationalError:
                    outcome.append("locked")
            return found
        with monkeypatch.context() as patched:
            patched.setattr(Store, "get_slot", interleave)
            delivery = store.begin_delivery(slot, slot.channel_ids[0])
        assert outcome == ["locked"]
        assert delivery.delivery_key.endswith(":v1:" + slot.channel_ids[0])
        assert store.get_slot(slot.tenant_slug, slot.id).version == 1


def test_concurrent_revisions_get_two_versions_and_the_older_card_stays_invalid(store, slot, approver, monkeypatch):
    store.add_slot(slot)
    outcome = []
    original = Store.deliveries
    with second_writer(store) as worker:
        def interleave(self, tenant, slot_id=None):
            rows = original(self, tenant, slot_id)
            if self is store and not outcome:
                try:
                    worker.revise(tenant, slot_id, caption="Second", at=slot.at)
                    outcome.append("committed")
                except sqlite3.OperationalError:
                    outcome.append("locked")
            return rows
        with monkeypatch.context() as patched:
            patched.setattr(Store, "deliveries", interleave)
            first = store.revise(slot.tenant_slug, slot.id, caption="First", at=slot.at)
        assert outcome == ["locked"]  # not two writers on the same version
        card = store.issue_approval_nonce(slot.tenant_slug, slot.id,
                                          expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        second = worker.revise(slot.tenant_slug, slot.id, caption="Second", at=slot.at)
    assert (first.version, second.version, card.slot_version) == (2, 3, 2)
    with pytest.raises(ApprovalError, match="slot changed since the approval card was issued"):
        store.approve(slot.tenant_slug, slot.id, actor=approver, via="bot", nonce=card.nonce)
    assert store.get_slot(slot.tenant_slug, slot.id).approved_version is None


def test_revise_without_a_caption_keeps_the_stored_one(store, slot):
    store.add_slot(slot)
    store.revise(slot.tenant_slug, slot.id, caption="Edited by an admin", at=slot.at)
    moved = store.revise(slot.tenant_slug, slot.id, caption=None, at=slot.at + timedelta(days=1))
    assert (moved.version, moved.caption) == (3, "Edited by an admin")
    assert store.get_slot(slot.tenant_slug, slot.id) == moved


def test_missed_slot_cannot_be_revised_or_approved(store, slot, approver, now):
    store.add_slot(slot)
    challenge = store.issue_approval_nonce(slot.tenant_slug, slot.id, expires_at=now + timedelta(hours=1), at=now)
    store.miss(slot)
    missed = store.get_slot(slot.tenant_slug, slot.id)

    with pytest.raises(ValueError, match="missed slot; create a new slot"):
        store.revise(slot.tenant_slug, slot.id, caption=None, at=now + timedelta(days=1))
    with pytest.raises(ApprovalError, match="missed slot; create a new slot"):
        store.approve(slot.tenant_slug, slot.id, actor=approver, via="cli", at=now)
    with pytest.raises(ApprovalError, match="missed slot; create a new slot"):
        store.approve(slot.tenant_slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now)
    with pytest.raises(ApprovalError, match="missed slot; create a new slot"):
        store.issue_approval_nonce(slot.tenant_slug, slot.id, expires_at=now + timedelta(hours=1), at=now)

    assert store.get_slot(slot.tenant_slug, slot.id) == missed
    assert not store.approvals(slot.tenant_slug, slot.id)


@pytest.mark.parametrize("action", ["cancel", "revise", "miss"])
def test_slot_changes_reset_mirror_backoff_for_all_its_channels(store, tenant, slot, now, action):
    second_channel = tenant.channels[0].model_copy(update={"id": "second"})
    tenant.channels.append(second_channel)
    store.register(tenant)
    slot.channel_ids.append(second_channel.id)
    other = Slot(tenant_slug=tenant.slug, at=now + timedelta(hours=1), kind=slot.kind,
                 channel_ids=[slot.channel_ids[0]], caption="Other slot")
    store.add_slot(slot)
    store.add_slot(other)
    retry_at = storage.utc_text(now + timedelta(minutes=60))
    with store.db:
        store.db.executemany("""INSERT INTO postiz_mirror_work
            (tenant_slug,slot_id,channel_id,next_attempt_at,write_failures) VALUES (?,?,?,?,?)""",
            [(item.tenant_slug, item.id, channel_id, retry_at, 6)
             for item in (slot, other) for channel_id in item.channel_ids])

    if action == "cancel":
        store.cancel(tenant.slug, slot.id)
    elif action == "revise":
        store.revise(tenant.slug, slot.id, caption="Corrected", at=slot.at)
    else:
        store.miss(slot)

    rows = store.db.execute("SELECT slot_id,channel_id,next_attempt_at,write_failures FROM postiz_mirror_work")
    assert {(row[0], row[1]): tuple(row)[2:] for row in rows} == {
        (slot.id, slot.channel_ids[0]): (None, 0),
        (slot.id, second_channel.id): (None, 0),
        (other.id, other.channel_ids[0]): (retry_at, 6),
    }


def test_slot_rejects_cross_tenant_asset_and_channel(store, tenant, slot, photo):
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    store.register(other)
    photo.tenant_slug = other.slug
    store.add_asset(photo)
    slot.media_ids = [photo.id]
    with pytest.raises(ValueError, match="does not belong"):
        store.add_slot(slot)
    slot.media_ids = []
    slot.channel_ids = ["foreign-channel"]
    with pytest.raises(ValueError, match="outside"):
        store.add_slot(slot)


def test_composite_fks_prevent_cross_tenant_links(store, tenant, slot, photo):
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.channels[0].id = "other-feed"
    store.register(other)
    photo.tenant_slug = other.slug
    store.add_asset(photo)
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0])
    statements = [
        ("INSERT INTO slot_asset VALUES(?,?,?,?)", (tenant.slug, slot.id, photo.id, 0)),
        ("INSERT INTO slot_channel VALUES(?,?,?)", (tenant.slug, slot.id, "other-feed")),
        ("INSERT INTO part VALUES(?,?,?,?,?,?)", ("p", other.slug, delivery.id, "message", "1", None)),
        ("INSERT INTO event_log VALUES(?,?,?,?,?,?,?)", ("e", other.slug, slot.id, None, "today", "test", "{}")),
        ("UPDATE delivery SET tenant_slug=? WHERE id=?", (other.slug, delivery.id)),
    ]
    for sql, params in statements:
        with pytest.raises(sqlite3.IntegrityError), store.db:
            store.db.execute(sql, params)
    with pytest.raises(ValueError, match="not found"):
        store.get_slot(other.slug, slot.id)
    assert store.deliveries(other.slug) == []
    assert store.parts(other.slug, delivery.id) == []


def test_outbox_fence_and_terminal_state(store, slot):
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=slot.at)
    assert store.deliveries(slot.tenant_slug)[0].state == State.SUBMITTING
    with Store(store.path) as second_connection:
        assert second_connection.deliveries(slot.tenant_slug)[0].delivery_key == delivery.delivery_key
    with pytest.raises(sqlite3.IntegrityError):
        store.begin_delivery(slot, slot.channel_ids[0])
    part = Part(tenant_slug=slot.tenant_slug, delivery_id=delivery.id, kind="message", external_id="42")
    result = Result(state=State.PUBLISHED, external_ids={"message_id": 42}, parts=[part])
    store.checkpoint(delivery, result)
    store.checkpoint(delivery, result)
    assert len(store.parts(slot.tenant_slug, delivery.id)) == 1
    with pytest.raises(ValueError, match="terminal"):
        store.checkpoint(delivery, Result(state=State.UNKNOWN))
    with pytest.raises(ValueError, match="after delivery"):
        store.revise(slot.tenant_slug, slot.id, caption="changed", at=slot.at)
    assert store.history(slot.tenant_slug)[0].at == slot.at


def test_part_context_check(store, slot):
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0])
    part = Part(tenant_slug="other", delivery_id=delivery.id, kind="message", external_id="42")
    with pytest.raises(ValueError, match="mismatch"):
        store.checkpoint(delivery, Result(state=State.PUBLISHED, parts=[part]))


def test_repeated_unknown_keeps_the_cause_and_records_new_evidence_once(store, slot):
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0])
    store.checkpoint(delivery, Result(state=State.UNKNOWN, error="lost reply"))
    store.checkpoint(delivery, Result(state=State.UNKNOWN))
    for _ in range(2):
        part = Part(tenant_slug=slot.tenant_slug, delivery_id=delivery.id, kind="post", external_id="42")
        store.checkpoint(delivery, Result(state=State.UNKNOWN, parts=[part]))
    store.checkpoint(delivery, Result(state=State.UNKNOWN, external_ids={"release_id": "42"}))
    [saved] = store.deliveries(slot.tenant_slug)
    assert saved.error == "lost reply" and saved.external_ids == {"release_id": "42"}
    assert [p.external_id for p in store.parts(slot.tenant_slug, delivery.id)] == ["42"]
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE delivery_id=? AND event='unknown'",
                            (delivery.id,)).fetchone()[0] == 3


def test_file_lock(store):
    with Store(store.path) as other:
        with store.lock():
            with pytest.raises(LockedError), other.lock():
                pytest.fail("second lock admitted")
        with other.lock():
            pass


def test_no_result_can_regress_to_submitting(store, slot):
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0])
    store.checkpoint(delivery, Result(state=State.UNKNOWN))
    with pytest.raises(ValueError, match="return to submitting"):
        store.checkpoint(delivery, Result(state=State.SUBMITTING))


# --- approval: actor, via, one-time nonce, hash v2 (PLAN-PLATFORM 4 п.1-2, 7.2; C04, H08) -------------------------

def local_photo(store, slot, tmp_path, name="photo.jpg", content=b"approved bytes"):
    file = tmp_path / name
    file.write_bytes(content)
    asset = Asset(tenant_slug=slot.tenant_slug, source=str(file), kind="photo")
    store.add_asset(asset)
    return asset, file


def card(store, slot, now, minutes=60):
    return store.issue_approval_nonce(slot.tenant_slug, slot.id, expires_at=now + timedelta(minutes=minutes), at=now)


def test_approval_records_actor_via_nonce_and_event(store, slot, approver, now):
    store.add_slot(slot)
    record = store.approve(slot.tenant_slug, slot.id, actor=approver, via="cli", at=now)
    assert (record.actor, record.via, record.slot_version, record.ts) == (approver, Via.CLI, 1, now)
    assert record.nonce and len(record.content_hash) == 64
    assert store.approvals(slot.tenant_slug, slot.id) == [record]
    persisted = store.get_slot(slot.tenant_slug, slot.id)
    assert (persisted.approved_version, persisted.approved_hash) == (1, record.content_hash)
    details = store.db.execute("SELECT details FROM event_log WHERE event='slot_approved'").fetchone()[0]
    assert {"actor": approver, "via": "cli", "hash": record.content_hash}.items() <= __import__("json").loads(details).items()


def test_approval_actor_must_be_a_registered_approver_of_that_tenant(store, tenant, slot, approver, now):
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.channels[0].id = "other-feed"
    store.register(other)
    store.add_approver("other", "tg:2002")
    store.add_slot(slot)
    for actor in ("tg:9999", "tg:2002"):  # a stranger and an approver of a different tenant
        with pytest.raises(ApprovalDenied, match="not an approver"):
            store.approve(tenant.slug, slot.id, actor=actor, via="cli", at=now)
    for actor in ("", " ", "tg 1001", None):
        with pytest.raises(ApprovalError, match="actor is required"):
            store.approve(tenant.slug, slot.id, actor=actor, via="cli", at=now)
    assert store.get_slot(tenant.slug, slot.id).approved_version is None and not store.approvals(tenant.slug, slot.id)
    denied = [__import__("json").loads(r[0]) for r in store.db.execute("SELECT details FROM event_log WHERE event='approval_denied'")]
    assert [d["actor"] for d in denied] == ["tg:9999", "tg:2002"]
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    store.revise(tenant.slug, slot.id, caption="again", at=slot.at)
    store.remove_approver(tenant.slug, approver)
    with pytest.raises(ApprovalDenied):
        store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)


def test_approval_channel_rules(store, tenant, slot, approver, now):
    store.add_slot(slot)
    with pytest.raises(ApprovalError, match="unknown approval channel"):
        store.approve(tenant.slug, slot.id, actor=approver, via="telegram", at=now)
    with pytest.raises(ApprovalError, match="history"):
        store.approve(tenant.slug, slot.id, actor=approver, via="import", at=now)
    for via in ("bot", "admin"):  # card channels cannot approve without the card's nonce
        with pytest.raises(ApprovalError, match="nonce is required"):
            store.approve(tenant.slug, slot.id, actor=approver, via=via, at=now)
    # A standing grant is a charity exception. Unknown kind and commerce fail closed.
    for kind in (None, "commerce", "ministry"):
        if kind:
            store.db.execute("UPDATE tenant SET config=json_set(config,'$.kind',?)", (kind,))
        else:  # T1.2 made kind mandatory in config; a legacy row without it must still fail closed
            store.db.execute("UPDATE tenant SET config=json_remove(config,'$.kind')")
        store.db.commit()
        with pytest.raises(ApprovalDenied, match="charity"):
            store.approve(tenant.slug, slot.id, actor=approver, via="grant", at=now)
    store.db.execute("UPDATE tenant SET config=json_set(config,'$.kind','charity')")
    store.db.commit()
    assert store.approve(tenant.slug, slot.id, actor=approver, via="grant", at=now).via == Via.GRANT
    assert store.get_slot(tenant.slug, slot.id).approved_version == 1


def test_approval_nonce_works_once(store, tenant, slot, approver, now):
    store.add_slot(slot)
    challenge = card(store, slot, now)
    assert challenge.slot_version == 1
    record = store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now)
    assert record.nonce == challenge.nonce and record.content_hash == challenge.content_hash
    with Store(store.path) as second_connection:  # a second click, even from another process
        with pytest.raises(ApprovalError, match="already used"):
            second_connection.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now)
    assert len(store.approvals(tenant.slug, slot.id)) == 1
    with pytest.raises(ApprovalError, match="unknown approval nonce"):
        store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce="made-up", at=now)


def test_approval_nonce_survives_a_concurrent_double_click(store, tenant, slot, approver, now):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    store.add_slot(slot)
    challenge = card(store, slot, now)
    barrier = threading.Barrier(4)

    def click(_):
        with Store(store.path) as own_connection:
            barrier.wait()
            try:
                return own_connection.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now)
            except ApprovalError as exc:
                return exc

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(click, range(4)))
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert len(store.approvals(tenant.slug, slot.id)) == 1


def test_approval_nonce_is_bound_to_its_slot_tenant_and_expiry(store, tenant, slot, approver, now):
    sibling = slot.model_copy(update={"id": "sibling"})
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.channels[0].id = "other-feed"
    store.register(other)
    store.add_approver("other", approver)
    foreign = Slot(tenant_slug="other", at=slot.at, kind=slot.kind, channel_ids=["other-feed"], caption=slot.caption)
    for item in (slot, sibling, foreign):
        store.add_slot(item)
    challenge = card(store, slot, now, minutes=10)
    for tenant_slug, slot_id in ((tenant.slug, sibling.id), ("other", foreign.id)):
        with pytest.raises(ApprovalError, match="unknown approval nonce"):
            store.approve(tenant_slug, slot_id, actor=approver, via="bot", nonce=challenge.nonce, at=now)
    with pytest.raises(ApprovalError, match="expired"):
        store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now + timedelta(minutes=10))
    assert store.get_slot(tenant.slug, slot.id).approved_version is None
    with pytest.raises(ApprovalError, match="future"):
        card(store, slot, now, minutes=0)


def test_approval_denied_actor_does_not_burn_the_card(store, tenant, slot, approver, now):
    store.add_slot(slot)
    challenge = card(store, slot, now)
    with pytest.raises(ApprovalDenied):
        store.approve(tenant.slug, slot.id, actor="tg:9999", via="bot", nonce=challenge.nonce, at=now)
    assert store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now).nonce == challenge.nonce


def test_approval_edit_makes_old_card_stale_and_resets_approval(store, tenant, slot, approver, now):
    store.add_slot(slot)
    old_card = card(store, slot, now)
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    revised = store.revise(tenant.slug, slot.id, caption="Edited after approval", at=slot.at)
    assert revised.approved_version is None and store.get_slot(tenant.slug, slot.id).approved_hash is None
    with pytest.raises(ApprovalError, match="changed since the approval card"):
        store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=old_card.nonce, at=now)
    assert store.get_slot(tenant.slug, slot.id).approved_version is None
    new_card = card(store, slot, now)
    assert new_card.nonce != old_card.nonce and new_card.content_hash != old_card.content_hash
    store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=new_card.nonce, at=now)
    assert [a.slot_version for a in store.approvals(tenant.slug, slot.id)] == [1, 2]
    # an out-of-band edit (SQL, other tool) is caught by the next gate even without a version bump
    with store.db:
        store.db.execute("UPDATE slot SET caption='sneaky' WHERE id=?", (slot.id,))
    assert store.check_approval(store.get_slot(tenant.slug, slot.id)).approved_version is None
    reset = [r[0] for r in store.db.execute("SELECT event FROM event_log WHERE event='approval_reset'")]
    assert reset == ["approval_reset"]


@pytest.mark.parametrize("restore_target", [False, True])
def test_stale_approval_check_preserves_concurrent_reapproval(store, tenant, slot, approver, now,
                                                               restore_target, monkeypatch):
    store.add_slot(slot)
    old = store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    stale = store.get_slot(tenant.slug, slot.id)
    retargeted = tenant.model_copy(deep=True)
    retargeted.channels[0].external_id = "new-channel-address"
    store.register(retargeted)
    content_hash = store.content_hash

    def hash_then_reapprove(checking_slot):
        fingerprint = content_hash(checking_slot)
        assert fingerprint != old.content_hash
        with Store(store.path) as other:
            if restore_target:
                other.register(tenant)
            other.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now + timedelta(seconds=1))
        return fingerprint

    monkeypatch.setattr(store, "content_hash", hash_then_reapprove)
    assert store.check_approval(stale).approved_version is None
    current = store.get_slot(tenant.slug, slot.id)
    assert current.approved_version == slot.version
    assert current.approved_hash == content_hash(current)
    assert (current.approved_hash == old.content_hash) is restore_target
    assert store.db.execute("SELECT 1 FROM event_log WHERE event='approval_reset'").fetchone() is None


def test_approval_card_is_stale_when_media_bytes_change(store, tenant, slot, approver, now, tmp_path):
    asset, file = local_photo(store, slot, tmp_path)
    slot.media_ids = [asset.id]
    store.add_slot(slot)
    challenge = card(store, slot, now)
    file.write_bytes(b"swapped after the card was shown")
    with pytest.raises(ApprovalError, match="changed since the approval card"):
        store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce, at=now)


def test_approval_slot_columns_alone_do_not_approve(store, tenant, slot, approver, now):
    store.add_slot(slot)
    fingerprint = store.content_hash(slot)
    for via, nonce in (("cli", None), ("import", None)):
        with store.db:  # right hash, no live approval behind it (manual SQL, a bug, a legacy import)
            store.db.execute("UPDATE slot SET approved_version=1,approved_hash=? WHERE id=?", (fingerprint, slot.id))
            if via == "import":
                store.db.execute("INSERT INTO approval VALUES('imp',?,?,1,?,?,'import',NULL,?)",
                                 (tenant.slug, slot.id, fingerprint, approver, "2026-10-25T00:00:00+00:00"))
        assert store.check_approval(store.get_slot(tenant.slug, slot.id)).approved_version is None, via
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    assert store.check_approval(store.get_slot(tenant.slug, slot.id)).approved_version == 1


def test_approval_import_rows_need_no_nonce_live_rows_do(store, tenant, slot, approver):
    store.add_slot(slot)
    with pytest.raises(sqlite3.IntegrityError), store.db:
        store.db.execute("INSERT INTO approval VALUES('a',?,?,1,'h',?,'bot',NULL,'t')", (tenant.slug, slot.id, approver))
    with pytest.raises(sqlite3.IntegrityError), store.db:
        store.db.execute("INSERT INTO approval VALUES('b',?,?,1,'h',?,'import','n','t')", (tenant.slug, slot.id, approver))


def test_approval_migration_discards_v1_approvals(tmp_path):
    shipped = Path(__file__).parents[1] / "migrations"
    old = tmp_path / "old"
    old.mkdir()
    for name in ("001_core.sql", "002_recovery.sql"):
        shutil.copy(shipped / name, old / name)
    with Store(tmp_path / "db.sqlite") as db:
        db.migrate(old)
        with db.db:
            db.db.execute("INSERT INTO tenant VALUES('t','T','{}')")
            db.db.execute("INSERT INTO slot(id,tenant_slug,at,kind,caption,version,approved_version,approved_hash) "
                          "VALUES('s','t','2026-10-25T10:00:00+00:00','post','c',1,1,'v1hash')")
        db.migrate()
        row = db.db.execute("SELECT approved_version,approved_hash FROM slot").fetchone()
        assert tuple(row) == (None, None)
        assert db.db.execute("SELECT details FROM event_log WHERE event='approval_reset' AND slot_id='s'").fetchone()
        assert not db.db.execute("PRAGMA foreign_key_check").fetchall()


GOLDEN_CHANNEL = {"id": "c1", "type": "ig", "publisher": "postiz", "external_id": "int-1", "secret_ref": "KEY",
                  "voice": None, "capabilities": ["post"], "settings": {"post_type": "post"}}


GOLDEN_CANONICAL = (
    '{"channels":[{"config":{"capabilities":["post"],"external_id":"int-1","id":"c1","publisher":"postiz",'
    '"secret_ref":"KEY","settings":{"post_type":"post"},"type":"ig","voice":null},"media":[{"duration":null,'
    '"height":null,"kind":"photo","sha256":"' + "ab" * 32 + '","size":3,"width":null}],"text":"Héllo"}],'
    '"kind":"post","tenant":"demo","v":2,"when_utc":"2026-11-06T15:00Z"}')


def golden_payload(**changes):
    slot = Slot(id="s1", tenant_slug="demo", at=datetime(2026, 11, 6, 15, 0, 30, tzinfo=timezone.utc), kind="post",
                channel_ids=["c1"], caption="Héllo", media_ids=["m1"])
    asset = Asset(id="m1", tenant_slug="demo", source="/any/a.jpg", kind="photo", sha256="ab" * 32, size=3)
    return execution_payload(slot.model_copy(update=changes), [GOLDEN_CHANNEL], [asset])


def test_approval_hash_v2_format_is_frozen():
    payload = golden_payload()
    assert payload["v"] == 2 and payload["when_utc"] == "2026-11-06T15:00Z"
    assert payload["channels"][0]["text"] == "Héllo" and payload["channels"][0]["media"][0]["sha256"] == "ab" * 32
    assert "/any/a.jpg" not in str(payload)  # the byte digest identifies the file, not its location
    # Changing this value invalidates every stored approval and breaks guard parity: do it only with a version bump.
    assert payload_hash(payload) == hashlib.sha256(GOLDEN_CANONICAL.encode()).hexdigest()
    assert payload_hash(payload) == "5dad2c96a20dc07d72dc3f47f04cd4cac619f08586d5568f31c8c52b58554d53"
    assert payload_hash(golden_payload(at=datetime(2026, 11, 6, 15, 0, 59, tzinfo=timezone.utc))) == payload_hash(payload)


def hash_of(store, slot):
    return store.content_hash(store.get_slot(slot.tenant_slug, slot.id))


@pytest.mark.parametrize("change", ["caption", "kind", "minute", "channel_settings", "channel_target", "media_bytes",
                                    "url_source"])
def test_approval_hash_v2_covers_the_final_payload(store, tenant, slot, tmp_path, change):
    asset, file = local_photo(store, slot, tmp_path)
    remote = Asset(tenant_slug=tenant.slug, source="https://media.test/a.jpg", kind="photo")
    store.add_asset(remote)
    slot.media_ids = [asset.id, remote.id]
    store.add_slot(slot)
    before = hash_of(store, slot)
    assert before == hash_of(store, slot)
    if change == "caption":
        statement = ("UPDATE slot SET caption='other' WHERE id=?", (slot.id,))
    elif change == "kind":
        statement = ("UPDATE slot SET kind='story' WHERE id=?", (slot.id,))
    elif change == "minute":
        statement = ("UPDATE slot SET at=? WHERE id=?", ((slot.at + timedelta(minutes=1)).isoformat(), slot.id))
    elif change == "channel_settings":
        tenant.channels[0].settings = {"post_type": "story"}
        store.register(tenant)
        statement = None
    elif change == "channel_target":
        tenant.channels[0].external_id = "another-integration"
        store.register(tenant)
        statement = None
    elif change == "media_bytes":
        file.write_bytes(b"replaced bytes")
        statement = None
    else:
        statement = ("UPDATE asset SET data=json_set(data,'$.source','https://media.test/b.jpg') WHERE id=?", (remote.id,))
    if statement:
        with store.db:
            store.db.execute(*statement)
    assert hash_of(store, slot) != before


def test_approval_hash_v2_ignores_what_does_not_reach_the_post(store, tenant, slot, tmp_path):
    asset, file = local_photo(store, slot, tmp_path)
    slot.media_ids = [asset.id]
    store.add_slot(slot)
    before = hash_of(store, slot)
    moved = tmp_path / "elsewhere.jpg"  # same bytes at another path
    moved.write_bytes(file.read_bytes())
    with store.db:
        store.db.execute("UPDATE asset SET data=json_set(data,'$.source',?) WHERE id=?", (str(moved), asset.id))
        store.db.execute("UPDATE slot SET at=? WHERE id=?", ((slot.at + timedelta(seconds=20)).isoformat(), slot.id))
    assert hash_of(store, slot) == before  # same minute, same bytes


def test_approval_hash_v2_media_order_and_tenant_matter(store, tenant, slot, tmp_path):
    first, _ = local_photo(store, slot, tmp_path, "a.jpg", b"first")
    second, _ = local_photo(store, slot, tmp_path, "b.jpg", b"second")
    forward = slot.model_copy(update={"id": "fwd", "media_ids": [first.id, second.id]})
    backward = slot.model_copy(update={"id": "bwd", "media_ids": [second.id, first.id]})
    store.add_slot(forward)
    store.add_slot(backward)
    assert hash_of(store, forward) != hash_of(store, backward)
    other = tenant.model_copy(deep=True)
    other.slug = "other"
    other.channels[0].id = "demo-feed-2"
    store.register(other)
    twin = Slot(tenant_slug="other", at=slot.at, kind=slot.kind, channel_ids=["demo-feed-2"], caption=slot.caption)
    plain = slot.model_copy(update={"id": "plain"})
    store.add_slot(twin)
    store.add_slot(plain)
    assert payload_hash(execution_payload(twin, [], [])) != payload_hash(execution_payload(plain, [], []))


# --- review of T1.3 (cross-family): remote media URL gates the approval; nonce expiry uses the decision-time clock ---

CLAIMED = "ab" * 32


def swap_source(store, asset_id, source):
    with store.db:
        store.db.execute("UPDATE asset SET data=json_set(data,'$.source',?) WHERE id=?", (source, asset_id))


def test_approval_hash_v2_remote_url_gates_the_approval_even_with_a_claimed_digest(store, tenant, slot, tmp_path):
    remote = Asset(tenant_slug=tenant.slug, source="https://media.test/approved.jpg", kind="photo", sha256=CLAIMED, size=10)
    store.add_asset(remote)
    local, _ = local_photo(store, slot, tmp_path)
    slot.media_ids = [remote.id]
    twin = slot.model_copy(update={"id": "twin", "media_ids": [local.id]})
    store.add_slot(slot)
    store.add_slot(twin)
    remote_before = hash_of(store, slot)
    swap_source(store, remote.id, "https://media.test/unapproved.jpg")  # same claimed digest, other address
    assert hash_of(store, slot) != remote_before
    local_before = hash_of(store, twin)
    swap_source(store, local.id, "https://media.test/unapproved.jpg")  # local file -> URL keeps the pinned sha256
    assert hash_of(store, twin) != local_before


def test_approval_is_reset_and_nothing_is_sent_when_the_media_url_is_swapped(store, tenant, slot, approver, now, client):
    tenant.approval.mode = "manual"
    remote = Asset(tenant_slug=tenant.slug, source="https://media.test/approved.jpg", kind="photo", sha256=CLAIMED, size=10)
    store.add_asset(remote)
    slot.media_ids = [remote.id]
    store.add_slot(slot)
    store.approve(tenant.slug, slot.id, actor=approver, via="cli", at=now)
    swap_source(store, remote.id, "https://media.test/unapproved.jpg")
    report = tick(store, tenant, clock=lambda: now, client=client)
    assert (report.published, report.blocked) == (0, 1)
    assert not store.deliveries(tenant.slug)
    assert store.get_slot(tenant.slug, slot.id).approved_version is None


def test_approval_nonce_that_expires_while_hashing_is_rejected_and_the_decision_is_timestamped_late(
        store, tenant, slot, approver, now, monkeypatch):
    store.add_slot(slot)
    challenge = card(store, slot, now, minutes=1)
    clock = [now]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    real_pinned = Store._pinned

    def slow_hashing(self, target):
        result = real_pinned(self, target)
        clock[0] = now + timedelta(minutes=2)  # hashing a big file took longer than the card lives
        return result

    monkeypatch.setattr(storage, "datetime", Clock)
    monkeypatch.setattr(Store, "_pinned", slow_hashing)
    with pytest.raises(ApprovalError, match="expired"):
        store.approve(tenant.slug, slot.id, actor=approver, via="bot", nonce=challenge.nonce)
    assert store.get_slot(tenant.slug, slot.id).approved_version is None and not store.approvals(tenant.slug, slot.id)
    assert store.db.execute("SELECT consumed_at FROM approval_nonce WHERE nonce=?", (challenge.nonce,)).fetchone()[0] is None
    clock[0] = now
    record = store.approve(tenant.slug, slot.id, actor=approver, via="cli")  # no `at`: stamped when it was decided
    assert record.ts == now + timedelta(minutes=2)
