"""POST /policy/admit: the endpoint the Postiz guard (fork patch P1) calls before every external mutation.

PLAN-PLATFORM 7.5. Contract in docs/policy-api.md. Three rules shape this file:

* Fail closed. Allow is exactly "HTTP 200 and allow=true". A policy deny is 403, a bad or replayed signature
  401, a malformed body 400, an oversized body 413, any error of ours (database included) 503. All of them
  carry `allow: false`, and none but 200 is "ok" to a client that forgot to read the body.
* Authenticate first. The HMAC is checked over the raw bytes before the body is parsed or any tenant is
  looked up; a replayed nonce is refused; responses to authenticated calls are signed back over the request
  nonce, so an allow cannot be forged or replayed from another call.
* No lock of ours. The tick holds the database file lock while it talks to Postiz, and Postiz calls this
  endpoint in the middle of that: admit uses SQLite transactions only (`Store.lock` here would deadlock).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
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
from pydantic import ValidationError

from ..admission import AdmitRequest, decide
from ..config import Tenant, load_tenant
from ..storage import Store, utc_text

log = logging.getLogger("content_factory.policy")

SECRET_ENV = "CF_POLICY_HMAC_SECRET"
MIN_SECRET_BYTES = 32
SKEW_SECONDS = 60
MAX_BODY_BYTES = 256 * 1024
NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}")
SCHEME = "cf-policy-v1"
# The watchdog's probe (health.py, PLAN 7.5 item 6): a fully signed admit call for this organisation id is answered
# 403 `health_probe` after authentication, parsing and the nonce write, and is neither decided nor journaled. It proves
# the path the guard depends on (network, shared secret both ways, writable migrated database) without a GuardEvent per
# minute. It can never be an allow, and no tenant may own this id.
PROBE_ORG = "cf-health-probe"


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


def create_app(*, db_path: str | Path, tenants: Iterable[Tenant], secret: str,
               clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
               skew_seconds: int = SKEW_SECONDS) -> FastAPI:
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise ValueError(f"{SECRET_ENV} must be at least {MIN_SECRET_BYTES} bytes")
    by_org: dict[str, Tenant] = {}
    for tenant in tenants:
        if tenant.postiz_org_id is None:
            continue  # not served by Postiz: nothing to admit
        if tenant.postiz_org_id == PROBE_ORG:
            raise ValueError(f"postiz_org_id {PROBE_ORG!r} is reserved for the health probe")
        if tenant.postiz_org_id in by_org:
            raise ValueError(f"postiz_org_id {tenant.postiz_org_id!r} belongs to two tenants")
        by_org[tenant.postiz_org_id] = tenant
    app = FastAPI(title="content-factory policy", docs_url=None, redoc_url=None, openapi_url=None)

    def verify(headers: Any, body: bytes) -> str:
        """Signature and freshness only; no database. Returns the nonce."""
        try:
            timestamp = int(headers["x-cf-timestamp"])
            nonce = headers["x-cf-nonce"]
            signature = headers["x-cf-signature"]
        except (KeyError, ValueError):
            raise Unauthorized("missing or malformed auth headers") from None
        if not NONCE.fullmatch(nonce) or not HEX_SHA256.fullmatch(signature):
            raise Unauthorized("malformed nonce or signature")
        expected = sign_request(secret, timestamp=timestamp, nonce=nonce, method="POST", path="/policy/admit", body=body)
        if not hmac.compare_digest(expected, signature):
            raise Unauthorized("bad signature")
        if abs(clock().timestamp() - timestamp) > skew_seconds:
            raise Unauthorized("timestamp outside the freshness window")
        return nonce

    def consume_nonce(store: Store, nonce: str) -> None:
        now = clock()
        try:
            with store.db:
                store.db.execute("DELETE FROM policy_nonce WHERE seen_at < ?",
                                 (utc_text(now - timedelta(seconds=2 * skew_seconds)),))
                store.db.execute("INSERT INTO policy_nonce VALUES(?,?)", (nonce, utc_text(now)))
        except sqlite3.IntegrityError:
            raise Unauthorized("nonce already used") from None

    def reply(status: int, payload: dict[str, Any], nonce: str | None = None) -> Response:
        payload = {"allow": status == 200, **payload}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        headers = {} if nonce is None else {
            "X-CF-Response-Signature": sign_response(secret, nonce=nonce, status=status, body=body)}
        return Response(body, status_code=status, media_type="application/json", headers=headers)

    def handle(headers: Any, body: bytes) -> Response:
        try:
            nonce = verify(headers, body)
        except Unauthorized as exc:
            log.warning("policy call refused: %s", exc)
            return reply(401, {"code": "unauthorized", "reasons": [str(exc)]})
        # From here the call is authentic: every answer is signed, including the failures.
        try:
            with Store(db_path) as store:
                consume_nonce(store, nonce)
                try:
                    request = AdmitRequest.model_validate_json(body)
                except ValidationError as exc:
                    log.warning("policy call malformed: %d errors", exc.error_count())
                    return reply(400, {"code": "bad_request", "reasons": ["malformed request body"]}, nonce)
                if request.org_id == PROBE_ORG:
                    return reply(403, {"code": "denied", "reasons": ["health_probe"]}, nonce)
                decision = decide(store, by_org, request, clock)
        except Unauthorized as exc:
            log.warning("policy call refused: %s", exc)
            return reply(401, {"code": "unauthorized", "reasons": [str(exc)]}, nonce)
        except Exception:
            # Database down, schema missing, a bug: the guard must read this as "no", never as "maybe".
            log.exception("policy admit failed; answering deny")
            return reply(503, {"code": "unavailable", "reasons": ["internal_error"]}, nonce)
        if decision.allow:
            return reply(200, {"code": "ok", "reasons": [], "tenant": decision.tenant_slug, "slot_id": decision.slot_id,
                               "attempt_id": request.attempt_id, "content_hash": decision.content_hash}, nonce)
        log.info("policy deny post=%s step=%s reasons=%s", request.post_id, request.step, list(decision.reasons))
        return reply(403, {"code": "denied", "reasons": list(decision.reasons)}, nonce)

    @app.post("/policy/admit")
    async def admit(request: Request) -> Response:
        declared = request.headers.get("content-length", "0")
        if not (declared.isascii() and declared.isdigit()) or int(declared) > MAX_BODY_BYTES:
            return reply(413, {"code": "too_large", "reasons": ["body too large"]})
        # Not request.body(): a chunked request has no Content-Length, and nothing is authenticated yet, so the
        # cap must hold while the bytes arrive, not after they were all buffered.
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return reply(413, {"code": "too_large", "reasons": ["body too large"]})
        return await run_in_threadpool(handle, request.headers, bytes(body))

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
    with Store(db) as store:
        store.migrate()
    return create_app(db_path=db, tenants=tenants, secret=secret)
