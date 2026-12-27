"""`POST /policy/admit` and `POST /policy/report`: the endpoints the Postiz guard (fork patch P1) calls.

The wire is docs/guard-contract.md, the single source of truth for both sides. Rules that shape this file:

* Fail closed. Allow is exactly "HTTP 200, verdict=allow, a valid response signature". A policy deny is 403, a bad or
  replayed signature 401, a malformed body 400, an oversized body 413, any error of ours (database included) 503.
  None but 200 is "ok" to a client that forgot to read the body.
* Authenticate first. `X-CF-Key-Id` picks the key: a Postiz organisation id -> that tenant's `Organization.apiKey`
  (env var named by `postiz_api_key_ref`), or `platform` -> `CF_POLICY_HMAC_SECRET`. The HMAC is checked over the raw
  bytes before the body is parsed; a replayed nonce is refused; every answer to an authentic call is signed back
  with the same key over the request nonce, so an allow cannot be forged or replayed from another call. The
  platform key never gets an allow for a post.
* Two clocks. The transport clock checks signature freshness and prunes nonces; the decision clock is the one the
  Shabbat window, deadlines and the lease are read from. A stand that moves the decision clock into the window gets
  `deny shabbat_window`, not 401.
* No lock of ours. The tick holds the database file lock while it talks to Postiz, and Postiz calls these endpoints in
  the middle of that: only SQLite transactions here (`Store.lock` would deadlock).

`GET /policy/gate` is the odd one out: Caddy asks it before every request to Postiz (OPS-3, docs/policy-api.md). It is
unsigned and must not be proxied outside; it reads three headers, never a cookie, a body or the database. 204 lets the
request through, everything else is 503. The rules are in ../postiz_gate.py.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool

from .. import postiz_gate
from ..admission import (PLATFORM_KEY_ID, AutomationRequest, ContextRequest, ProbeRequest, ReserveRequest, StepRequest,
                         decide, decide_automation, decide_context, decide_step, is_connect_call,
                         is_platform_email_call, parse_admit)
from ..config import Tenant, load_tenant
from ..guard_journal import LEASE, ReportRequest, decision_clock as real_decision_clock, record_report
from ..shabbat import baseline
from ..storage import Store, utc_text

log = logging.getLogger("content_factory.policy")

SECRET_ENV = "CF_POLICY_HMAC_SECRET"
MIN_SECRET_BYTES = 32
MIN_ORG_KEY_BYTES = 16
SKEW_SECONDS = 60
MAX_BODY_BYTES = 256 * 1024
NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")
KEY_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
TIMESTAMP = re.compile(r"[0-9]{1,12}")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}")
SCHEME = "cf-policy-v1"
ADMIT_PATH, REPORT_PATH, GATE_PATH = "/policy/admit", "/policy/report", "/policy/gate"
GATE_HEADERS = ("X-Forwarded-Method", "X-Forwarded-Host", "X-Forwarded-Uri")  # Caddy writes them, one of each
# Reserved organisation id from the one-phase protocol's probe; the watchdog's filters still name it. No tenant may
# own it, nor `platform`.
PROBE_ORG = "cf-health-probe"
RESERVED_KEY_IDS = (PLATFORM_KEY_ID, PROBE_ORG)


def sign_request(secret: str, *, timestamp: int, nonce: str, method: str, path: str, body: bytes) -> str:
    """What the guard puts in X-CF-Signature. Binds the call to its time, nonce, endpoint and exact bytes."""
    message = "\n".join([SCHEME, str(timestamp), nonce, method.upper(), path, hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def sign_response(secret: str, *, nonce: str, status: int, body: bytes) -> str:
    """What the factory puts in X-CF-Response-Signature. The guard verifies it before trusting an allow."""
    message = "\n".join([SCHEME + "-response", nonce, str(status), hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class Unauthorized(Exception):
    pass


def _real_clock() -> datetime:
    return datetime.now(timezone.utc)


def create_app(*, db_path: str | Path, tenants: Iterable[Tenant], secret: str,
               clock: Callable[[], datetime] | None = None,
               transport_clock: Callable[[], datetime] | None = None,
               keys: Mapping[str, str] | None = None,
               skew_seconds: int = SKEW_SECONDS,
               lease_seconds: float = LEASE.total_seconds()) -> FastAPI:
    """`clock` is the decision clock, `transport_clock` the signature clock; both default to the real clock. The
    decision clock's default is `guard_journal.decision_clock`, the same one the tick reads the attempt journal with
    (`scheduler.tick(decision_clock=...)`): a stand that moves it passes the same callable to both.
    `keys` maps a secret NAME (`postiz_api_key_ref`) to its value; default: the process environment.
    `tenants` is every tenant of the platform: those without a Postiz organisation still contribute their Shabbat
    places to the platform window for `context: connect`, `automation` email and the Postiz gate."""
    decision_clock = clock or real_decision_clock
    wire_clock = transport_clock or _real_clock
    lease = timedelta(seconds=lease_seconds)
    baseline()  # an installation without its places file does not start; one that loses it later admits nothing
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise ValueError(f"{SECRET_ENV} must be at least {MIN_SECRET_BYTES} bytes")
    source: Mapping[str, str] = os.environ if keys is None else keys
    everyone = list(tenants)
    by_org: dict[str, Tenant] = {}
    key_of: dict[str, str] = {PLATFORM_KEY_ID: secret}
    for tenant in everyone:
        org = tenant.postiz_org_id
        if org is None:
            continue  # no organisation key; its places still count for decisions on the platform window
        if org in RESERVED_KEY_IDS:
            raise ValueError(f"postiz_org_id {org!r} is reserved (platform key or health probe)")
        if not KEY_ID.fullmatch(org):
            raise ValueError(f"postiz_org_id {org!r} cannot travel as X-CF-Key-Id")
        if org in by_org:
            raise ValueError(f"postiz_org_id {org!r} belongs to two tenants")
        value = source.get(tenant.postiz_api_key_ref or "") or ""
        if len(value.encode()) < MIN_ORG_KEY_BYTES:
            raise ValueError(f"tenant {tenant.slug}: {tenant.postiz_api_key_ref} (the Postiz organisation API key) is "
                             f"missing or shorter than {MIN_ORG_KEY_BYTES} bytes")
        if value in key_of.values():
            raise ValueError(f"tenant {tenant.slug}: its organisation key equals another key; the platform and every "
                             "organisation need their own")
        by_org[org] = tenant
        key_of[org] = value
    app = FastAPI(title="content-factory policy", docs_url=None, redoc_url=None, openapi_url=None)

    def verify(headers: Any, body: bytes, path: str) -> tuple[str, str, str]:
        """Signature and freshness only; no database. Returns (key id, key, nonce)."""
        try:
            key_id = headers["x-cf-key-id"]
            stamp = headers["x-cf-timestamp"]
            nonce = headers["x-cf-nonce"]
            signature = headers["x-cf-signature"]
        except KeyError:
            raise Unauthorized("missing auth headers") from None
        if (not KEY_ID.fullmatch(key_id) or not TIMESTAMP.fullmatch(stamp) or not NONCE.fullmatch(nonce)
                or not HEX_SHA256.fullmatch(signature)):
            raise Unauthorized("malformed auth headers")
        key = key_of.get(key_id)
        if key is None:
            raise Unauthorized("unknown key id")
        expected = sign_request(key, timestamp=int(stamp), nonce=nonce, method="POST", path=path, body=body)
        if not hmac.compare_digest(expected, signature):
            raise Unauthorized("bad signature")
        if abs(wire_clock().timestamp() - int(stamp)) > skew_seconds:
            raise Unauthorized("timestamp outside the freshness window")
        return key_id, key, nonce

    def consume_nonce(store: Store, nonce: str) -> None:
        now = wire_clock()
        try:
            with store.db:
                store.db.execute("DELETE FROM policy_nonce WHERE seen_at < ?",
                                 (utc_text(now - timedelta(seconds=2 * skew_seconds)),))
                store.db.execute("INSERT INTO policy_nonce VALUES(?,?)", (nonce, utc_text(now)))
        except sqlite3.IntegrityError:
            raise Unauthorized("nonce already used") from None

    def reply(status: int, payload: dict[str, Any], nonce: str | None = None, key: str | None = None) -> Response:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        headers = {} if nonce is None or key is None else {
            "X-CF-Response-Signature": sign_response(key, nonce=nonce, status=status, body=body)}
        return Response(body, status_code=status, media_type="application/json", headers=headers)

    def failure(status: int, code: str, reason: str, nonce: str | None = None, key: str | None = None) -> Response:
        return reply(status, {"verdict": "deny", "allow": False, "code": code, "reasons": [reason]}, nonce, key)

    def handle_admit(headers: Any, body: bytes) -> Response:
        try:
            key_id, key, nonce = verify(headers, body, ADMIT_PATH)
        except Unauthorized as exc:
            log.warning("policy call refused: %s", exc)
            return failure(401, "unauthorized", str(exc))
        # From here the call is authentic: every answer is signed with the caller's key, failures included.
        try:
            with Store(db_path) as store:
                consume_nonce(store, nonce)
                try:
                    request = parse_admit(body)
                except ValueError as exc:  # pydantic's ValidationError and json's JSONDecodeError are ValueErrors
                    log.warning("policy call malformed: %s", type(exc).__name__)
                    return failure(400, "bad_request", "malformed request body", nonce, key)
                if isinstance(request, ProbeRequest):
                    # The watchdog (health.py): authenticated, nonce written, parsed; never decided nor journaled.
                    return reply(403, {"verdict": "deny", "allow": False, "code": "denied",
                                       "reasons": ["health_probe"]}, nonce, key)
                if isinstance(request, ReserveRequest):
                    decision = decide(store, by_org, request, decision_clock, key_id=key_id, lease=lease)
                elif isinstance(request, StepRequest):
                    decision = decide_step(store, by_org, request, decision_clock, key_id=key_id, lease=lease)
                elif isinstance(request, AutomationRequest):
                    decision = decide_automation(store, by_org, everyone, request, decision_clock, key_id=key_id)
                else:
                    decision = decide_context(store, everyone, request, decision_clock, key_id=key_id)
        except Unauthorized as exc:
            log.warning("policy call refused: %s", exc)
            return failure(401, "unauthorized", str(exc), nonce, key)
        except Exception:
            # Database down, schema missing, a bug: the guard must read this as "no", never as "maybe".
            log.exception("policy admit failed; answering deny")
            return failure(503, "unavailable", "internal_error", nonce, key)
        # Only the Telegram connect calls and the org-less, nonpublishing email send may allow under this key.
        if decision.allow and key_id == PLATFORM_KEY_ID and not (
                (isinstance(request, ContextRequest) and is_connect_call(request))
                or (isinstance(request, AutomationRequest) and is_platform_email_call(request))):
            log.error("an unexpected allow under the platform key was about to leave; answering deny")
            return failure(503, "unavailable", "internal_error", nonce, key)
        extra: dict[str, Any] = {}
        if decision.attempt_id:
            extra["attempt_id"] = decision.attempt_id
        if isinstance(request, StepRequest):
            extra["seq"] = request.seq
        if decision.allow:
            if isinstance(request, ReserveRequest):
                extra.update(step=decision.step, lease_expires_at=utc_text(decision.lease_until),
                             tenant=decision.tenant_slug, slot_id=decision.slot_id, content_hash=decision.content_hash)
            return reply(200, {"verdict": "allow", "allow": True, "code": "ok", "reasons": [], **extra}, nonce, key)
        log.info("policy deny key=%s phase=%s reasons=%s", key_id, request.phase, list(decision.reasons))
        return reply(403, {"verdict": "deny", "allow": False, "code": "denied", "reasons": list(decision.reasons),
                           **extra}, nonce, key)

    def handle_report(headers: Any, body: bytes) -> Response:
        try:
            key_id, key, nonce = verify(headers, body, REPORT_PATH)
        except Unauthorized as exc:
            log.warning("policy report refused: %s", exc)
            return failure(401, "unauthorized", str(exc))
        try:
            with Store(db_path) as store:
                consume_nonce(store, nonce)
                try:
                    report = ReportRequest.model_validate_json(body)
                except ValueError as exc:
                    log.warning("policy report malformed: %s", type(exc).__name__)
                    return failure(400, "bad_request", "malformed report body", nonce, key)
                tenant = by_org.get(key_id)
                if tenant is None:
                    return reply(403, {"ok": False, "code": "denied", "reasons": ["platform_key"]}, nonce, key)
                with store.db:
                    store.db.execute("BEGIN IMMEDIATE")
                    status, payload = record_report(store, tenant.slug, report, decision_clock())
        except Unauthorized as exc:
            log.warning("policy report refused: %s", exc)
            return failure(401, "unauthorized", str(exc), nonce, key)
        except Exception:
            log.exception("policy report failed; not confirmed")
            return failure(503, "unavailable", "internal_error", nonce, key)
        if status != 200:
            log.warning("policy report key=%s attempt=%s refused: %s", key_id, report.attempt_id, payload["code"])
        return reply(status, {"ok": status == 200, **payload}, nonce, key)

    async def capped(request: Request) -> bytes | None:
        declared = request.headers.get("content-length", "0")
        if not (declared.isascii() and declared.isdigit()) or int(declared) > MAX_BODY_BYTES:
            return None
        # Not request.body(): a chunked request has no Content-Length, and nothing is authenticated yet, so the
        # cap must hold while the bytes arrive, not after they were all buffered.
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return None
        return bytes(body)

    @app.post(ADMIT_PATH)
    async def admit(request: Request) -> Response:
        body = await capped(request)
        if body is None:
            return failure(413, "too_large", "body too large")
        return await run_in_threadpool(handle_admit, request.headers, body)

    @app.post(REPORT_PATH)
    async def report(request: Request) -> Response:
        body = await capped(request)
        if body is None:
            return failure(413, "too_large", "body too large")
        return await run_in_threadpool(handle_report, request.headers, body)

    @app.get(GATE_PATH)
    def gate(request: Request) -> Response:
        try:
            values = [request.headers.getlist(name) for name in GATE_HEADERS]
            if any(len(value) != 1 for value in values):
                decision = postiz_gate.Decision(False, "bad_headers", "each X-Forwarded header is needed exactly once")
            else:
                # The platform window, as in admission.decide_context. A generator, so that `shabbat.check` does the
                # reading: a tenant whose places cannot be read is its `shabbat_unknown`.
                locations = (place for tenant in everyone for place in tenant.shabbat_locations)
                decision = postiz_gate.decide(*(value for [value] in values), decision_clock(), locations)
        except Exception:
            log.exception("policy gate failed; answering deny")
            decision = postiz_gate.Decision(False, "internal_error", "internal_error")
        response = Response(status_code=204) if decision.allow else failure(503, decision.code, decision.reason)
        response.headers["X-CF-Gate-Code"] = decision.code
        if decision.retry_after is not None:
            response.headers["Retry-After"] = str(decision.retry_after)
        return response

    return app


def app_from_env() -> FastAPI:
    """`uvicorn content_factory.api.policy:app_from_env --factory`. Bad configuration stops the start."""
    secret = os.environ.get(SECRET_ENV, "")
    root = Path(os.environ.get("CF_TENANTS_ROOT", "tenants"))
    db = Path(os.environ.get("CF_DB", ".cf/content_factory.sqlite3"))
    tenants = []
    for path in sorted(root.glob("*/tenant.yaml")):
        tenant = load_tenant(path)
        if tenant.slug != path.parent.name:
            raise ValueError(f"tenant slug {tenant.slug!r} differs from directory name {path.parent.name!r}")
        tenants.append(tenant)
    if not any(t.postiz_org_id for t in tenants):
        raise ValueError(f"no tenant under {root} has postiz_org_id: nothing to admit")
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise ValueError(f"{SECRET_ENV} must be at least {MIN_SECRET_BYTES} bytes")
    with Store(db) as store:
        store.migrate()
    return create_app(db_path=db, tenants=tenants, secret=secret)
