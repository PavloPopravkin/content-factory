"""Health watchdog: tells a person when the factory cannot answer the Postiz guard (PLAN-PLATFORM 7.5 item 6, T5.3).

The guard in the Postiz fork is fail-closed: when the factory is down, nothing is published, and nothing says so.
This module is the "something says so". It runs once a minute from outside the factory process (`cf health run`,
cron or a systemd timer) and checks seven things:

* `shabbat_baseline` the places file of the installation can be read; its names and sha256 are the detail. Without it
              every gate denies, the one of the alert outbox too, so the channel of this failure is the exit code;
* `db`        the factory database opens read-only and holds the tables the factory needs;
* `ticks`     every tenant's publish tick (`scheduler.tick`, table `service_beat`) started or ended in the last
              `max_tick_lag` (2 minutes, the plan's "silent for more than 2 minutes"), is not stuck, did not crash;
* `slots`     no due slot of a channel the factory owns is blocked, missed or ended without a confirmed post;
* `media`     only for `yourhelp-tgcamp` owned by the factory: the local files of its slots of the next 24 hours exist, can
              be read and fit the limits of the Telegram publisher, one by one and together;
* `guard_api` a fully signed probe of `POST /policy/admit` (`{"phase":"probe"}` under the `platform` key) is answered,
              signed back with the platform secret, and denied
              (an `allow` answer to the probe is a failure too: that would be a fail-open bug);
* `postiz`    the Postiz instance answers HTTP. Outside the Public API on purpose: `API_LIMIT` there is 30 an hour per
              organisation, one probe a minute would eat it.

and one thing it only reports: the guard's denials (CF-9), as a digest.

Rules that shape the file:

* The watchdog does not depend on what it watches. Its state and its outgoing messages live in its OWN SQLite file
  (`CF_HEALTH_DB`), so a broken factory database cannot also silence the alert about it. The factory database is only
  opened read-only.
* A message to a person goes through the one queue, `bot/outbox.py` (invariant I1). Its Shabbat gate holds the alert
  while the window is closed and sends it after (CF-7, CF-9); a gate that fails holds too. The checks themselves are
  local reads and run in the window. The one exception is the Postiz probe: an outgoing call to Postiz is forbidden in
  the window (automation-inventory section 3), so it is skipped there, never failed.
* Fail closed. A check that raises is a failed check. A check that cannot run because another one failed first
  (`ticks` when `db` is down) is `skipped` and keeps its old state; the root cause already has its alert.
* One incident, one message. A failing check queues a "down" message once (`dedupe_key` carries the moment the incident
  began), a "recovered" message when it passes again. A message that Telegram refused or lost is queued again as a NEW
  message (a notification is not a publication, a duplicate is harmless), at most `alert_retries` times; the retry of
  an `unknown` one says it may be a duplicate. A run whose messages did not arrive exits 1 (`HealthReport.undelivered`).
* Nothing here reads a secret into a message or a log. The shared secret and the bot token never leave their holders.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import quote

import httpx

from . import shabbat
from .api.policy import MIN_SECRET_BYTES, PLATFORM_KEY_ID, PROBE_ORG, SECRET_ENV, sign_request, sign_response
from .bot.dbutil import immediate, parse_stamp, stamp
from .bot.outbox import FlushReport, Outbox
from .bot.telegram_io import TelegramIO
from .config import ShabbatLocation, Tenant
from .models import SECRET_REF, ActivePublisher
from .redact import redact
from .storage import LockedError, Store, YOURHELP_TGCAMP, lock_is_held, migration_files, utc_text
from .yourhelp_handoff import media_problems

log = logging.getLogger(__name__)

TICK_SERVICE = "tick"  # same value as scheduler.BEAT_SERVICE; not imported to keep the watchdog off the scheduler
# The probe answers before `decide()` runs (no GuardEvent per minute), so the tables `decide()` and the tick need are
# checked here instead; a half-migrated or damaged database must not look healthy because the probe is cheap.
REQUIRED_TABLES = ("tenant", "channel", "slot", "slot_channel", "slot_asset", "slot_channel_content",
                   "slot_channel_asset", "asset", "delivery", "attempt", "attempt_op",
                   "postiz_post", "postiz_post_media", "policy_nonce", "guard_event", "guard_attempt", "guard_step",
                   "part", "approval", "approver", "publisher_bucket", "service_beat", "schema_migrations")
DIGEST_LIMIT = 500          # denials read per digest; the rest wait for the next one
DENIAL_WINDOW = timedelta(hours=24)
FUTURE_SKEW = timedelta(seconds=60)  # the policy API refuses calls that are further off than this, too
# Failed runs in a row before a check opens an incident. Everything that means "nothing publishes" opens at once (the
# plan wants the alert inside 2 minutes); a plain reachability probe of Postiz waits out a blip.
FAIL_AFTER = {"shabbat_baseline": 1, "db": 1, "ticks": 1, "slots": 1, "media": 1, "guard_api": 1, "postiz": 3}
MEDIA_AHEAD = timedelta(hours=24)  # time for a person to replace a file before its slot
SLOT_ALARM = timedelta(hours=3)    # a failed or missed slot never passes again by itself: reported this long, then it ages out
SLOTS_SHOWN = 10                   # slots named in one message, newest first
# The parts of a stored reason that mean "Shabbat holds it", from `shabbat.Verdict.reasons` and `planner`. A window that
# cannot be computed (`shabbat_unknown`) is a fault, not a hold.
SHABBAT_HOLD = ("shabbat_window", "shabbat_deadline", "blackout: sunset_shabbat")
# What a person reads. Russian on purpose: the reader is Pavel. Details after it are short English facts from the check.
LABEL = {"shabbat_baseline": "места шабата платформы", "db": "база фабрики", "ticks": "tick планировщика", "slots": "отправка постов по плану", "media": "файлы постов канала табора", "guard_api": "policy API для guard", "postiz": "доступ к Postiz"}
CONSEQUENCE = {
    "shabbat_baseline": "Пока файл мест не читается, фабрика ничего не публикует и не отправляет.",
    "db": "Пока база недоступна, guard Postiz отклоняет все посты.",
    "ticks": "Новые посты не уходят.",
    "slots": "Эти посты не вышли, или их выход не подтверждён.",
    "media": "Telegram не примет эти посты.",
    "guard_api": "Пока он не отвечает, guard Postiz отклоняет все посты.",
    "postiz": "Публикация через Postiz не пройдёт.",
}


RESENT = "Повтор, прошлое сообщение о сбое могло не дойти. "


class Status(StrEnum):
    OK = "ok"
    FAIL = "fail"
    SKIPPED = "skipped"  # not evaluated (Shabbat window, or the check it depends on failed); state is left as it was


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str = ""
    subjects: tuple[str, ...] = ()  # what fails, when one check covers many things: a new one is a new incident


@dataclass
class HealthReport:
    at: datetime
    checks: list[CheckResult]
    facts: dict[str, int] = field(default_factory=dict)  # numbers for /factory/health, not pass/fail
    queued: list[str] = field(default_factory=list)      # dedupe keys of the messages this run queued
    delivery: FlushReport | None = None
    alert_error: str | None = None                       # the alert path itself broke: nobody was told

    @property
    def failing(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status is Status.FAIL]

    @property
    def undelivered(self) -> int:
        """Messages that this run's flush could not deliver (refused, or sent with an unknown outcome)."""
        return 0 if self.delivery is None else self.delivery.failed + self.delivery.unknown

    @property
    def ok(self) -> bool:
        return not self.failing and self.alert_error is None and not self.undelivered

    def lines(self) -> list[str]:
        out = [f"{c.status.value:7} {c.name:9} {c.detail}".rstrip() for c in self.checks]
        out += [f"fact    {key} = {value}" for key, value in sorted(self.facts.items())]
        if self.alert_error:
            out.append(f"ALERT PATH BROKEN {self.alert_error}")
        if self.undelivered:
            out.append(f"ALERT NOT DELIVERED failed={self.delivery.failed} unknown={self.delivery.unknown}")
        return out


