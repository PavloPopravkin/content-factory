"""Health watchdog (PLAN-PLATFORM 7.5 item 6, F5 T5.3; automation-inventory CF-7, CF-9).

The stand here is real where it matters: the policy API is the real FastAPI app, the heartbeat is written by the real
`scheduler.tick`, the alert goes through the real outbox. Only the transports are fake: HTTP is routed by respx (so
"the factory is stopped" is a connection error) and Telegram is `FakeTelegramIO`. Nothing here reaches a network.
"""
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
import secrets
import shutil
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
from typer.testing import CliRunner

from content_factory import health, scheduler, shabbat
from content_factory.api.policy import PROBE_ORG, create_app, sign_request, sign_response
from content_factory.bot.telegram_io import FakeTelegramIO, Rejected, Uncertain
from content_factory.cli import app as cli_app
from content_factory.config import load_tenant
from content_factory.health import HealthConfig, Status
from content_factory.models import ActivePublisher, Asset, ChannelContent, Result, Slot, State
from content_factory.storage import LockedError, Store, utc_text

SECRET = "k" * 40
ORG = "org-1"
ORG_KEY = "o" * 40                                                 # the organisation's Postiz API key (invented)
KEYS = {"POSTIZ_KEY": ORG_KEY}
BOT, CHAT, TOKEN_REF = "7900", 4242, "CF_ALERT_BOT_TOKEN"
POLICY, POSTIZ = "http://policy.test", "http://postiz.test/"
WED = datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc)           # far from every Shabbat window
SATURDAY_NOON = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


class Clock:
    def __init__(self, now: datetime = WED) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class World:
    cfg: HealthConfig
    tenant: object
    store: Store
    clock: Clock
    io: FakeTelegramIO
    client: httpx.Client
    policy: TestClient
    policy_down: bool = False
    postiz_down: bool = False
    postiz_calls: int = 0
    mutate: object = None  # (request, response) -> response, applied to the policy answer
    ops: list = field(default_factory=list)

    # transports ------------------------------------------------------------------------------------------------
    def policy_handler(self, request: httpx.Request) -> httpx.Response:
        if self.policy_down:
            raise httpx.ConnectError("connection refused", request=request)
        answer = self.policy.post(request.url.path, content=request.content,
                                  headers={k: v for k, v in request.headers.items() if k.lower().startswith("x-cf-")})
        response = httpx.Response(answer.status_code, content=answer.content, headers={
            k: v for k, v in answer.headers.items() if k.lower() in ("content-type", "x-cf-response-signature")})
        return self.mutate(request, response) if self.mutate else response

    def postiz_handler(self, request: httpx.Request) -> httpx.Response:
        self.postiz_calls += 1
        if self.postiz_down:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, text="ok")

    # the factory ------------------------------------------------------------------------------------------------
    def beat(self, at: datetime | None = None) -> None:
        """A publish tick by the real scheduler, at `at` (default: now). Nothing is due, so it publishes nothing."""
        when = at or self.clock.now
        scheduler.tick(self.store, self.tenant, clock=lambda: when)

    def admit(self, post_id: str = "ghost") -> httpx.Response:
        """A reservation for a post the factory never made: a real signed admit under the organisation's key
        (docs/guard-contract.md), answered with a journaled deny."""
        body = json.dumps({"phase": "reserve", "org": ORG,
                           "integration": {"id": "i", "providerIdentifier": "telegram", "internalId": "c"},
                           "post": {"id": post_id}, "method": "post", "payload": {"internalId": "c", "posts": []},
                           "temporal": None, "guard_flags": []}).encode()
        self.ops.append(post_id)
        nonce, stamp = secrets.token_hex(12), int(self.clock.now.timestamp())
        return self.policy.post("/policy/admit", content=body, headers={
            "X-CF-Key-Id": ORG, "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce, "X-CF-Signature": sign_request(
                ORG_KEY, timestamp=stamp, nonce=nonce, method="POST", path="/policy/admit", body=body)})

    # the watchdog -----------------------------------------------------------------------------------------------
    def run(self, cfg: HealthConfig | None = None) -> health.HealthReport:
        return health.run(cfg or self.cfg, io=self.io, client=self.client, clock=self.clock)

    def at(self, moment: datetime) -> None:
        self.clock.now = moment

    def outbox(self) -> list[dict]:
        with Store(self.cfg.state_db) as state:
            return [dict(r) for r in state.db.execute(
                "SELECT dedupe_key,kind,state,not_before,text FROM bot_outbox ORDER BY rowid")]

    def window(self) -> shabbat.Window:
        verdict = shabbat.check(SATURDAY_NOON, self.cfg.locations)
        assert verdict.window is not None and verdict.window.contains(SATURDAY_NOON)
        return verdict.window

    def texts(self) -> list[str]:
        return [m["text"] for m in self.io.sent]


def build(tmp_path, tenant, client, respx_mock) -> World:
    tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG, "POSTIZ_KEY"
    store = Store(tmp_path / "factory.sqlite3")
    store.db.execute("PRAGMA synchronous=OFF")  # these tests are about logic; fsync only makes them slow
    store.migrate()
    store.register(tenant)
    clock = Clock()
    policy = TestClient(create_app(db_path=store.path, tenants=[tenant], secret=SECRET, clock=clock, transport_clock=clock,
                                   keys=KEYS))
    cfg = HealthConfig(store.path, tmp_path / "factory.health.sqlite3", (tenant,), BOT, TOKEN_REF, CHAT,
                       policy_url=POLICY, policy_secret=SECRET, postiz_url=POSTIZ)
    world = World(cfg, tenant, store, clock, FakeTelegramIO(), client, policy)
    respx_mock.route(host="policy.test").mock(side_effect=world.policy_handler)
    respx_mock.route(host="postiz.test").mock(side_effect=world.postiz_handler)
    return world


@pytest.fixture
def world(tmp_path, tenant, client, respx_mock):
    w = build(tmp_path, tenant, client, respx_mock)
    yield w
    w.store.db.close()


def by_name(report: health.HealthReport) -> dict[str, health.CheckResult]:
    return {c.name: c for c in report.checks}


def statuses(report: health.HealthReport) -> dict[str, str]:
    return {c.name: c.status.value for c in report.checks}


# --- a healthy factory is silent ---------------------------------------------------------------------------------

def test_a_healthy_factory_passes_every_check_and_says_nothing(world):
    world.beat(WED - 30 * timedelta(seconds=1))
    report = world.run()
    healthy = dict.fromkeys(("db", "ticks", "slots", "guard_api", "postiz", "shabbat_baseline"), "ok")
    assert statuses(report) == healthy
    assert report.ok and report.facts == {"guard_denials_24h": 0, "unknown_deliveries": 0}
    assert world.io.calls == [] and world.outbox() == []
    first = health.read_status(world.cfg.state_db)
    assert {n: e["status"] for n, e in first.items()} == healthy
    world.at(WED + 5 * MIN)
    world.beat()
    assert world.run().ok
    second = health.read_status(world.cfg.state_db)
    assert {n: e["since"] for n, e in second.items()} == {n: e["since"] for n, e in first.items()}  # "ok since" is stable
    assert all(second[n]["updated_at"] > first[n]["updated_at"] for n in second)


