"""Migration 003 and the platform entities: members, bots, channel ownership, ingress, attempts (PLAN section 4)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3

import pytest
from pydantic import ValidationError

from content_factory.models import (ActivePublisher, Attempt, AttemptState, AttemptStep, BotBinding, BotMode,
                                    IngressKind, IngressUpdate, Kind, Member, Role, Slot, State)
from content_factory.planner import admit
from content_factory.scheduler import tick
from content_factory.storage import LockedError, Store

MIGRATIONS = Path(__file__).parents[1] / "migrations"
NOW = datetime(2026, 10, 25, 10, tzinfo=timezone.utc)


def second_tenant(store, tenant, slug="other", **changes):
    other = tenant.model_copy(deep=True)
    other.slug = slug
    other.channels[0].id = f"{slug}-feed"
    for key, value in changes.items():
        setattr(other, key, value)
    store.register(other)
    return other


def rejected(store, sql, params=()):
    with pytest.raises(sqlite3.IntegrityError), store.db:
        store.db.execute(sql, params)


# --- migration -------------------------------------------------------------------------------------------

def test_upgrade_from_002_keeps_existing_rows(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    for name in ("001_core.sql", "002_recovery.sql"):
        shutil.copy(MIGRATIONS / name, old / name)
    with Store(tmp_path / "factory.sqlite3") as db:
        db.migrate(old)
        with db.db:
            db.db.execute("INSERT INTO tenant VALUES('demo','Demo','{}')")
            db.db.execute("INSERT INTO channel VALUES('demo','feed','{}')")
            db.db.execute("""INSERT INTO slot(id,tenant_slug,at,kind,caption,version,cancelled)
                VALUES('s1','demo','2026-10-25T10:00:00+00:00','post','hi',1,0)""")
            db.db.execute("INSERT INTO slot_channel VALUES('demo','s1','feed')")
            db.db.execute("""INSERT INTO delivery(id,tenant_slug,slot_id,channel_id,state,attempts,delivery_key,created_at)
                VALUES('d1','demo','s1','feed','published',1,'demo:s1:v1:feed','2026-10-25T10:00:00+00:00')""")
        db.migrate()  # default source: the checkout, versions 1 and 2 verified by checksum, the rest applied
        checkout = sorted(int(path.name[:3]) for path in MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))
        assert checkout[:4] == [1, 2, 3, 4]
        assert [r[0] for r in db.db.execute("SELECT version FROM schema_migrations ORDER BY version")] == checkout
        assert db.db.execute("SELECT state FROM delivery WHERE id='d1'").fetchone()[0] == "published"
        # A channel that existed before ownership was tracked was always published by the factory.
        assert db.active_publisher("demo", "feed") == ActivePublisher.FACTORY
        assert db.db.execute("SELECT postiz_org_id FROM tenant").fetchone()[0] is None
        assert not db.db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_migration_003_is_idempotent_and_checksummed(store):
    store.migrate()
    store.migrate()
    assert store.db.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=3").fetchone()[0] == 1


# --- members ---------------------------------------------------------------------------------------------

def member(tenant, **changes):
    data = {"tenant_slug": tenant.slug, "tg_user_id": 5120741201, "role": Role.APPROVER,
            "display_name": "Yevhen", "language": "ru"}
    return Member(**{**data, **changes})


def test_member_roundtrip_and_tenant_isolation(store, tenant):
    other = second_tenant(store, tenant)
    approver = member(tenant)
    store.add_member(approver)
    store.add_member(member(tenant, tg_user_id=2, role=Role.CONTRIBUTOR, display_name="Ivanka", language="uk"))
    assert store.get_member(tenant.slug, approver.id) == approver
    assert store.member_by_tg(tenant.slug, 5120741201) == approver
    assert [m.role for m in store.members(tenant.slug, Role.APPROVER)] == [Role.APPROVER]
    assert len(store.members(tenant.slug)) == 2
    # Another tenant sees none of it, and the same person can hold a different role there.
    assert store.members(other.slug) == []
    assert store.member_by_tg(other.slug, 5120741201) is None
    with pytest.raises(ValueError, match="not found"):
        store.get_member(other.slug, approver.id)
    store.add_member(member(other, role=Role.VIEWER))
    assert store.member_by_tg(other.slug, 5120741201).role == Role.VIEWER
    assert store.member_by_tg(tenant.slug, 5120741201).role == Role.APPROVER


def test_member_rejects_duplicates_and_unknown_tenant(store, tenant):
    store.add_member(member(tenant))
    with pytest.raises(ValueError, match="cannot add member"):
        store.add_member(member(tenant, display_name="Same person again"))
    with pytest.raises(ValueError, match="cannot add member"):
        store.add_member(member(tenant, tenant_slug="ghost", tg_user_id=9))
    assert len(store.members(tenant.slug)) == 1


@pytest.mark.parametrize("patch", [
    {"role": "owner"}, {"tg_user_id": 0}, {"display_name": "  "}, {"language": "ukr-UA"}, {"language": "UK"},
])
def test_member_model_rejects_bad_values(tenant, patch):
    with pytest.raises(ValidationError):
        member(tenant, **patch)


@pytest.mark.parametrize("role", list(Role))
def test_every_role_is_accepted_by_the_schema(store, tenant, role):
    store.add_member(member(tenant, role=role))
    assert store.member_by_tg(tenant.slug, 5120741201).role == role


@pytest.mark.parametrize("column,value", [("role", "owner"), ("display_name", "  "), ("language", "UK"),
                                          ("tg_user_id", 0)])
def test_schema_rejects_what_the_model_rejects(store, tenant, column, value):
    row = {"id": "m1", "tenant_slug": tenant.slug, "tg_user_id": 1, "role": "viewer", "display_name": "A",
           "language": "uk", "created_at": NOW.isoformat(), column: value}
    rejected(store, f"INSERT INTO member({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


# --- bot bindings ----------------------------------------------------------------------------------------

def binding(tenants, **changes):
    data = {"bot_id": "7001", "token_ref": "WWG_BOT_TOKEN", "mode": BotMode.WEBHOOK,
            "tenant_slugs": [t.slug for t in tenants], "secret_token_ref": "WWG_BOT_WEBHOOK_SECRET"}
    return BotBinding(**{**data, **changes})


def test_bind_bot_to_several_tenants(store, tenant):
    other = second_tenant(store, tenant)
    saved = binding([tenant, other])
    store.bind_bot(saved)
    assert store.get_bot("7001") == saved
    with pytest.raises(ValueError, match="not found"):
        store.get_bot("missing")


def test_second_webhook_on_the_same_token_is_rejected(store, tenant):
    store.bind_bot(binding([tenant]))
    with pytest.raises(ValueError, match="cannot bind bot"):
        store.bind_bot(binding([tenant], bot_id="7002"))
    assert store.db.execute("SELECT COUNT(*) FROM bot_binding").fetchone()[0] == 1


def test_failed_bind_leaves_nothing_behind(store, tenant):
    with pytest.raises(ValueError, match="cannot bind bot"):
        store.bind_bot(binding([tenant], tenant_slugs=[tenant.slug, "ghost"]))
    assert store.db.execute("SELECT COUNT(*) FROM bot_binding").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM bot_binding_tenant").fetchone()[0] == 0


def test_two_bots_cannot_share_a_webhook_secret(store, tenant):
    store.bind_bot(binding([tenant]))
    with pytest.raises(ValueError, match="cannot bind bot"):
        store.bind_bot(binding([tenant], bot_id="7002", token_ref="OTHER_BOT_TOKEN"))
    # Steward bots carry no secret, so any number of them coexist.
    for index in (3, 4):
        store.bind_bot(binding([tenant], bot_id=f"700{index}", token_ref=f"BOT_{index}", mode=BotMode.STEWARD,
                               secret_token_ref=None))
    assert store.db.execute("SELECT COUNT(*) FROM bot_binding").fetchone()[0] == 3


@pytest.mark.parametrize("patch,expected", [
    ({"secret_token_ref": None}, "requires secret_token_ref"),
    ({"mode": BotMode.STEWARD}, "must not carry"),
    ({"secret_token_ref": "WWG_BOT_TOKEN"}, "must differ"),
    ({"tenant_slugs": ["a", "a"]}, "unique"),
    ({"tenant_slugs": []}, "at least 1"),
    ({"token_ref": "1234:actual-token"}, "pattern"),
    ({"token_ref": "lower_case"}, "pattern"),
    ({"secret_token_ref": "s3cr3t-value"}, "pattern"),
    ({"bot_id": "bad id"}, "pattern"),
])
def test_bot_binding_model_rules(tenant, patch, expected):
    with pytest.raises(ValidationError, match=expected):
        binding([tenant], **patch)


@pytest.mark.parametrize("mode", list(BotMode))
def test_every_bot_mode_is_accepted_by_the_schema(store, tenant, mode):
    secret = "SECRET_REF" if mode == BotMode.WEBHOOK else None
    store.bind_bot(binding([tenant], mode=mode, secret_token_ref=secret))
    assert store.get_bot("7001").mode == mode


@pytest.mark.parametrize("row", [
    ("7001", "BOT_TOKEN", "webhook", None),                 # webhook without secret
    ("7001", "BOT_TOKEN", "steward", "SECRET_REF"),         # steward with a webhook secret
    ("7001", "BOT_TOKEN", "polling", None),                 # unknown mode
    ("7001", "1234:actual-token", "steward", None),         # a token value instead of a name
    ("7001", "bot_token", "steward", None),                 # lowercase
    ("7001", "BOT_TOKEN", "webhook", "BOT_TOKEN"),          # secret equals token
    ("bad id", "BOT_TOKEN", "steward", None),
])
def test_schema_enforces_bot_rules_without_the_model(store, row):
    rejected(store, "INSERT INTO bot_binding(bot_id,token_ref,mode,secret_token_ref) VALUES(?,?,?,?)", row)


# --- active_publisher ------------------------------------------------------------------------------------

def test_register_seeds_the_owner_but_never_overwrites_it(store, tenant):
    legacy = second_tenant(store, tenant, "legacy")
    legacy.channels[0].active_publisher = ActivePublisher.LEGACY_YOURHELP
    store.register(legacy)  # re-register: the seed was FACTORY, the YAML now says legacy; DB still wins
    assert store.active_publisher("legacy", "legacy-feed") == ActivePublisher.FACTORY
    fresh = tenant.model_copy(deep=True)
    fresh.slug, fresh.channels[0].id = "fresh", "fresh-feed"
    fresh.channels[0].active_publisher = ActivePublisher.LEGACY_AUTOPOST
    store.register(fresh)
    assert store.active_publisher("fresh", "fresh-feed") == ActivePublisher.LEGACY_AUTOPOST
    fresh.channels[0].active_publisher = ActivePublisher.FACTORY
    store.register(fresh)  # YAML edited back to factory does not undo the database state
    assert store.active_publisher("fresh", "fresh-feed") == ActivePublisher.LEGACY_AUTOPOST


def test_owner_is_not_part_of_stored_config_or_the_approval_hash(store, tenant, slot):
    store.add_slot(slot)
    before = store.content_hash(slot)
    store.set_active_publisher(tenant.slug, "demo-feed", ActivePublisher.LEGACY_AUTOPOST,
                               expected=ActivePublisher.FACTORY)
    assert store.content_hash(slot) == before
    channel_config = json.loads(store.db.execute("SELECT config FROM channel").fetchone()[0])
    tenant_config = json.loads(store.db.execute("SELECT config FROM tenant").fetchone()[0])
    assert "active_publisher" not in channel_config
    assert all("active_publisher" not in c for c in tenant_config["channels"])
    assert tenant_config["shabbat_locations"] and tenant_config["kind"] == "charity"


def test_cutover_is_compare_and_swap_and_journaled(store, tenant):
    swap = store.set_active_publisher
    with pytest.raises(ValueError, match="expected legacy_autopost"):
        swap(tenant.slug, "demo-feed", ActivePublisher.LEGACY_YOURHELP, expected=ActivePublisher.LEGACY_AUTOPOST)
    with pytest.raises(ValueError, match="already owned"):
        swap(tenant.slug, "demo-feed", ActivePublisher.FACTORY, expected=ActivePublisher.FACTORY)
    with pytest.raises(ValueError, match="unknown channel"):
        swap(tenant.slug, "ghost", ActivePublisher.LEGACY_YOURHELP, expected=ActivePublisher.FACTORY)
    swap(tenant.slug, "demo-feed", ActivePublisher.LEGACY_YOURHELP, expected=ActivePublisher.FACTORY)
    assert store.active_publisher(tenant.slug, "demo-feed") == ActivePublisher.LEGACY_YOURHELP
    event = store.db.execute("SELECT details FROM event_log WHERE event='active_publisher_changed'").fetchone()
    assert json.loads(event[0]) == {"channel_id": "demo-feed", "from": "factory", "to": "legacy_yourhelp"}


def test_cutover_refused_while_a_tick_holds_the_lock(store, tenant):
    with Store(store.path) as ticking, ticking.lock():
        with pytest.raises(LockedError):
            store.set_active_publisher(tenant.slug, "demo-feed", ActivePublisher.LEGACY_AUTOPOST,
                                       expected=ActivePublisher.FACTORY)
    assert store.active_publisher(tenant.slug, "demo-feed") == ActivePublisher.FACTORY


@pytest.mark.parametrize("owner", list(ActivePublisher))
def test_every_owner_is_accepted_by_the_schema(store, tenant, owner):
    with store.db:
        store.db.execute("UPDATE channel SET active_publisher=?", (owner,))
    assert store.active_publisher(tenant.slug, "demo-feed") == owner


def test_schema_rejects_two_owners_or_unknown_owner(store):
    rejected(store, "UPDATE channel SET active_publisher='factory,legacy_autopost'")
    rejected(store, "UPDATE channel SET active_publisher=NULL")
    rejected(store, "UPDATE channel SET active_publisher='nobody'")


def test_factory_ignores_channels_owned_by_legacy(store, tenant, slot, client):
    store.set_active_publisher(tenant.slug, "demo-feed", ActivePublisher.LEGACY_AUTOPOST,
                               expected=ActivePublisher.FACTORY)
    store.add_slot(slot)
    # tick() re-registers the YAML (owner FACTORY); that must not hand the channel back.
    report = tick(store, tenant, clock=lambda: NOW, client=client)
    assert (report.published, report.blocked, report.skipped) == (0, 0, 0)
    assert store.deliveries(tenant.slug) == []
    # Not published by the factory also means not "missed": the legacy engine still owns the slot.
    report = tick(store, tenant, clock=lambda: NOW + timedelta(hours=24), client=client)
    assert report.missed == 0 and not store.get_slot(tenant.slug, slot.id).missed
    store.set_active_publisher(tenant.slug, "demo-feed", ActivePublisher.FACTORY, expected=ActivePublisher.LEGACY_AUTOPOST)
    assert tick(store, tenant, clock=lambda: NOW, client=client).published == 1


def test_mixed_ownership_sends_only_the_owned_channel(store, tenant, slot, client):
    second = tenant.channels[0].model_copy(update={"id": "second"})
    tenant.channels.append(second)
    store.register(tenant)
    store.set_active_publisher(tenant.slug, "demo-feed", ActivePublisher.LEGACY_YOURHELP,
                               expected=ActivePublisher.FACTORY)
    slot.channel_ids.append("second")
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: NOW, client=client).published == 1
    assert [d.channel_id for d in store.deliveries(tenant.slug)] == ["second"]


# --- per-channel daily cap -------------------------------------------------------------------------------

def test_per_channel_cap_counts_the_channel_not_the_kind(tenant, slot):
    tenant.channels.append(tenant.channels[0].model_copy(update={"id": "second"}))
    tenant.schedule.per_channel_caps = {"demo-feed": 1}
    earlier = slot.model_copy(update={"id": "earlier", "kind": Kind.STORY, "at": NOW - timedelta(hours=1)})
    assert "daily cap: channel demo-feed" in admit(slot, tenant, [earlier])
    # Another channel, another local day, a cancelled or another tenant's slot do not count.
    assert admit(slot.model_copy(update={"channel_ids": ["second"]}), tenant, [earlier]) == []
    assert admit(slot, tenant, [earlier.model_copy(update={"at": NOW - timedelta(days=1)})]) == []
    assert admit(slot, tenant, [earlier.model_copy(update={"cancelled": True})]) == []
    assert admit(slot, tenant, [earlier.model_copy(update={"tenant_slug": "other"})]) == []
    tenant.schedule.per_channel_caps = {"demo-feed": 2}
    assert admit(slot, tenant, [earlier]) == []


def test_per_channel_cap_blocks_the_second_send(store, tenant, slot, client):
    tenant.schedule.per_channel_caps = {"demo-feed": 1}
    store.add_slot(slot)
    assert tick(store, tenant, clock=lambda: NOW, client=client).published == 1
    extra = slot.model_copy(update={"id": "extra", "kind": Kind.STORY})
    store.add_slot(extra)
    assert tick(store, tenant, clock=lambda: NOW, client=client).blocked == 1


def test_per_channel_cap_counts_each_channels_own_attempt_time(store, tenant, client):
    """history() dates a multi-channel slot by its first delivery; the cap must date each channel by its own."""
    tenant.timezone = "UTC"
    tenant.channels.append(tenant.channels[0].model_copy(update={"id": "second"}))
    tenant.schedule.per_channel_caps = {"second": 0}
    store.register(tenant)
    before_midnight = datetime(2026, 10, 25, 23, 59, tzinfo=timezone.utc)
    after_midnight = datetime(2026, 10, 26, 0, 1, tzinfo=timezone.utc)
    store.add_slot(Slot(id="old", tenant_slug=tenant.slug, at=before_midnight, kind=Kind.POST,
                        channel_ids=["demo-feed", "second"], caption="old"))
    first = tick(store, tenant, clock=lambda: before_midnight, client=client)
    assert (first.published, first.blocked) == (1, 1)            # second is held back by its cap of 0
    tenant.schedule.per_channel_caps = {"second": 1}
    assert tick(store, tenant, clock=lambda: after_midnight, client=client).published == 1   # second, new day
    store.add_slot(Slot(id="new", tenant_slug=tenant.slug, at=after_midnight, kind=Kind.STORY,
                        channel_ids=["second"], caption="new"))
    again = tick(store, tenant, clock=lambda: after_midnight, client=client)
    assert (again.published, again.blocked) == (0, 1)            # the cap of 1 for 26 Oct is already used
    # The same through admit(): the slot-level history alone would date old/second to 25 Oct and miss it.
    candidate = store.get_slot(tenant.slug, "new").model_copy(update={"at": after_midnight})
    assert admit(candidate, tenant, store.history(tenant.slug)) == []
    assert admit(candidate, tenant, store.history(tenant.slug),
                 channel_attempts=store.channel_attempts(tenant.slug)) == ["daily cap: channel second"]


# --- postiz organisation 1:1 -----------------------------------------------------------------------------

def test_one_postiz_org_per_tenant(store, tenant):
    store.register(store_copy := tenant.model_copy(deep=True))
    second_tenant(store, tenant, "alpha", postiz_org_id="org-1", postiz_api_key_ref="ALPHA_POSTIZ_KEY")
    # The demo tenant has no org: NULLs never collide. Another tenant on the same org is refused, whatever its key.
    with pytest.raises(ValueError, match="already bound to another tenant"):
        second_tenant(store, tenant, "beta", postiz_org_id="org-1", postiz_api_key_ref="BETA_POSTIZ_KEY")
    assert store.db.execute("SELECT tenant_slug FROM tenant WHERE postiz_org_id='org-1'").fetchall()[0][0] == "alpha"
    # Re-registering the owner, and moving it to a new org, is fine.
    alpha = store_copy.model_copy(deep=True)
    alpha.slug, alpha.channels[0].id = "alpha", "alpha-feed"
    alpha.postiz_org_id, alpha.postiz_api_key_ref = "org-2", "ALPHA_POSTIZ_KEY"
    store.register(alpha)
    assert store.db.execute("SELECT postiz_org_id FROM tenant WHERE tenant_slug='alpha'").fetchone()[0] == "org-2"
    rejected(store, "UPDATE tenant SET postiz_org_id='org-2' WHERE tenant_slug='demo'")


def test_two_tenants_cannot_share_one_postiz_key(store, tenant):
    second_tenant(store, tenant, "alpha", postiz_org_id="org-A", postiz_api_key_ref="SHARED_POSTIZ_KEY")
    with pytest.raises(ValueError, match="postiz_api_key_ref 'SHARED_POSTIZ_KEY' is already used"):
        second_tenant(store, tenant, "beta", postiz_org_id="org-B", postiz_api_key_ref="SHARED_POSTIZ_KEY")
    assert store.db.execute("SELECT COUNT(*) FROM tenant WHERE tenant_slug='beta'").fetchone()[0] == 0
    second_tenant(store, tenant, "gamma", postiz_org_id="org-C", postiz_api_key_ref="GAMMA_POSTIZ_KEY")


# --- ingress_update --------------------------------------------------------------------------------------

def ingest(store, **changes):
    row = IngressUpdate(**{"bot_id": "7001", "update_id": 1, "tg_user_id": 42, "kind": IngressKind.MEDIA,
                           "raw_ref": "inbox/7001/1.json", "ts": NOW, **changes}).model_dump(mode="json")
    store.db.execute(f"INSERT INTO ingress_update({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


@pytest.fixture
def bot(store, tenant):
    other = second_tenant(store, tenant)
    store.bind_bot(binding([tenant]))
    return other


def test_redelivered_update_is_stored_once(store, bot):
    with store.db:
        ingest(store)
    for _ in range(2):  # Telegram retries until ACK
        with pytest.raises(sqlite3.IntegrityError), store.db:
            ingest(store)
    with store.db:
        ingest(store, update_id=2, media_group_id="album-9")
    assert store.db.execute("SELECT COUNT(*) FROM ingress_update").fetchone()[0] == 2


def test_ingress_tenant_is_optional_but_must_be_served_by_the_bot(store, tenant, bot):
    with store.db:
        ingest(store)                                          # tenant not chosen yet
        ingest(store, update_id=2, tenant_slug=tenant.slug)    # chosen, and the bot serves it
    with pytest.raises(sqlite3.IntegrityError), store.db:
        ingest(store, update_id=3, tenant_slug=bot.slug)       # another tenant the bot is not bound to
    with pytest.raises(sqlite3.IntegrityError), store.db:
        ingest(store, update_id=4, tenant_slug="ghost")


def test_ingress_needs_a_known_bot(store):
    with pytest.raises(sqlite3.IntegrityError), store.db:
        ingest(store, bot_id="unknown-bot")


@pytest.mark.parametrize("kind", list(IngressKind))
def test_every_ingress_kind_is_accepted_by_the_schema(store, bot, kind):
    with store.db:
        ingest(store, kind=kind)


def test_ingress_schema_rejects_what_the_model_rejects(store, bot):
    with pytest.raises(ValidationError):
        ingest(store, kind="sticker")
    with pytest.raises(ValidationError):
        ingest(store, raw_ref="")
    rejected(store, "INSERT INTO ingress_update(bot_id,update_id,tg_user_id,kind,raw_ref,ts) VALUES('7001',9,1,'sticker','x','t')")
    rejected(store, "INSERT INTO ingress_update(bot_id,update_id,tg_user_id,kind,raw_ref,ts) VALUES('7001',9,1,'text','','t')")


# --- attempt ---------------------------------------------------------------------------------------------

@pytest.fixture
def known_slot(store, slot):
    store.add_slot(slot)
    return slot


def reserve(store, slot, *, post="post-1", step=AttemptStep.SEND, attempt_id="a1", state=AttemptState.RESERVED, **changes):
    row = Attempt(**{"tenant_slug": slot.tenant_slug, "slot_id": slot.id, "channel_id": slot.channel_ids[0],
                     "attempt_id": attempt_id, "postiz_post_id": post, "step": step, "state": state,
                     "created_at": NOW, "updated_at": NOW, **changes}).model_dump(mode="json")
    store.db.execute(f"INSERT INTO attempt({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def move(store, post, attempt_id, state, step="send"):
    store.db.execute("UPDATE attempt SET state=? WHERE postiz_post_id=? AND step=? AND attempt_id=?",
                     (state, post, step, attempt_id))


def test_attempt_key_is_unique(store, known_slot):
    with store.db:
        reserve(store, known_slot)
    with pytest.raises(sqlite3.IntegrityError), store.db:
        reserve(store, known_slot)


def test_only_one_attempt_may_have_an_external_effect(store, known_slot):
    with store.db:
        reserve(store, known_slot, attempt_id="a1")
        reserve(store, known_slot, attempt_id="a2")  # two reservations may coexist
        move(store, "post-1", "a1", "sent")           # journaled before the HTTP call
    with pytest.raises(sqlite3.IntegrityError), store.db:
        move(store, "post-1", "a2", "sent")           # a concurrent second sender is refused by the database
    with store.db:
        move(store, "post-1", "a1", "unknown")        # lost response: still blocks everyone
    with pytest.raises(sqlite3.IntegrityError), store.db:
        move(store, "post-1", "a2", "sent")
    with store.db:
        move(store, "post-1", "a1", "done")
    for state in ("sent", "unknown", "done"):         # a published post is never admitted again
        with pytest.raises(sqlite3.IntegrityError), store.db:
            move(store, "post-1", "a2", state)
    with store.db:
        reserve(store, known_slot, attempt_id="a3")   # reserving is harmless, only the effect is fenced
        move(store, "post-1", "a2", "denied")


def test_proven_no_effect_frees_the_step(store, known_slot):
    with store.db:
        reserve(store, known_slot, attempt_id="a1", state=AttemptState.SENT)
        reserve(store, known_slot, attempt_id="a2")
        move(store, "post-1", "a1", "denied")
        move(store, "post-1", "a2", "sent")


def test_the_attempt_journal_cannot_be_rewritten_to_free_a_step(store, known_slot):
    with store.db:
        reserve(store, known_slot, attempt_id="a1", state=AttemptState.UNKNOWN)
        reserve(store, known_slot, attempt_id="a2")
    for sql in (
        "UPDATE attempt SET state='denied' WHERE attempt_id='a1'",      # unknown is not proven: it cannot be denied
        "UPDATE attempt SET state='reserved' WHERE attempt_id='a1'",
        "UPDATE attempt SET state='sent' WHERE attempt_id='a1'",
        "UPDATE attempt SET postiz_post_id='post-2' WHERE attempt_id='a1'",   # re-keying onto another post
        "UPDATE attempt SET step='comment' WHERE attempt_id='a1'",
        "UPDATE attempt SET slot_id='other' WHERE attempt_id='a1'",
        "UPDATE attempt SET tenant_slug='other' WHERE attempt_id='a1'",
        "UPDATE attempt SET channel_id='other' WHERE attempt_id='a1'",
        "UPDATE attempt SET attempt_id='a9' WHERE attempt_id='a1'",
        "DELETE FROM attempt WHERE attempt_id='a1'",
        "DELETE FROM attempt WHERE attempt_id='a2'",
        "UPDATE attempt SET state='done' WHERE attempt_id='a2'",        # reserved never jumps over sent
    ):
        rejected(store, sql)
    assert store.db.execute("SELECT attempt_id,state FROM attempt ORDER BY attempt_id").fetchall()[0][1] == "unknown"
    with store.db:
        move(store, "post-1", "a1", "done")                              # the only way out of unknown
    for state in ("reserved", "sent", "unknown", "denied"):
        rejected(store, f"UPDATE attempt SET state='{state}' WHERE attempt_id='a1'")
    with store.db:
        store.db.execute("UPDATE attempt SET updated_at='later' WHERE attempt_id='a1'")   # bookkeeping stays editable
        move(store, "post-1", "a2", "denied")
    for state in ("reserved", "sent", "unknown", "done"):
        rejected(store, f"UPDATE attempt SET state='{state}' WHERE attempt_id='a2'")


def test_other_steps_and_posts_are_independent(store, known_slot):
    with store.db:
        reserve(store, known_slot, state=AttemptState.DONE)
        reserve(store, known_slot, step=AttemptStep.FINALIZE, state=AttemptState.SENT)
        reserve(store, known_slot, step=AttemptStep.COMMENT, state=AttemptState.SENT)
        reserve(store, known_slot, post="post-2", state=AttemptState.SENT)


def test_attempt_is_tied_to_its_own_tenant_slot_and_channel(store, tenant, known_slot):
    other = second_tenant(store, tenant)
    with pytest.raises(sqlite3.IntegrityError), store.db:
        reserve(store, known_slot, tenant_slug=other.slug)       # demo's slot under another tenant
    with pytest.raises(sqlite3.IntegrityError), store.db:
        reserve(store, known_slot, channel_id="other-feed")      # a channel the slot does not target
    with pytest.raises(sqlite3.IntegrityError), store.db:
        reserve(store, known_slot, slot_id="no-such-slot")


@pytest.mark.parametrize("step", list(AttemptStep))
@pytest.mark.parametrize("state", list(AttemptState))
def test_every_step_and_state_is_accepted_by_the_schema(store, known_slot, step, state):
    with store.db:
        reserve(store, known_slot, step=step, state=state)


def test_attempt_schema_rejects_what_the_model_rejects(store, known_slot):
    for patch in ({"step": "publish"}, {"state": "maybe"}, {"postiz_post_id": ""}, {"attempt_id": ""}):
        with pytest.raises(ValidationError):
            reserve(store, known_slot, **patch)
    row = (known_slot.tenant_slug, known_slot.id, known_slot.channel_ids[0], "a", "p", "send", "reserved", "t", "t")
    sql = ("INSERT INTO attempt(tenant_slug,slot_id,channel_id,attempt_id,postiz_post_id,step,state,created_at,updated_at)"
           " VALUES(?,?,?,?,?,?,?,?,?)")
    for index, bad in ((5, "publish"), (6, "maybe"), (4, ""), (3, "")):
        rejected(store, sql, (*row[:index], bad, *row[index + 1:]))


def test_delivery_states_unchanged(store, tenant, slot):
    """Attempt states are a separate vocabulary; the delivery ledger from 001/002 is untouched."""
    store.add_slot(slot)
    assert store.begin_delivery(slot, slot.channel_ids[0]).state == State.SUBMITTING