@dataclass(frozen=True)
class HealthConfig:
    factory_db: Path
    state_db: Path
    tenants: tuple[Tenant, ...]
    alert_bot_id: str
    alert_token_ref: str   # NAME of the env var that holds the bot token; the value is read only at send time
    alert_chat_id: int
    policy_url: str | None = None
    policy_secret: str | None = field(default=None, repr=False)
    postiz_url: str | None = None
    max_tick_lag: timedelta = timedelta(seconds=120)
    stuck_tick: timedelta = timedelta(minutes=31)  # over both timeouts of cf-yourhelp-tick.service
    probe_timeout_s: float = 5.0
    guard_digest_gap: timedelta = timedelta(minutes=15)
    alert_retries: int = 5
    alert_retry_gap: timedelta = timedelta(minutes=5)

    def __post_init__(self) -> None:
        if not self.tenants:
            raise ValueError("health needs at least one tenant to watch")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.alert_bot_id):
            raise ValueError("alert bot id must be letters, digits, _ or -")
        if not re.fullmatch(SECRET_REF, self.alert_token_ref):
            raise ValueError("alert bot token ref must be the NAME of an environment variable, e.g. CF_ALERT_BOT_TOKEN")
        if isinstance(self.alert_chat_id, bool) or not isinstance(self.alert_chat_id, int) or self.alert_chat_id == 0:
            raise ValueError("alert chat id must be a nonzero integer")
        if Path(self.state_db).resolve() == Path(self.factory_db).resolve():
            raise ValueError("the watchdog state must not live in the factory database it watches (set CF_HEALTH_DB)")
        for name, url in (("policy URL", self.policy_url), ("Postiz URL", self.postiz_url)):
            if url is not None and (httpx.URL(url).scheme not in ("http", "https") or not httpx.URL(url).host):
                raise ValueError(f"{name} must be an http(s) URL with a host")
        if self.uses_postiz:
            missing = [n for n, v in (("CF_POLICY_URL", self.policy_url), (SECRET_ENV, self.policy_secret),
                                      ("CF_POSTIZ_HEALTH_URL or CF_POSTIZ_URL", self.postiz_url)) if not v]
            if missing:
                raise ValueError(f"a tenant uses Postiz, so the watchdog needs {', '.join(missing)}")
            if len((self.policy_secret or "").encode()) < MIN_SECRET_BYTES:
                raise ValueError(f"{SECRET_ENV} must be at least {MIN_SECRET_BYTES} bytes")

    @property
    def uses_postiz(self) -> bool:
        return any(t.postiz_org_id for t in self.tenants)

    @property
    def locations(self) -> tuple[ShabbatLocation, ...]:
        """Every tenant's places: the alert is held while ANY of them is in its window (a wider window is the safe one)."""
        places = {(p.name, p.lat, p.lon, p.tz): p for t in self.tenants for p in t.shabbat_locations}
        return tuple(places.values())

    @classmethod
    def from_env(cls, tenants: Sequence[Tenant], *, factory_db: Path, env: Mapping[str, str] = os.environ) -> HealthConfig:
        def need(name: str) -> str:
            if not env.get(name):
                raise ValueError(f"{name} is required for the health watchdog")
            return env[name]

        raw_chat = need("CF_ALERT_CHAT_ID")
        try:
            chat_id = int(raw_chat)
        except ValueError:
            raise ValueError("CF_ALERT_CHAT_ID must be an integer Telegram chat id") from None
        state = Path(env["CF_HEALTH_DB"]) if env.get("CF_HEALTH_DB") else Path(factory_db).with_suffix(".health.sqlite3")
        return cls(Path(factory_db), state, tuple(tenants), need("CF_ALERT_BOT_ID"), need("CF_ALERT_BOT_TOKEN_REF"), chat_id,
                   policy_url=env.get("CF_POLICY_URL") or None, policy_secret=env.get(SECRET_ENV) or None,
                   postiz_url=env.get("CF_POSTIZ_HEALTH_URL") or env.get("CF_POSTIZ_URL") or None)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- checks ------------------------------------------------------------------------------------------------------