def test_unsendable_media_of_a_yourhelp_slot_alerts_a_day_ahead(tmp_path, tenant, client, respx_mock):
    channel = tenant.channels[0]
    tenant.slug, channel.id, channel.publisher = "yourhelp", "yourhelp-tgcamp", "telegram"
    channel.active_publisher = ActivePublisher.FACTORY
    world = build(tmp_path, tenant, client, respx_mock)
    files = {name: tmp_path / f"{name}.mp4" for name in ("soon", "later", "shared")}
    assets = {name: Asset(tenant_slug="yourhelp", source=str(path), kind="video") for name, path in files.items()}
    with world.store.db:
        world.store.db.executemany("INSERT INTO asset VALUES(?,?,?)", [
            (asset.id, asset.tenant_slug, asset.model_dump_json()) for asset in assets.values()])
    # The channel's own list replaces the shared one, whose file nobody sends here.
    slots = {}
    for name, hours in (("soon", 24), ("later", 25)):
        slots[name] = Slot(tenant_slug="yourhelp", at=WED + timedelta(hours=hours), kind="post",
                           channel_ids=[channel.id], media_ids=[assets["shared"].id, assets[name].id],
                           channel_content={channel.id: ChannelContent(media_ids=[assets[name].id])})
        world.store.add_slot(slots[name])
    world.beat()
    media = by_name(world.run())["media"]
    assert media.status is Status.FAIL and media.detail.endswith(f"{slots['soon'].id}: missing"), media
    [message] = world.io.sent
    assert slots["soon"].id in message["text"] and "docs/runbook-guard.md" in message["text"]
    files["soon"].write_bytes(b"synthetic")
    assert statuses(world.run())["media"] == "ok" and len(world.io.sent) == 2
    files["soon"].unlink()
    with world.store.db:  # legacy prepares its own files
        world.store.db.execute("UPDATE channel SET active_publisher='legacy_yourhelp'")
    assert statuses(world.run())["media"] == "ok"
    world.store.db.close()


@pytest.mark.parametrize(("kind", "sizes", "reason"), [("photo", (11,), "over 10 MB"), ("video", (30, 30), "together over 50 MB")])
def test_media_over_the_limits_of_the_publisher_alerts_a_day_ahead(tmp_path, tenant, client, respx_mock, kind, sizes, reason):
    channel = tenant.channels[0]
    tenant.slug, channel.id, channel.publisher = "yourhelp", "yourhelp-tgcamp", "telegram"
    channel.active_publisher = ActivePublisher.FACTORY
    world = build(tmp_path, tenant, client, respx_mock)
    assets = []
    for n, size in enumerate(sizes):
        path = tmp_path / f"{n}.bin"
        with path.open("wb") as sparse:
            sparse.truncate(size * 1024 ** 2)
        assets.append(Asset(tenant_slug="yourhelp", source=str(path), kind=kind))
        world.store.add_asset(assets[-1])
    slot = Slot(tenant_slug="yourhelp", at=WED + timedelta(hours=1), kind="post", channel_ids=[channel.id],
                media_ids=[asset.id for asset in assets])
    world.store.add_slot(slot)
    world.beat()
    media = by_name(world.run())["media"]
    assert media.status is Status.FAIL and media.detail.endswith(f"{slot.id}: {reason}"), media
    world.store.db.close()


@pytest.mark.parametrize(("links", "fails"), [(10, False), (11, True)])
def test_an_album_over_the_limit_alerts_a_day_ahead_even_when_it_is_only_links(tmp_path, tenant, client, respx_mock,
                                                                                links, fails):
    channel = tenant.channels[0]
    tenant.slug, channel.id, channel.publisher = "yourhelp", "yourhelp-tgcamp", "telegram"
    channel.active_publisher = ActivePublisher.FACTORY
    world = build(tmp_path, tenant, client, respx_mock)
    assets = [Asset(tenant_slug="yourhelp", source=f"https://media.example.test/{n}.jpg", kind="photo") for n in range(links)]
    for asset in assets:
        world.store.add_asset(asset)
    slot = Slot(tenant_slug="yourhelp", at=WED + timedelta(hours=1), kind="post", channel_ids=[channel.id],
                media_ids=[asset.id for asset in assets])
    world.store.add_slot(slot)
    world.beat()
    media = by_name(world.run())["media"]
    if fails:
        assert media.status is Status.FAIL and media.detail.endswith(f"{slot.id}: over 10 files"), media
    else:
        assert media.status is Status.OK, media
    world.store.db.close()


def test_the_probe_leaves_no_guard_event_and_is_never_an_allow(world):
    world.beat()
    for _ in range(3):
        assert world.run().ok
    assert world.store.db.execute("SELECT count(*) FROM guard_event").fetchone()[0] == 0
    assert world.store.db.execute("SELECT count(*) FROM policy_nonce").fetchone()[0] == 3  # it did write: the DB is exercised
    assert world.store.db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 0
    assert world.store.db.execute("SELECT count(*) FROM guard_attempt").fetchone()[0] == 0


def test_no_tenant_may_own_the_probe_organisation(world):
    other = world.tenant.model_copy(deep=True)
    other.postiz_org_id = PROBE_ORG
    with pytest.raises(ValueError, match="reserved"):
        create_app(db_path=world.store.path, tenants=[other], secret=SECRET)


# --- the factory stops (the done criterion) ---------------------------------------------------------------------

def test_a_stopped_factory_alerts_within_two_minutes(world):
    """Cron runs the watchdog every minute. The factory is healthy until 10 s after the first run, then stops."""
    stopped_at = WED + timedelta(seconds=10)
    first_alert_at = None
    for minute in range(0, 4):
        world.at(WED + minute * MIN)
        if world.clock.now < stopped_at:
            world.beat()                       # the live factory ticks
        else:
            world.policy_down = True           # factory-api is gone and no tick runs any more
        world.run()
        if world.io.sent and first_alert_at is None:
            first_alert_at = world.clock.now
    assert first_alert_at is not None
    assert first_alert_at - stopped_at <= 2 * MIN
    message = world.io.sent[0]
    assert message["chat_id"] == CHAT and message["bot_id"] == BOT
    assert 'Проверка "policy API для guard" не проходит' in message["text"] and "отклоняет все посты" in message["text"]
    assert "docs/runbook-guard.md" in message["text"]
    assert SECRET not in message["text"]


def test_silence_of_the_tick_is_an_incident_only_after_two_minutes(world):
    world.beat(WED)
    world.at(WED + timedelta(seconds=120))
    assert statuses(world.run())["ticks"] == "ok" and world.io.calls == []
    world.at(WED + timedelta(seconds=121))
    report = world.run()
    assert by_name(report)["ticks"].status is Status.FAIL and "no tick for 121 s" in by_name(report)["ticks"].detail
    [message] = world.io.sent
    assert 'Проверка "tick планировщика" не проходит' in message["text"] and "Новые посты не уходят" in message["text"]


def test_a_tenant_that_never_ticked_is_a_failure_not_a_pass(world):
    report = world.run()
    assert by_name(report)["ticks"].status is Status.FAIL and "no tick recorded" in by_name(report)["ticks"].detail