def _open_read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError("database file does not exist")
    db = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def check_db(db: sqlite3.Connection | None, error: str | None) -> CheckResult:
    if db is None:
        return CheckResult("db", Status.FAIL, error or "cannot open the factory database")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in REQUIRED_TABLES if t not in tables]
    if missing:
        return CheckResult("db", Status.FAIL, f"tables missing, run `cf db migrate`: {', '.join(missing)}")
    applied = {r[0] for r in db.execute("SELECT version FROM schema_migrations")}
    unapplied = [name for version, name, _, _ in migration_files() if version not in applied]
    if unapplied:
        return CheckResult("db", Status.FAIL, f"migrations not applied, run `cf db migrate`: {', '.join(unapplied)}")
    return CheckResult("db", Status.OK, f"schema version {max(applied, default=0)}")


def check_ticks(db: sqlite3.Connection | None, tenants: Sequence[Tenant], now: datetime, *, max_lag: timedelta,
                stuck_after: timedelta, lock_held: Callable[[], bool | None] = lambda: None) -> CheckResult:
    """`lock_held` answers "does a live process hold the factory lock?" (`storage.lock_is_held`; None = cannot tell).
    A tick that began more than `max_lag` ago and never ended is either long or dead; the lock tells which."""
    if db is None:
        return CheckResult("ticks", Status.SKIPPED, "factory database unreadable, see db")
    problems = []
    for tenant in tenants:
        row = db.execute("SELECT started_at,finished_at,error FROM service_beat WHERE tenant_slug=? AND service=?",
                         (tenant.slug, TICK_SERVICE)).fetchone()
        if row is None:
            problems.append(f"{tenant.slug}: no tick recorded")
            continue
        started = parse_stamp(row["started_at"])
        finished = None if row["finished_at"] is None else parse_stamp(row["finished_at"])
        last = max(started, finished) if finished else started
        if last - now > FUTURE_SKEW:
            # A beat from the future would hide a dead tick until the clocks meet again.
            problems.append(f"{tenant.slug}: heartbeat is {int((last - now).total_seconds())} s in the future (clock skew)")
        elif finished is None and now - started > max_lag and lock_held() is False:
            problems.append(f"{tenant.slug}: tick began {int((now - started).total_seconds())} s ago and no process holds "
                            f"the factory lock: it died mid-tick")
        elif finished is None and now - started > stuck_after:
            problems.append(f"{tenant.slug}: tick running or dead for {int((now - started).total_seconds())} s "
                            f"(limit {int(stuck_after.total_seconds())} s)")
        elif finished is not None and now - last > max_lag:
            problems.append(f"{tenant.slug}: no tick for {int((now - last).total_seconds())} s "
                            f"(limit {int(max_lag.total_seconds())} s)")
        elif row["error"]:
            problems.append(f"{tenant.slug}: last tick failed ({row['error']})")
    if problems:
        return CheckResult("ticks", Status.FAIL, "; ".join(problems))
    return CheckResult("ticks", Status.OK, f"{len(tenants)} tenant(s) ticking")