def test_a_tick_that_crashed_is_reported_with_its_class_name_only(world, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret-looking message https://x:y@host")
    monkeypatch.setattr(scheduler, "_tick", boom)
    with pytest.raises(RuntimeError):
        world.beat()
    row = dict(world.store.db.execute("SELECT * FROM service_beat").fetchone())
    assert row["error"] == "RuntimeError" and row["finished_at"] is not None
    report = world.run()
    assert "last tick failed (RuntimeError)" in by_name(report)["ticks"].detail
    assert "secret-looking" not in " ".join(world.texts())


def test_a_tick_that_hangs_is_reported_only_after_its_own_limit(world):
    world.store.beat_start(world.tenant.slug, "tick", WED)   # started, never ended: running, or the process died
    with world.store.lock():                                 # a live process holds the tick lock: it is only slow
        world.at(WED + 30 * MIN)
        assert statuses(world.run())["ticks"] == "ok"
        world.at(WED + 32 * MIN)
        assert "running or dead for 1920 s" in by_name(world.run())["ticks"].detail


def test_a_tick_whose_process_died_is_caught_by_the_two_minute_rule(world):
    """A kill mid-tick leaves `finished_at` empty. The kernel drops the lock with the process, so the watchdog does not
    wait out the 31 minutes that a slow-but-alive tick is allowed."""
    with world.store.lock():
        pass                                                 # the lock file exists, and nobody holds it
    world.store.beat_start(world.tenant.slug, "tick", WED)
    world.at(WED + timedelta(seconds=120))
    assert statuses(world.run())["ticks"] == "ok" and world.io.calls == []
    world.at(WED + timedelta(seconds=121))
    report = world.run()
    assert "died mid-tick" in by_name(report)["ticks"].detail
    [message] = world.io.sent
    assert 'Проверка "tick планировщика" не проходит' in message["text"]


def test_a_tick_beat_without_a_lock_file_falls_back_to_the_slow_limit(world):
    """If the watchdog cannot tell whether the lock is held (no lock file, no permission), it does not guess dead."""
    world.store.beat_start(world.tenant.slug, "tick", WED)
    lock = world.store.path.with_suffix(world.store.path.suffix + ".lock")
    lock.unlink()
    world.at(WED + 30 * MIN)
    assert statuses(world.run())["ticks"] == "ok"
    world.at(WED + 32 * MIN)
    assert "running or dead for 1920 s" in by_name(world.run())["ticks"].detail


def test_a_heartbeat_from_the_future_does_not_hide_a_dead_tick(world):
    world.beat(WED + 10 * MIN)
    assert "in the future" in by_name(world.run())["ticks"].detail


def test_the_real_tick_writes_its_heartbeat_and_survives_a_missing_table(world):
    world.beat(WED)
    row = dict(world.store.db.execute("SELECT * FROM service_beat").fetchone())
    assert (row["tenant_slug"], row["service"], row["error"]) == (world.tenant.slug, "tick", None)
    assert row["started_at"] == row["finished_at"] == WED.isoformat()
    world.store.db.execute("DROP TABLE service_beat")  # a diagnostic must never stop a publish tick
    assert world.beat() is None


# --- a due slot that did not go out ------------------------------------------------------------------------------

FAKE_TOKEN = "1234567890:" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345678"                 # the shape of a bot token, invented
SEND = f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage"


@pytest.fixture
def live(world, monkeypatch):
    """The demo channel publishes to Telegram for real (respx answers), and its token is set."""
    channel = world.tenant.channels[0]
    channel.publisher, channel.secret_ref = "telegram", "LIVE_TOKEN"
    monkeypatch.setenv("LIVE_TOKEN", FAKE_TOKEN)
    world.store.register(world.tenant)
    return world


def plan(world, at: datetime = WED, name: str = "slot-a") -> Slot:
    slot = Slot(id=name, tenant_slug=world.tenant.slug, at=at, kind="post", channel_ids=[world.tenant.channels[0].id], caption=name)
    world.store.add_slot(slot)
    return slot


def stamped(world, act):
    """`event_log` takes the real clock. The rows `act` writes get the time of the test."""
    last = world.store.db.execute("SELECT coalesce(max(rowid),0) FROM event_log").fetchone()[0]
    result = act()
    with world.store.db:
        world.store.db.execute("UPDATE event_log SET at=? WHERE rowid>?", (utc_text(world.clock.now), last))
    return result


def minute(world, at: datetime) -> health.CheckResult:
    """One tick and one watchdog run at `at`."""
    world.at(at)
    stamped(world, lambda: scheduler.tick(world.store, world.tenant, clock=world.clock, client=world.client))
    return by_name(world.run())["slots"]


def test_a_tick_without_the_token_alarms_at_once_and_recovers_when_the_post_leaves(live, monkeypatch, respx_mock):
    slot, channel = plan(live), live.tenant.channels[0].id
    monkeypatch.delenv("LIVE_TOKEN")
    assert minute(live, WED).status is Status.FAIL
    for n in range(1, 4):
        assert minute(live, WED + n * MIN).status is Status.FAIL
    [message] = live.io.sent                                          # four failed runs, one message
    assert all(part in message["text"] for part in (slot.id, channel, "LIVE_TOKEN", "2026-11-04 10:00 UTC", "docs/runbook-guard.md"))
    monkeypatch.setenv("LIVE_TOKEN", FAKE_TOKEN)
    respx_mock.post(SEND).respond(200, json={"ok": True, "result": {"message_id": 1}})
    assert minute(live, WED + 4 * MIN).status is Status.OK
    assert len(live.io.sent) == 2 and "новых сбоев нет" in live.texts()[1]
    assert FAKE_TOKEN not in " ".join(live.texts())


def test_a_post_the_publisher_cannot_take_alarms_with_its_reason_and_nothing_is_sent(live, respx_mock):
    send = respx_mock.post(SEND).respond(200, json={"ok": True, "result": {"message_id": 1}})
    slot = Slot(id="slot-a", tenant_slug=live.tenant.slug, at=WED, kind="post", channel_ids=[live.tenant.channels[0].id],
                caption="x" * 16385)
    live.store.add_slot(slot)
    result = minute(live, WED)
    assert result.status is Status.FAIL and "slot-a" in result.detail and "Telegram text is over 16384 characters" in result.detail
    assert live.store.deliveries(slot.tenant_slug) == [] and send.call_count == 0


def test_a_policy_block_of_a_due_slot_alarms_with_its_reason_and_a_future_slot_does_not(live):
    live.tenant.approval.mode = "manual"
    plan(live, WED + MIN)
    assert minute(live, WED).status is Status.OK
    result = minute(live, WED + MIN)
    assert result.status is Status.FAIL and "slot-a" in result.detail and "approv" in result.detail
    live.store.cancel(live.tenant.slug, "slot-a")                     # a person decided: nothing is left to report
    assert minute(live, WED + 2 * MIN).status is Status.OK


def test_a_refused_post_alarms_without_the_token_and_ages_out(live, respx_mock):
    plan(live)
    respx_mock.post(SEND).respond(400, json={"ok": False, "error_code": 400, "description": f"Bad Request: chat {FAKE_TOKEN}"})
    result = minute(live, WED)
    assert result.status is Status.FAIL and "failed, provider HTTP 400: Bad Request: chat ***" in result.detail
    assert FAKE_TOKEN not in " ".join(live.texts()) + " ".join(live.run().lines())
    assert minute(live, WED + health.SLOT_ALARM).status is Status.FAIL
    assert minute(live, WED + health.SLOT_ALARM + MIN).status is Status.OK
    assert len(live.io.sent) == 2


def test_an_unknown_post_alarms_until_a_person_closes_it_and_a_reconciliation_does_not_renew_it(live, respx_mock):
    plan(live)
    respx_mock.post(SEND).mock(side_effect=httpx.ReadTimeout("lost"))
    minute(live, WED)
    assert "unknown, transport ReadTimeout" in minute(live, WED + MIN).detail
    assert minute(live, WED + health.SLOT_ALARM + MIN).status is Status.OK
    plan(live, WED + health.SLOT_ALARM + 2 * MIN, "slot-b")
    assert "slot-b" in minute(live, WED + health.SLOT_ALARM + 2 * MIN).detail
    stamped(live, lambda: live.store.resolve_unknown(live.tenant.slug, "slot-b", live.tenant.channels[0].id, published=False,
                                                     message_ids=[], reason="not in the channel"))
    assert minute(live, WED + health.SLOT_ALARM + 3 * MIN).status is Status.OK


def test_characterisation_a_killed_send_ends_unknown_with_an_alarm_and_is_never_repeated(live):
    slot = plan(live)
    live.store.begin_delivery(slot, slot.channel_ids[0], at=WED)      # the fence is written, then the process is gone
    result = minute(live, WED + MIN)                                  # respx has no route: a send here would fail the test
    assert live.store.deliveries(slot.tenant_slug)[0].state == State.UNKNOWN
    assert result.status is Status.FAIL and "slot-a" in result.detail and "unknown, " in result.detail
    assert "slot-a" in live.texts()[0]


def test_a_missed_slot_alarms_once_and_ages_out(live):
    plan(live)
    late = WED + timedelta(minutes=live.tenant.schedule.max_lateness_minutes + 1)
    result = minute(live, late)
    assert result.status is Status.FAIL and "slot-a" in result.detail and "missed, no tick tried" in result.detail
    assert minute(live, late + MIN).status is Status.FAIL and len(live.io.sent) == 1
    assert minute(live, late + health.SLOT_ALARM + MIN).status is Status.OK


def test_a_second_failing_slot_during_an_open_incident_gets_its_own_message(live, monkeypatch):
    monkeypatch.delenv("LIVE_TOKEN")
    plan(live)
    plan(live, WED + 5 * MIN, "slot-b")
    minute(live, WED)
    minute(live, WED + 5 * MIN)
    minute(live, WED + 6 * MIN)
    assert len(live.io.sent) == 2
    assert "slot-b" not in live.texts()[0] and "slot-b" in live.texts()[1] and "slot-a" in live.texts()[1]


@pytest.mark.parametrize("owner", ["legacy", "dry"])
@pytest.mark.parametrize("outcome", ["blocked", "missed", "failed", "unknown"])
def test_a_channel_the_factory_does_not_answer_for_never_alarms(live, owner, outcome):
    slot, channel = plan(live), live.tenant.channels[0]

    def fail():
        if outcome == "blocked":
            live.store.event(live.tenant.slug, "publish_blocked", slot_id=slot.id, details={"channel_id": channel.id, "error": "cap"})
        elif outcome == "missed":
            live.store.miss(slot)
        else:
            live.store.checkpoint(live.store.begin_delivery(slot, channel.id, at=WED), Result(state=State(outcome), error="refused"))
    stamped(live, fail)
    assert by_name(live.run())["slots"].status is Status.FAIL         # the same rows do alarm for the factory's own channel
    with live.store.db:
        if owner == "dry":
            live.store.db.execute("UPDATE channel SET config=json_set(config,'$.publisher','dry')")
        else:
            live.store.db.execute("UPDATE channel SET active_publisher='legacy_yourhelp'")
    assert by_name(live.run())["slots"].status is Status.OK


def test_an_imported_legacy_receipt_never_alarms(live):
    slot = plan(live)
    delivery = live.store.begin_delivery(slot, slot.channel_ids[0], at=WED)
    with live.store.db:                                               # an import writes the row and no event
        live.store.db.execute("UPDATE delivery SET state='unknown',delivery_key='!legacy:x' WHERE id=?", (delivery.id,))
    assert by_name(live.run())["slots"].status is Status.OK


def test_slots_outside_the_tgcamp_handoff_window_never_alarm(tmp_path, tenant, client, respx_mock):
    channel = tenant.channels[0]
    tenant.slug, channel.id, channel.publisher = "yourhelp", "yourhelp-tgcamp", "telegram"
    world = build(tmp_path, tenant, client, respx_mock)
    for n, name in enumerate(("before", "next", "excluded", "after")):
        plan(world, WED + n * MIN, name)
    with world.store.db:
        world.store.db.execute("INSERT INTO publisher_handoff VALUES('yourhelp',?,'next',?)", (channel.id, utc_text(WED + MIN)))
        world.store.db.execute("INSERT INTO publisher_handoff_excluded VALUES('yourhelp','excluded',?)", (channel.id,))
    world.at(WED + 5 * MIN)
    for name in ("before", "next", "excluded", "after"):
        stamped(world, lambda: world.store.event("yourhelp", "preflight_failed", slot_id=name,
                                                 details={"channel_id": channel.id, "error": "no token"}))
    result = by_name(world.run())["slots"]
    assert set(result.subjects) == {f"yourhelp/{name}/{channel.id}" for name in ("next", "after")}
    world.store.db.close()


def test_a_shabbat_hold_never_alarms_even_when_the_slot_ends_missed(live):
    w = live.window()
    slot = plan(live, w.start + MIN)
    assert minute(live, w.start + MIN).status is Status.OK
    held = live.store.db.execute("SELECT details FROM event_log WHERE event='publish_blocked'").fetchone()[0]
    assert "shabbat_window" in held
    for at in (slot.at + timedelta(minutes=live.tenant.schedule.max_lateness_minutes + 1), w.end + MIN):
        assert minute(live, at).status is Status.OK
    assert live.store.get_slot(slot.tenant_slug, slot.id).missed
    plan(live, SATURDAY_NOON, "slot-b")                               # no tick ran in the window at all
    assert minute(live, w.end + 2 * MIN).status is Status.OK
    assert live.store.get_slot(slot.tenant_slug, "slot-b").missed
    assert not any("отправка постов" in text for text in live.texts())


@pytest.mark.parametrize("error,status", [("shabbat_window", Status.OK), ("shabbat_deadline", Status.OK),
                                          ("blackout: sunset_shabbat", Status.OK), ("blackout: weekly", Status.FAIL),
                                          ("shabbat_unknown, shabbat_error:error_internal", Status.FAIL)])
@pytest.mark.parametrize("missed", [False, True])
def test_characterisation_only_a_real_shabbat_hold_is_silent_before_the_send_begins(live, error, status, missed):
    slot = plan(live)
    stamped(live, lambda: live.store.event(slot.tenant_slug, "publish_blocked", slot_id=slot.id,
                                           details={"channel_id": slot.channel_ids[0], "error": error}))
    if missed:
        stamped(live, lambda: live.store.miss(slot))
    assert by_name(live.run())["slots"].status is status


def begun(live, slot, state, error):
    """A delivery that began at the slot time and stands in `state`, with the records the tick makes of it."""
    channel = slot.channel_ids[0]
    delivery = live.store.begin_delivery(slot, channel, at=WED)
    if state is State.DEFERRED:
        live.store.event(slot.tenant_slug, "publish_blocked", slot_id=slot.id, delivery_id=delivery.id,
                         details={"channel_id": channel, "error": error})
        live.store.defer(delivery, at=WED, error=error)
    else:
        live.store.checkpoint(delivery, Result(state=state, error=error))


@pytest.mark.parametrize("error", ["shabbat_window", "shabbat_deadline", "blackout: sunset_shabbat"])
@pytest.mark.parametrize("state,outcome", [(State.FAILED, "failed"), (State.DEFERRED, "missed")])
def test_shabbat_does_not_excuse_the_loss_of_a_send_that_began(live, state, outcome, error):
    slot = plan(live)
    stamped(live, lambda: begun(live, slot, state, error))
    if state is State.DEFERRED:
        stamped(live, lambda: live.store.miss(slot))
    result = by_name(live.run())["slots"]
    assert result.status is Status.FAIL and f"{outcome}, {error}" in result.detail


@pytest.mark.parametrize("state,status", [(State.DEFERRED, Status.OK), (State.UNKNOWN, Status.FAIL)])
def test_characterisation_a_begun_send_that_shabbat_holds_is_silent_and_an_uncertain_one_is_not(live, state, status):
    slot = plan(live)
    stamped(live, lambda: begun(live, slot, state, "shabbat_window"))
    assert by_name(live.run())["slots"].status is status


def test_a_post_the_window_stopped_during_the_download_is_reported_when_it_is_lost(live, respx_mock, monkeypatch):
    w, address = live.window(), "93.184.215.14"
    monkeypatch.setattr("content_factory.publishers.base.socket.getaddrinfo",
                        lambda host, port, **kwargs: [(2, 1, 6, "", (address, port))])
    photo = Asset(tenant_slug=live.tenant.slug, source="https://media.test/a.jpg", kind="photo")
    live.store.add_asset(photo)
    slot = Slot(id="slot-a", tenant_slug=live.tenant.slug, at=w.start - 40 * MIN, kind="post", media_ids=[photo.id],
                channel_ids=[live.tenant.channels[0].id], caption="slot-a")
    live.store.add_slot(slot)
    send = respx_mock.post(SEND.replace("sendMessage", "sendPhoto")).respond(
        400, json={"ok": False, "error_code": 400, "description": "Bad Request: failed to get HTTP URL content"})

    def download(request):
        live.at(w.start + MIN)
        return httpx.Response(200, content=b"x")
    file = respx_mock.get(host=address).mock(side_effect=download)
    result = minute(live, slot.at)
    [delivery] = live.store.deliveries(slot.tenant_slug)
    assert delivery.state == State.DEFERRED and result.status is Status.OK  # it waits, nothing is lost yet
    late = slot.at + timedelta(minutes=live.tenant.schedule.max_lateness_minutes + 1)
    assert w.start + MIN < late < w.end
    result = minute(live, late)
    assert live.store.get_slot(slot.tenant_slug, slot.id).missed
    assert result.status is Status.FAIL and "slot-a" in result.detail and "missed, " in result.detail
    assert live.io.sent == []                                         # the message itself waits for the end of the window
    minute(live, w.end + MIN)
    assert any("slot-a" in text for text in live.texts())
    assert send.call_count == file.call_count == 1


def test_a_stored_reason_with_a_media_url_is_shown_without_it(live):
    slot = plan(live)
    stamped(live, lambda: begun(live, slot, State.FAILED, "provider HTTP 400: Bad Request: https://media.test/a.jpg?key=hidden"))
    result = by_name(live.run())["slots"]
    assert result.status is Status.FAIL and "provider HTTP 400: Bad Request: ***" in result.detail
    assert "media.test" not in " ".join([result.detail, *live.texts()])


def test_a_reason_older_than_the_deferral_or_the_new_slot_time_is_not_reported(live):
    slot = plan(live)
    channel = slot.channel_ids[0]
    stamped(live, lambda: live.store.event(slot.tenant_slug, "preflight_failed", slot_id=slot.id,
                                           details={"channel_id": channel, "error": "no token"}))
    live.at(WED + MIN)
    assert by_name(live.run())["slots"].status is Status.FAIL
    live.store.revise(slot.tenant_slug, slot.id, caption=None, at=WED + 5 * MIN)
    live.at(WED + 5 * MIN)                                            # due again, and no tick has looked at it yet
    assert by_name(live.run())["slots"].status is Status.OK
    stamped(live, lambda: live.store.event(slot.tenant_slug, "preflight_failed", slot_id=slot.id,
                                           details={"channel_id": channel, "error": "no token"}))
    live.at(WED + 6 * MIN)                                            # the token is back, and Telegram asks to wait
    live.store.defer(live.store.begin_delivery(live.store.get_slot(slot.tenant_slug, slot.id), channel, at=live.clock.now),
                     at=WED + 7 * MIN, error="provider rate limit")
    assert by_name(live.run())["slots"].status is Status.OK


def test_a_due_slot_that_waits_for_its_postiz_draft_alarms(live):
    slot = plan(live)
    with live.store.db:
        live.store.db.execute("INSERT INTO postiz_draft(tenant_slug,slot_id,channel_id,publish_date) VALUES(?,?,?,?)",
                              (slot.tenant_slug, slot.id, slot.channel_ids[0], utc_text(WED)))
    assert by_name(live.run())["slots"].status is Status.OK           # the tick has not met it yet
    live.store.log_postiz_draft_fence(slot.tenant_slug, slot.id, slot.channel_ids[0], "waits")
    assert "Postiz draft" in by_name(live.run())["slots"].detail


def test_a_long_list_of_slots_is_cut_and_counted(live, monkeypatch):
    monkeypatch.delenv("LIVE_TOKEN")
    for n in range(health.SLOTS_SHOWN + 2):
        plan(live, WED, f"slot-{n:02}")
    result = minute(live, WED)
    assert result.detail.endswith("and 2 more") and len(result.subjects) == health.SLOTS_SHOWN + 2


# --- the guard API probe -----------------------------------------------------------------------------------------

def forged(status: int, body: dict, sign=True):
    def mutate(request, response):
        nonce = request.headers["x-cf-nonce"]
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        headers = {"content-type": "application/json"}
        if sign:
            headers["X-CF-Response-Signature"] = sign_response(SECRET, nonce=nonce, status=status, body=raw)
        return httpx.Response(status, content=raw, headers=headers)
    return mutate


@pytest.mark.parametrize("how,expected", [
    ("down", "unreachable (ConnectError)"),
    ("secret", "answers 401"),
    ("unsigned", "is not signed with our secret"),
    ("allow", "ALLOWED the probe"),
    ("other_deny", "not the probe deny"),
    ("not_json", "not JSON"),
])
def test_each_way_the_policy_api_can_be_wrong_is_a_failure_with_its_own_words(world, how, expected):
    world.beat()
    cfg = world.cfg
    if how == "down":
        world.policy_down = True
    elif how == "secret":
        cfg = replace(cfg, policy_secret="z" * 40)
    elif how == "unsigned":
        world.mutate = lambda request, response: httpx.Response(response.status_code, content=response.content)
    elif how == "allow":
        world.mutate = forged(200, {"allow": True, "code": "ok", "reasons": []})
    elif how == "other_deny":
        world.mutate = forged(403, {"allow": False, "code": "denied", "reasons": ["unknown_org"]})
    else:
        def not_json(request, response):
            raw = b"<html>"
            return httpx.Response(403, content=raw, headers={"X-CF-Response-Signature": sign_response(
                SECRET, nonce=request.headers["x-cf-nonce"], status=403, body=raw)})
        world.mutate = not_json
    result = by_name(world.run(cfg))["guard_api"]
    assert result.status is Status.FAIL and expected in result.detail


def test_a_policy_api_with_a_broken_database_is_a_503_failure(world):
    world.beat()
    world.store.db.execute("DROP TABLE policy_nonce")
    result = by_name(world.run())["guard_api"]
    assert result.status is Status.FAIL and "503" in result.detail


# --- the factory database ----------------------------------------------------------------------------------------

def test_a_lost_factory_database_still_alerts_because_the_watchdog_keeps_its_own(world):
    world.beat()
    assert world.run().ok
    for suffix in ("", "-wal", "-shm"):
        Path(str(world.store.path) + suffix).unlink(missing_ok=True)
    world.policy_down = True
    report = world.run()
    assert statuses(report)["db"] == "fail" and statuses(report)["ticks"] == "skipped"
    assert any('Проверка "база фабрики" не проходит' in t for t in world.texts())
    assert not any("tick планировщика" in t for t in world.texts())  # one root cause, one alert


def test_a_corrupt_factory_database_is_a_crashed_check_which_is_a_failure(world):
    world.store.db.close()
    world.store.path.write_bytes(b"this is not a sqlite file" * 500)
    for suffix in ("-wal", "-shm"):
        Path(str(world.store.path) + suffix).unlink(missing_ok=True)
    result = by_name(world.run())["db"]
    assert result.status is Status.FAIL and "DatabaseError" in result.detail
    assert any('"база фабрики"' in t for t in world.texts())


def test_an_unmigrated_factory_database_names_the_fix(world):
    world.beat()
    world.store.db.execute("DROP TABLE guard_event")
    assert "run `cf db migrate`: guard_event" in by_name(world.run())["db"].detail


def test_a_table_the_admit_path_reads_is_checked_because_the_probe_answers_before_it(world):
    """The probe is a 403 before `decide()`; a real admit on this database would be a 503. The db check must see it."""
    world.beat()
    world.store.db.execute("DROP TABLE postiz_post")
    assert world.admit().status_code == 503
    report = world.run()
    assert statuses(report)["guard_api"] == "ok"             # the probe alone cannot see it ...
    assert "run `cf db migrate`: postiz_post" in by_name(report)["db"].detail and not report.ok   # ... the db check does
    assert any('"база фабрики"' in t for t in world.texts())


def test_a_migration_the_code_ships_but_the_database_lacks_is_a_failure(world):
    world.beat()
    world.store.db.execute("DELETE FROM schema_migrations WHERE version=11")
    world.store.db.commit()
    detail = by_name(world.run())["db"].detail
    assert "migrations not applied, run `cf db migrate`: 011_health.sql" in detail


# --- one incident, one message ----------------------------------------------------------------------------------

def test_an_incident_sends_one_message_and_one_recovery_and_a_new_incident_sends_again(world):
    world.beat()
    world.policy_down = True
    for minute in range(3):
        world.at(WED + minute * MIN)
        world.beat()
        world.run()
    assert len(world.io.sent) == 1
    world.policy_down = False
    world.at(WED + 3 * MIN)
    world.beat()
    report = world.run()
    assert report.ok and len(world.io.sent) == 2
    assert 'снова в порядке. Проверка "policy API для guard" проходит с 10:03 UTC, сбой длился 3 мин' in world.texts()[1]
    world.run()
    assert len(world.io.sent) == 2
    world.policy_down = True
    world.at(WED + 4 * MIN)
    world.beat()
    world.run()
    assert len(world.io.sent) == 3
    assert [r["dedupe_key"].rsplit(":", 1)[-1] for r in world.outbox()] == ["down", "up", "down"]


def test_a_flapping_blip_that_never_opened_an_incident_sends_no_recovery(world):
    world.postiz_down = True            # postiz opens an incident only after 3 failed runs in a row
    world.beat()
    world.run()
    world.postiz_down = False
    world.beat()
    assert world.run().ok and world.io.calls == []


def test_postiz_is_debounced_and_is_the_only_check_that_is(world):
    world.postiz_down = True
    for minute in range(2):
        world.at(WED + minute * MIN)
        world.beat()
        report = world.run()
        assert by_name(report)["postiz"].status is Status.FAIL and world.io.calls == []
    world.at(WED + 2 * MIN)
    world.beat()
    world.run()
    [message] = world.io.sent
    assert 'Проверка "доступ к Postiz" не проходит' in message["text"]


# --- the Shabbat window (CF-7, CF-9) ----------------------------------------------------------------------------

def test_dead_factory_alert_waits_for_window_end(world):
    """CF-7. The checks run in the window; the alert is held by the outbox and leaves once, after the window."""
    w = world.window()
    world.beat(w.start - 10 * MIN)                   # the factory died before the window opened
    world.policy_down = True
    world.at(w.start + MIN)
    inside = world.run()
    assert {n for n, c in by_name(inside).items() if c.status is Status.FAIL} == {"ticks", "guard_api"}
    assert by_name(inside)["db"].status is Status.OK                 # the local checks ran in the window
    assert by_name(inside)["postiz"].status is Status.SKIPPED        # an outgoing call to Postiz did not
    assert world.postiz_calls == 0 and world.io.calls == []
    held = world.outbox()
    assert [r["state"] for r in held] == ["held", "held"] and {r["not_before"] for r in held} == {
        w.end.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    world.at(w.end - MIN)
    world.run()
    assert world.io.calls == [] and len(world.outbox()) == 2         # no duplicate, nothing sent one minute early
    world.at(w.end + MIN)
    world.run()
    [message] = world.io.sent                                        # ONE message, both alerts, in arrival order
    assert message["chat_id"] == CHAT
    assert "policy API для guard" in message["text"] and "tick планировщика" in message["text"]
    assert {r["state"] for r in world.outbox()} == {"sent"}


def test_guard_alert_waits_for_window_end(world):
    """CF-9. Denials made inside the window are reported in one digest after it."""
    w = world.window()
    world.beat()
    assert world.run().ok                                            # first run sets the cursor: history is not news
    world.at(w.start + MIN)
    world.beat()
    for post in ("ghost-1", "ghost-2", "ghost-3"):
        assert world.admit(post).status_code == 403
    inside = world.run()
    assert inside.queued and world.io.calls == []
    [row] = world.outbox()
    assert row["state"] == "held" and row["kind"] == "alert" and row["dedupe_key"].startswith("health:guard:")
    world.at(w.end - MIN)
    world.beat()
    world.run()
    assert world.io.calls == []
    world.at(w.end + MIN)
    world.beat()
    world.run()
    [message] = world.io.sent
    assert "Отказы guard Postiz, всего 3" in message["text"] and "unknown_post (3)" in message["text"]
    assert ORG in message["text"] and "/cf/journal?tab=guard" in message["text"]
    world.beat()
    world.run()
    assert len(world.io.sent) == 1                                   # the cursor moved on: no second digest


def test_guard_denials_are_digested_at_most_once_per_gap_and_never_lost(world):
    world.beat()
    world.run()
    world.admit("g1")
    world.at(WED + MIN)
    world.beat()
    world.run()
    assert len(world.io.sent) == 1 and "всего 1" in world.texts()[0]
    world.admit("g2")
    world.admit("g3")
    world.at(WED + 5 * MIN)
    world.beat()
    world.run()
    assert len(world.io.sent) == 1                                   # inside the 15 minute gap: they wait behind the cursor
    world.at(WED + 20 * MIN)
    world.beat()
    world.run()
    assert len(world.io.sent) == 2 and "всего 2" in world.texts()[1]
    assert world.run().facts["guard_denials_24h"] == 3


def test_a_shabbat_check_that_fails_holds_the_alert_and_skips_the_outgoing_probe(world, monkeypatch):
    monkeypatch.setattr(shabbat, "check", lambda *a, **k: shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, "boom"))
    world.beat()
    world.policy_down = True
    report = world.run()
    assert "Shabbat check failed (error_internal)" in by_name(report)["postiz"].detail and world.postiz_calls == 0
    assert world.io.calls == [] and [r["state"] for r in world.outbox()] == ["held"]
    monkeypatch.undo()
    world.at(WED + MIN)
    world.beat()
    world.run()
    assert len(world.io.sent) == 1


# --- a lost alert -----------------------------------------------------------------------------------------------

def test_an_alert_telegram_lost_is_queued_again_as_a_new_message_a_bounded_number_of_times(world):
    cfg = replace(world.cfg, alert_retries=1, alert_retry_gap=2 * MIN)
    world.io.failures = [Uncertain("reset"), Uncertain("reset"), Uncertain("reset")]
    world.policy_down = True
    for minute in range(0, 9):
        world.at(WED + minute * MIN)
        world.beat()
        world.run(cfg)
    attempts = [c for c in world.io.calls if c[0] == "send_message"]
    assert len(attempts) == 2                                        # the alert and one retry, then it stops
    assert [r["state"] for r in world.outbox()] == ["unknown", "unknown"]
    assert [r["dedupe_key"].rsplit(":", 1)[-1] for r in world.outbox()] == ["down", "r1"]


def test_a_retry_that_gets_through_ends_the_retrying(world):
    cfg = replace(world.cfg, alert_retry_gap=2 * MIN)
    world.io.failures = [Uncertain("reset")]
    world.policy_down = True
    for minute in range(0, 8):
        world.at(WED + minute * MIN)
        world.beat()
        world.run(cfg)
    assert len(world.io.sent) == 1 and [r["state"] for r in world.outbox()] == ["unknown", "sent"]


def test_a_refused_alert_is_queued_again_without_a_warning_and_a_lost_one_with_it(world):
    cfg = replace(world.cfg, alert_retry_gap=2 * MIN)
    world.io.failures = [Rejected("chat not found"), Uncertain("reset")]
    world.policy_down = True
    for minute in range(0, 8):
        world.at(WED + minute * MIN)
        world.beat()
        world.run(cfg)
    rows = world.outbox()
    assert [r["state"] for r in rows] == ["failed", "unknown", "sent"]
    assert not rows[0]["text"].startswith(health.RESENT)
    assert not rows[1]["text"].startswith(health.RESENT)     # the predecessor was refused: nothing could have arrived
    assert rows[2]["text"].startswith(health.RESENT)         # the predecessor was `unknown`: this may be a duplicate


# --- the alert path itself --------------------------------------------------------------------------------------

def test_an_undelivered_message_makes_the_run_not_ok_even_when_every_check_passes(world):
    world.beat()
    world.policy_down = True
    world.io.failures = [Uncertain("reset"), Uncertain("reset")]
    assert not world.run().ok                                        # the factory is down, and so is the alert
    world.policy_down = False
    world.at(WED + MIN)
    world.beat()
    report = world.run()                                             # everything passes; the recovery message is lost
    assert all(c.status is Status.OK for c in report.checks)
    assert report.delivery.unknown == 1 and not report.ok
    assert "ALERT NOT DELIVERED failed=0 unknown=1" in report.lines()
    world.at(WED + 2 * MIN)
    world.beat()
    assert world.run().ok                                            # nothing new went wrong: the next run is clean


def test_a_crashing_guard_digest_does_not_silence_the_alerts(world, monkeypatch):
    world.beat()
    assert world.run().ok

    def broken(self, main):
        raise ValueError("a row the digest cannot read")
    monkeypatch.setattr(health._Alerts, "guard_digest", broken)
    world.policy_down = True
    world.at(WED + MIN)
    report = world.run()
    assert report.alert_error is None and len(world.io.sent) == 1    # the down alert still left


def test_the_postiz_probe_asks_the_clock_again_right_before_it_goes_out(world):
    """The policy probe runs first and can take its whole timeout: the run may cross the start of the window."""
    w = world.window()
    world.at(w.start - MIN)

    def cross_the_start(request, response):
        world.at(w.start + MIN)
        return response
    world.mutate = cross_the_start
    report = world.run()
    assert by_name(report)["postiz"].status is Status.SKIPPED and world.postiz_calls == 0

def test_a_broken_alert_path_is_reported_in_the_exit_state_not_swallowed(world, tmp_path):
    (tmp_path / "afile").write_text("x")
    cfg = replace(world.cfg, state_db=tmp_path / "afile" / "health.sqlite3")
    world.policy_down = True
    report = world.run(cfg)
    assert not report.ok and report.alert_error and by_name(report)["guard_api"].status is Status.FAIL
    assert any(line.startswith("ALERT PATH BROKEN") for line in report.lines())


def test_two_overlapping_runs_do_not_both_record(world):
    world.beat()
    with Store(world.cfg.state_db) as other:
        other.migrate()
        with other.lock():
            with pytest.raises(LockedError):
                world.run()


# --- configuration is checked at start ---------------------------------------------------------------------------

def test_config_refuses_what_would_silently_not_watch(world, tmp_path):
    cfg = world.cfg
    with pytest.raises(ValueError, match="must not live in the factory database"):
        replace(cfg, state_db=cfg.factory_db)
    with pytest.raises(ValueError, match="NAME of an environment variable"):
        replace(cfg, alert_token_ref="123:ABC-actual-token")
    with pytest.raises(ValueError, match="CF_POLICY_URL"):
        replace(cfg, policy_url=None)
    with pytest.raises(ValueError, match="at least 32 bytes"):
        replace(cfg, policy_secret="short")
    with pytest.raises(ValueError, match="nonzero integer"):
        replace(cfg, alert_chat_id=0)
    with pytest.raises(ValueError, match="at least one tenant"):
        replace(cfg, tenants=())
    assert "k" * 10 not in repr(cfg)                                  # the secret is not in a log line


def test_config_from_env(world, tmp_path):
    env = {"CF_ALERT_BOT_ID": BOT, "CF_ALERT_BOT_TOKEN_REF": TOKEN_REF, "CF_ALERT_CHAT_ID": "4242",
           "CF_POLICY_URL": POLICY, "CF_POLICY_HMAC_SECRET": SECRET, "CF_POSTIZ_URL": "http://postiz.test"}
    cfg = HealthConfig.from_env([world.tenant], factory_db=tmp_path / "f.sqlite3", env=env)
    assert cfg.state_db == tmp_path / "f.health.sqlite3" and cfg.postiz_url == "http://postiz.test"
    assert HealthConfig.from_env([world.tenant], factory_db=tmp_path / "f.sqlite3", env={
        **env, "CF_HEALTH_DB": str(tmp_path / "other.sqlite3")}).state_db == tmp_path / "other.sqlite3"
    for missing in ("CF_ALERT_BOT_ID", "CF_ALERT_BOT_TOKEN_REF", "CF_ALERT_CHAT_ID"):
        with pytest.raises(ValueError, match=missing):
            HealthConfig.from_env([world.tenant], factory_db=tmp_path / "f.sqlite3", env={
                k: v for k, v in env.items() if k != missing})
    with pytest.raises(ValueError, match="integer"):
        HealthConfig.from_env([world.tenant], factory_db=tmp_path / "f.sqlite3", env={**env, "CF_ALERT_CHAT_ID": "pavel"})


# --- the command-line entry --------------------------------------------------------------------------------------

def test_cf_health_run_wires_config_token_and_exit_code(tmp_path, respx_mock, monkeypatch, places_file):
    root = tmp_path / "tenants"
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", root / "demo")
    with (root / "demo" / "tenant.yaml").open("a") as handle:
        handle.write(f"postiz_org_id: {ORG}\npostiz_api_key_ref: POSTIZ_KEY\n")
    db = tmp_path / "db.sqlite3"
    demo = load_tenant(root / "demo")
    with Store(db) as store:
        store.migrate()
        store.register(demo)
        store.beat_start("demo", "tick", WED - 5 * timedelta(seconds=1))
        store.beat_end("demo", "tick", WED - 4 * timedelta(seconds=1))
    clock = Clock()
    monkeypatch.setattr(health, "_utcnow", clock)
    policy = TestClient(create_app(db_path=db, tenants=[demo], secret=SECRET, clock=clock, transport_clock=clock,
                                   keys=KEYS))
    state = {"down": False}

    def policy_handler(request):
        if state["down"]:
            raise httpx.ConnectError("refused", request=request)
        answer = policy.post(request.url.path, content=request.content, headers={
            k: v for k, v in request.headers.items() if k.lower().startswith("x-cf-")})
        return httpx.Response(answer.status_code, content=answer.content, headers={
            k: v for k, v in answer.headers.items() if k.lower() in ("content-type", "x-cf-response-signature")})
    respx_mock.route(host="policy.test").mock(side_effect=policy_handler)
    respx_mock.route(host="postiz.test").mock(return_value=httpx.Response(200))
    telegram = respx_mock.post("https://api.telegram.org/bot123:fake-token/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 77}}))
    for name, value in (("CF_ALERT_BOT_ID", BOT), ("CF_ALERT_BOT_TOKEN_REF", TOKEN_REF), ("CF_ALERT_CHAT_ID", "4242"),
                        ("CF_POLICY_URL", POLICY), ("CF_POLICY_HMAC_SECRET", SECRET), ("CF_POSTIZ_URL", POSTIZ)):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(TOKEN_REF, "123:fake-token")

    def cf(*args):
        return CliRunner().invoke(cli_app, ["--db", str(db), "--tenants-root", str(root), "health", *args])

    ok = cf("run")
    assert ok.exit_code == 0, ok.output
    assert "ok      guard_api" in ok.output and telegram.call_count == 0
    state["down"] = True
    clock.now = WED + MIN
    down = cf("run")
    assert down.exit_code == 1 and "fail    guard_api" in down.output and "queued 1 message(s)" in down.output
    [call] = telegram.calls
    sent = json.loads(call.request.content)
    assert sent["chat_id"] == 4242 and 'Проверка "policy API для guard"' in sent["text"]
    assert "123:fake-token" not in down.output
    status = cf("status")
    assert status.exit_code == 0 and "fail  guard_api" in status.output and "ok    db" in status.output
    dry = cf("run", "--dry")
    assert dry.exit_code == 1 and telegram.call_count == 1       # --dry checks and prints, queues and sends nothing
    monkeypatch.delenv(TOKEN_REF)
    refused = cf("run")
    assert refused.exit_code == 1 and TOKEN_REF in refused.output
    state["down"] = False
    assert cf("run", "--dry").exit_code == 0
    places_file.path.unlink()  # the one fault left: `cf health` still runs, and its exit code is the alarm
    lost = cf("run", "--dry")
    assert lost.exit_code == 1 and "fail    shabbat_baseline error_no_baseline" in lost.output
    assert cf("status").exit_code == 0


def test_the_places_file_is_checked_and_its_loss_is_told_when_the_gate_opens_again(world, places_file):
    world.beat()
    held = by_name(world.run())["shabbat_baseline"]
    assert held.status is Status.OK
    assert held.detail == f"kyiv sha256={shabbat.fingerprint([shabbat.KYIV])}"
    places_file.path.unlink()
    lost = world.run()
    check = by_name(lost)["shabbat_baseline"]
    assert check.status is Status.FAIL and check.detail.startswith("error_no_baseline: ") and not lost.ok
    assert world.io.calls == [], "the gate of the alert is the same check: nothing leaves"
    places_file.write(("kyiv", 50.4501, 30.5234, "Europe/Kyiv"))
    world.at(WED + MIN)
    assert by_name(world.run())["shabbat_baseline"].status is Status.OK
    assert any("места шабата платформы" in text for text in world.texts())


def test_cf_health_status_before_any_run(tmp_path, monkeypatch):
    root = tmp_path / "tenants"
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", root / "demo")
    for name, value in (("CF_ALERT_BOT_ID", BOT), ("CF_ALERT_BOT_TOKEN_REF", TOKEN_REF), ("CF_ALERT_CHAT_ID", "4242")):
        monkeypatch.setenv(name, value)
    result = CliRunner().invoke(cli_app, ["--db", str(tmp_path / "db.sqlite3"), "--tenants-root", str(root), "health", "status"])
    assert result.exit_code == 0 and "has not run" in result.output


# --- the stand: a real server that is really stopped ------------------------------------------------------------

def test_stopping_a_real_policy_server_gives_an_alert_within_two_minutes(world, respx_mock, tmp_path):
    """Not a stub: uvicorn serves the real policy app on a loopback port, the watchdog calls it over a socket, the
    server is stopped, and the next watchdog run alerts. Only Telegram is fake."""
    import uvicorn
    respx_mock.route(host="127.0.0.1").pass_through()
    server = uvicorn.Server(uvicorn.Config(
        create_app(db_path=world.store.path, tenants=[world.tenant], secret=SECRET, clock=world.clock,
                   transport_clock=world.clock, keys=KEYS),
        host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    cfg = replace(world.cfg, policy_url=f"http://127.0.0.1:{port}", probe_timeout_s=2)
    try:
        world.beat()
        assert world.run(cfg).ok and world.io.calls == []
        server.should_exit = True
        thread.join(10)
        assert not thread.is_alive()
        world.at(WED + MIN)
        world.beat()                                             # only factory-api died; the tick still runs
        report = world.run(cfg)
        assert by_name(report)["guard_api"].status is Status.FAIL
        [message] = world.io.sent
        assert 'Проверка "policy API для guard" не проходит' in message["text"]
    finally:
        server.should_exit = True
        thread.join(10)