# One row per due slot and channel the factory answers for: no legacy owner, no dry channel, no slot outside the tgcamp
# handoff window (the same rule as `Store.slot_in_publisher_window`). A late guard effect also changes the delivery
# to unknown. Use the first record of that state for its age and reason, even if later polls add evidence.
DUE_SLOTS = """
WITH reason AS (SELECT tenant_slug,slot_id,json_extract(details,'$.channel_id') AS channel_id,
                       json_extract(details,'$.error') AS error,at,max(rowid)
                FROM event_log WHERE event IN ('preflight_failed','publish_blocked') GROUP BY 1,2,3),
     ended AS (SELECT delivery_id,CASE WHEN event='delivery_guard_late_effect' THEN 'unknown' ELSE event END AS event,
                      json_extract(details,'$.error') AS error,min(at) AS at
               FROM event_log WHERE event IN ('failed','unknown','delivery_guard_late_effect') GROUP BY 1,2),
     missed AS (SELECT tenant_slug,slot_id,max(at) AS at FROM event_log WHERE event='slot_missed' GROUP BY 1,2)
SELECT s.id,s.at,s.missed,sc.channel_id,d.state,d.error,r.error AS reason,e.at AS ended_at,
       e.error AS ended_error,m.at AS missed_at,p.slot_id IS NOT NULL AS fenced
FROM slot s JOIN slot_channel sc ON sc.tenant_slug=s.tenant_slug AND sc.slot_id=s.id
JOIN channel c ON c.tenant_slug=s.tenant_slug AND c.id=sc.channel_id
LEFT JOIN delivery d ON d.tenant_slug=s.tenant_slug AND d.slot_id=s.id AND d.channel_id=sc.channel_id
LEFT JOIN reason r ON r.tenant_slug=s.tenant_slug AND r.slot_id=s.id AND r.channel_id=sc.channel_id
    AND r.at>=max(s.at,coalesce(d.created_at,s.at))
LEFT JOIN ended e ON e.delivery_id=d.id AND e.event=d.state
LEFT JOIN missed m ON m.tenant_slug=s.tenant_slug AND m.slot_id=s.id
LEFT JOIN postiz_draft p ON p.tenant_slug=s.tenant_slug AND p.slot_id=s.id AND p.channel_id=sc.channel_id
    AND p.post_id IS NULL AND p.fence_deferred_logged=1
LEFT JOIN publisher_handoff h ON h.tenant_slug=s.tenant_slug AND h.channel_id=sc.channel_id
WHERE s.tenant_slug=? AND s.cancelled=0 AND s.at<=? AND c.active_publisher=? AND json_extract(c.config,'$.publisher')<>'dry'
  AND (d.state IS NULL OR d.state IN ('deferred','failed','unknown'))
  AND NOT EXISTS (SELECT 1 FROM publisher_handoff_excluded x
                  WHERE x.tenant_slug=s.tenant_slug AND x.slot_id=s.id AND x.channel_id=sc.channel_id)
  AND (h.starts_at IS NULL OR CASE WHEN s.id=h.next_slot_id THEN s.at=h.starts_at ELSE s.at>h.starts_at END)
ORDER BY s.at DESC,s.id,sc.channel_id"""


def _held(reason: str | None) -> bool:
    return any(code in (reason or "") for code in SHABBAT_HOLD)


def _unsent(row: sqlite3.Row, tenant: Tenant, since: str) -> str | None:
    """Why this due slot needs a person, None when it does not. Shabbat excuses a slot that waits and a slot that was missed
    before its send began. A post the factory had begun to send is reported when it is lost, whatever stopped it."""
    if row["state"] in ("failed", "unknown"):
        # No record of that state: a person closed the delivery (`delivery_resolved`), or it is an imported legacy receipt.
        if (row["ended_at"] or "") < since:
            return None
        return f"{row['state']}, {row['ended_error'] or 'no reason recorded'}"
    if row["missed"]:
        if (row["missed_at"] or "") < since:
            return None
        reason = row["reason"] or row["error"]
        if row["state"] is None:  # no delivery: the send never began
            if _held(reason):
                return None
            if reason is None:  # no tick looked at it in time; one that did would have recorded the hold
                verdict = shabbat.check(datetime.fromisoformat(row["at"]), tenant.shabbat_locations)
                if not verdict.allowed and not verdict.is_error:
                    return None
        return f"missed, {reason or 'no tick tried to send it in time'}"
    if row["fenced"]:
        return "waits for the recovery of its Postiz draft"
    return None if _held(row["reason"]) else row["reason"]


def check_slots(db: sqlite3.Connection | None, tenants: Sequence[Tenant], now: datetime) -> CheckResult:
    if db is None:
        return CheckResult("slots", Status.SKIPPED, "factory database unreadable, see db")
    problems, subjects = [], []
    for tenant in tenants:
        for row in db.execute(DUE_SLOTS, (tenant.slug, utc_text(now), ActivePublisher.FACTORY)):
            why = _unsent(row, tenant, utc_text(now - SLOT_ALARM))
            if why is not None:
                due = datetime.fromisoformat(row["at"]).strftime("%Y-%m-%d %H:%M")
                problems.append(f"{tenant.slug}: slot {row['id']} of {due} UTC, channel {row['channel_id']}: "
                                f"{redact(why)[:200]}")
                subjects.append(f"{tenant.slug}/{row['id']}/{row['channel_id']}")
    if problems:
        rest = len(problems) - SLOTS_SHOWN
        return CheckResult("slots", Status.FAIL, "; ".join(problems[:SLOTS_SHOWN]) + (f"; and {rest} more" if rest > 0 else ""),
                           tuple(subjects))
    return CheckResult("slots", Status.OK, "no due slot is blocked, missed or unconfirmed")


def check_media(db: sqlite3.Connection | None, now: datetime) -> CheckResult:
    """The same file check the handoff makes. While legacy owns the channel its own sender prepares the files."""
    if db is None:
        return CheckResult("media", Status.SKIPPED, "factory database unreadable, see db")
    owner = db.execute("SELECT active_publisher FROM channel WHERE tenant_slug=? AND id=?", YOURHELP_TGCAMP).fetchone()
    if owner is None or owner[0] != ActivePublisher.FACTORY:
        return CheckResult("media", Status.OK, f"{YOURHELP_TGCAMP[1]} is not owned by the factory")
    problems = media_problems(db, now, now + MEDIA_AHEAD)
    if problems:
        return CheckResult("media", Status.FAIL, f"slots of the next 24 h, {'; '.join(problems)}")
    return CheckResult("media", Status.OK, "local files of the next 24 h can be sent")


def check_guard_api(client: httpx.Client, url: str, secret: str, now: datetime, timeout: float) -> CheckResult:
    """The probe is a real signed admit call under the platform key (docs/guard-contract.md "Probe"), so it covers
    what the guard needs: network, the platform secret in both directions, clock skew under 60 s, a writable migrated
    database. It is answered 403 `health_probe` before any decision and is never journaled."""
    body = json.dumps({"phase": "probe"}).encode()
    nonce, stamp_s = secrets.token_hex(12), int(now.timestamp())
    headers = {"X-CF-Key-Id": PLATFORM_KEY_ID, "X-CF-Timestamp": str(stamp_s), "X-CF-Nonce": nonce,
               "X-CF-Signature": sign_request(secret, timestamp=stamp_s, nonce=nonce, method="POST",
                                              path="/policy/admit", body=body)}
    try:
        response = client.post(url.rstrip("/") + "/policy/admit", content=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("guard_api", Status.FAIL, f"policy API unreachable ({type(exc).__name__})")
    status = response.status_code
    if status == 401:
        return CheckResult("guard_api", Status.FAIL, "policy API answers 401: secret differs or the clocks differ by over 60 s")
    if status == 503:
        return CheckResult("guard_api", Status.FAIL, "policy API answers 503: its database or code is broken")
    signed = response.headers.get("X-CF-Response-Signature", "")
    if not hmac.compare_digest(sign_response(secret, nonce=nonce, status=status, body=response.content), signed):
        return CheckResult("guard_api", Status.FAIL, f"policy API answer (HTTP {status}) is not signed with our secret")
    try:
        answer = response.json()
    except ValueError:
        return CheckResult("guard_api", Status.FAIL, f"policy API answer (HTTP {status}) is not JSON")
    if (status == 200 or not isinstance(answer, dict) or answer.get("allow") is not False
            or answer.get("verdict") == "allow"):
        return CheckResult("guard_api", Status.FAIL, f"policy API ALLOWED the probe (HTTP {status}): fail-open")
    if status != 403 or answer.get("reasons") != ["health_probe"]:
        return CheckResult("guard_api", Status.FAIL, f"policy API answered HTTP {status} {answer.get('code')}, not the probe deny")
    return CheckResult("guard_api", Status.OK, "signed probe denied as expected")


def check_postiz(client: httpx.Client, url: str, clock: Callable[[], datetime], locations: Sequence[ShabbatLocation],
                 timeout: float) -> CheckResult:
    # The window is asked with the time of THIS call, not the time the run began: the checks before it (a policy API
    # probe may wait out its timeout) can cross the start of the window. Never raises; an error is a deny.
    verdict = shabbat.check(clock(), locations)
    if not verdict.allowed:
        return CheckResult("postiz", Status.SKIPPED, "Shabbat window" if not verdict.is_error else f"Shabbat check failed ({verdict.code.value})")
    try:
        response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("postiz", Status.FAIL, f"Postiz unreachable ({type(exc).__name__})")
    if response.status_code >= 500:
        return CheckResult("postiz", Status.FAIL, f"Postiz answers HTTP {response.status_code}")
    return CheckResult("postiz", Status.OK, f"HTTP {response.status_code}")


def check_shabbat_baseline() -> CheckResult:
    try:
        places = shabbat.baseline()
    except shabbat.ShabbatError as exc:
        return CheckResult("shabbat_baseline", Status.FAIL, f"{exc.code}: {exc}")
    return CheckResult("shabbat_baseline", Status.OK,
                       f"{', '.join(place.name for place in places)} sha256={shabbat.fingerprint(places)}")


def read_facts(db: sqlite3.Connection, now: datetime) -> dict[str, int]:
    """The numbers /factory/health shows (PLAN 6.2). Guard denials of the last 24 h; deliveries waiting for a person."""
    since = utc_text(now - DENIAL_WINDOW)
    return {
        "guard_denials_24h": db.execute("SELECT count(*) FROM guard_event WHERE verdict='deny' AND postiz_org_id<>? AND ts>=?",
                                        (PROBE_ORG, since)).fetchone()[0],
        "unknown_deliveries": db.execute("SELECT count(*) FROM delivery WHERE state='unknown'").fetchone()[0],
    }


def evaluate(config: HealthConfig, *, client: httpx.Client, clock: Callable[[], datetime] | None = None) -> HealthReport:
    """Run the checks. Reads and probes only: no state is written and no message is queued."""
    clock = clock or _utcnow
    now = clock()
    opened, error = None, None
    try:
        opened = _open_read_only(config.factory_db)
    except (sqlite3.Error, OSError) as exc:
        error = f"cannot open the factory database ({type(exc).__name__})"
    try:
        def guarded(name: str, run: Callable[[], CheckResult]) -> CheckResult:
            try:
                return run()
            except Exception as exc:  # a check that cannot finish is a failed check, never a pass
                log.warning("health check %s crashed: %s", name, type(exc).__name__)
                return CheckResult(name, Status.FAIL, f"check crashed ({type(exc).__name__})")

        results = [guarded("db", lambda: check_db(opened, error))]
        # Unreadable or half-migrated: the checks that read it say "see db" instead of failing a second time.
        db = opened if results[0].status is Status.OK else None
        results.append(guarded("ticks", lambda: check_ticks(
            db, config.tenants, now, max_lag=config.max_tick_lag, stuck_after=config.stuck_tick,
            lock_held=lambda: lock_is_held(config.factory_db))))
        results.append(guarded("slots", lambda: check_slots(db, config.tenants, now)))
        if any((t.slug, c.id) == YOURHELP_TGCAMP for t in config.tenants for c in t.channels):
            results.append(guarded("media", lambda: check_media(db, now)))
        if config.uses_postiz:
            results.append(guarded("guard_api", lambda: check_guard_api(
                client, config.policy_url or "", config.policy_secret or "", now, config.probe_timeout_s)))
            results.append(guarded("postiz", lambda: check_postiz(
                client, config.postiz_url or "", clock, config.locations, config.probe_timeout_s)))
        results.append(guarded("shabbat_baseline", check_shabbat_baseline))
        facts = {}
        if db is not None:
            try:
                facts = read_facts(db, now)
            except sqlite3.Error as exc:
                log.warning("health facts unreadable: %s", type(exc).__name__)
        return HealthReport(now, results, facts)
    finally:
        if opened is not None:
            opened.close()


# --- incident state and messages ---------------------------------------------------------------------------------

class _State:
    """`health_state` of the watchdog's own database: one JSON document per key."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def get(self, key: str) -> dict | None:
        row = self.db.execute("SELECT value FROM health_state WHERE key=?", (key,)).fetchone()
        return None if row is None else json.loads(row[0])

    def put(self, key: str, value: dict, at: datetime) -> None:
        with immediate(self.db):
            self.db.execute("""INSERT INTO health_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key)
                DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""", (key, json.dumps(value), stamp(at)))


def _hhmm(text: str | None) -> str:
    return parse_stamp(text).strftime("%H:%M") if text else "?"


def _duration(delta: timedelta) -> str:
    minutes = max(1, int(delta.total_seconds() // 60))
    return f"{minutes // 60} ч {minutes % 60} мин" if minutes >= 60 else f"{minutes} мин"


def _down_text(result: CheckResult, since: str) -> str:
    return (f'Сбой фабрики контента с {_hhmm(since)} UTC. Проверка "{LABEL[result.name]}" не проходит. {result.detail}. '
            f"{CONSEQUENCE[result.name]} Что делать, в docs/runbook-guard.md.")


def _up_text(name: str, since: str, now: datetime) -> str:
    if name == "slots":  # it also passes when an old failure ages out, so it must not promise that the post went out
        return (f'Проверка "{LABEL[name]}" проходит с {now.strftime("%H:%M")} UTC, новых сбоев нет. '
                "Пост в состоянии failed, unknown или missed фабрика сама не отправит.")
    return (f'Фабрика контента снова в порядке. Проверка "{LABEL[name]}" проходит с {now.strftime("%H:%M")} UTC, '
            f"сбой длился {_duration(now - parse_stamp(since))}.")


class _Alerts:
    def __init__(self, config: HealthConfig, state: _State, outbox: Outbox, report: HealthReport, now: datetime) -> None:
        self.config, self.state, self.outbox, self.report, self.now = config, state, outbox, report, now

    def send(self, text: str, key: str) -> bool:
        queued = self.outbox.enqueue(bot_id=self.config.alert_bot_id, chat_id=self.config.alert_chat_id, kind="alert",
                                     text=text, dedupe_key=key)
        if queued:
            self.report.queued.append(key)
        return queued

    def lost(self, key: str) -> str | None:
        """The last alert of an incident was refused (`failed`, no effect) or lost (`unknown`, it may have arrived), and
        it has been quiet long enough to try again. Returns that state, else None."""
        row = self.state.db.execute("SELECT state,updated_at FROM bot_outbox WHERE bot_id=? AND dedupe_key=?",
                                    (self.config.alert_bot_id, key)).fetchone()
        return (row["state"] if row is not None and row["state"] in ("failed", "unknown")
                and self.now - parse_stamp(row["updated_at"]) >= self.config.alert_retry_gap else None)

    def check(self, result: CheckResult) -> None:
        key = f"check:{result.name}"
        prev = self.state.get(key) or {"status": "ok", "fails": 0, "since": None, "alerts": []}
        if result.status is Status.OK:
            if prev["status"] == "fail" and prev["alerts"]:
                self.send(_up_text(result.name, prev["since"], self.now), f"health:{result.name}:{prev['since']}:up")
            since = prev["since"] if prev["status"] == "ok" and prev["since"] else stamp(self.now)  # when it became ok
            self.state.put(key, {"status": "ok", "fails": 0, "since": since, "alerts": [], "detail": result.detail}, self.now)
            return
        # A slot that starts to fail while another one is still reported is news: it opens an incident of its own.
        failing = prev["status"] == "fail" and set(result.subjects) <= set(prev.get("subjects", result.subjects))
        since = prev["since"] if failing else stamp(self.now)
        fails = prev["fails"] + 1 if failing else 1
        alerts = list(prev["alerts"]) if failing else []
        if not alerts and fails >= FAIL_AFTER[result.name]:
            alerts.append(f"health:{result.name}:{since}:down")
            self.send(_down_text(result, since), alerts[-1])
        elif alerts and len(alerts) <= self.config.alert_retries and (lost := self.lost(alerts[-1])):
            alerts.append(f"health:{result.name}:{since}:down:r{len(alerts)}")
            # An `unknown` predecessor may have arrived: the new message says so instead of passing as the first one.
            self.send((RESENT if lost == "unknown" else "") + _down_text(result, since), alerts[-1])
        self.state.put(key, {"status": "fail", "fails": fails, "since": since, "alerts": alerts, "detail": result.detail,
                             "subjects": list(result.subjects)}, self.now)

    def guard_digest(self, main: sqlite3.Connection) -> None:
        """CF-9: what the guard refused since the last digest, in one message at most once per `guard_digest_gap`."""
        cursor = self.state.get("guard_cursor")
        if cursor is None:  # first run: history is not news
            self.state.put("guard_cursor", {"ts": utc_text(self.now), "id": "", "alerted_at": None}, self.now)
            return
        rows = main.execute("""SELECT id,ts,postiz_org_id,reasons FROM guard_event WHERE verdict='deny' AND postiz_org_id<>?
            AND (ts>? OR (ts=? AND id>?)) ORDER BY ts,id LIMIT ?""",
                            (PROBE_ORG, cursor["ts"], cursor["ts"], cursor["id"], DIGEST_LIMIT)).fetchall()
        if not rows or (cursor["alerted_at"] and self.now - parse_stamp(cursor["alerted_at"]) < self.config.guard_digest_gap):
            return  # nothing new, or too soon: the denials stay behind the cursor and go out in the next digest
        reasons: dict[str, int] = {}
        for row in rows:
            for reason in json.loads(row["reasons"]) or ["deny"]:
                reasons[str(reason)[:80]] = reasons.get(str(reason)[:80], 0) + 1
        top = ", ".join(f"{r} ({n})" for r, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
        orgs = ", ".join(sorted({r["postiz_org_id"][:40] for r in rows})[:5])
        count = f"{len(rows)}+" if len(rows) == DIGEST_LIMIT else str(len(rows))
        text = (f"Отказы guard Postiz, всего {count}, с {datetime.fromisoformat(rows[0]['ts']).strftime('%H:%M')} "
                f"по {datetime.fromisoformat(rows[-1]['ts']).strftime('%H:%M')} UTC. Причины {top}. Организации {orgs}. "
                "Журнал в /cf/journal?tab=guard.")
        self.send(text, f"health:guard:{rows[-1]['id']}")
        self.state.put("guard_cursor", {"ts": rows[-1]["ts"], "id": rows[-1]["id"], "alerted_at": stamp(self.now)}, self.now)


def record_and_alert(config: HealthConfig, report: HealthReport, *, io: TelegramIO,
                     clock: Callable[[], datetime] | None = None) -> None:
    """Update the incident state and send what is due. Sets `report.delivery` or `report.alert_error`; never raises
    for a broken alert path (the caller must still be able to print the failing checks). `LockedError` is the exception:
    another run is recording right now."""
    clock = clock or _utcnow
    now = clock()
    try:
        with Store(config.state_db) as store:
            store.migrate()  # before the lock: migrate takes the same lock itself
            with store.lock():
                state = _State(store.db)
                with immediate(store.db):
                    store.db.execute("""INSERT INTO bot_binding(bot_id,token_ref,mode,secret_token_ref) VALUES(?,?,'steward',NULL)
                        ON CONFLICT(bot_id) DO UPDATE SET token_ref=excluded.token_ref""",
                                     (config.alert_bot_id, config.alert_token_ref))
                outbox = Outbox(store, io, lambda bot_id, at: shabbat.check(at, config.locations), clock)
                outbox.recover()  # a send that died mid-call is `unknown`; the lock means no live sender owns it
                alerts = _Alerts(config, state, outbox, report, now)
                for result in report.checks:
                    if result.status is not Status.SKIPPED:
                        alerts.check(result)
                if any(c.name == "db" and c.status is Status.OK for c in report.checks):
                    try:
                        main = _open_read_only(config.factory_db)
                        try:
                            alerts.guard_digest(main)
                        finally:
                            main.close()
                    except Exception as exc:  # the digest is news, not the alert path: whatever breaks it, still flush
                        log.warning("guard digest skipped: %s", type(exc).__name__)
                report.delivery = outbox.flush()
    except LockedError:
        raise
    except Exception:
        log.exception("health alert path failed")
        report.alert_error = "the alert path failed, nobody could be told"


def run(config: HealthConfig, *, io: TelegramIO, client: httpx.Client,
        clock: Callable[[], datetime] | None = None) -> HealthReport:
    report = evaluate(config, client=client, clock=clock)
    record_and_alert(config, report, io=io, clock=clock)
    return report


def read_status(state_db: Path) -> dict[str, dict]:
    """Stored state per check, for `cf health status` and the /factory/health page. Probes nothing."""
    if not Path(state_db).is_file():
        return {}
    db = _open_read_only(Path(state_db))
    try:
        return {r["key"].removeprefix("check:"): {**json.loads(r["value"]), "updated_at": r["updated_at"]}
                for r in db.execute("SELECT key,value,updated_at FROM health_state WHERE key LIKE 'check:%' ORDER BY key")}
    except sqlite3.Error:
        return {}
    finally:
        db.close()
