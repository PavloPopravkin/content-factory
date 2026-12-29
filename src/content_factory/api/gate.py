"""`GET /policy/gate` and nothing else: the process Caddy asks before every request to Postiz (OPS-3).

`answer` is the one implementation of the endpoint; policy.py serves it too. The app here needs no database, no secret
and no tenant with a Postiz organisation, so Postiz stays open to people while the rest of the factory is down or not
installed. The rules are in ../postiz_gate.py, the deploy in ops/postiz-gate/README.md.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock
import time

from fastapi import FastAPI, Request, Response

from .. import postiz_gate, shabbat
from ..config import Tenant, load_tenant

log = logging.getLogger("content_factory.policy")

GATE_PATH = "/policy/gate"
GATE_HEADERS = ("X-Forwarded-Method", "X-Forwarded-Host", "X-Forwarded-Uri")  # Caddy writes them, one of each
TENANTS_ENV = "CF_TENANTS_ROOT"
EXPECTED_ENV = "CF_GATE_TENANTS"  # the tenants of the release, comma separated
HOST = re.compile(r"[a-z0-9.-]+(:[0-9]{1,5})?")
REFUSAL_LINES = 30  # a minute, for each code


def _write_refusal(code: str, asked: str) -> None:
    # A warning on purpose. uvicorn configures only its own loggers, so this one has no handler, and then logging prints
    # warnings and above to stderr, which is the journal of the unit. An info line would be lost.
    log.warning("postiz gate: refused %s", f"{code} {asked}".rstrip())


def limited_refusals(now: Callable[[], float] = time.monotonic) -> Callable[[str, str], None]:
    """`_write_refusal` with a ceiling: after REFUSAL_LINES of one code in a minute the rest are only counted, and the
    next refusal of that code in a later minute writes the count. Each code has its own share, so a scan of odd paths
    cannot hide a `shabbat_unknown`. The codes are a fixed set, so the state does not grow."""
    lock = Lock()  # the endpoint runs in a thread pool
    seen: dict[str, tuple[float, int]] = {}  # code -> the minute of its last refusal, refusals in that minute

    def write(code: str, asked: str) -> None:
        with lock:
            minute = now() // 60
            last, count = seen.get(code, (minute, 0))
            if last != minute:
                if count > REFUSAL_LINES:
                    log.warning("postiz gate: refused %s: %d more were not written", code, count - REFUSAL_LINES)
                count = 0
            count += 1
            seen[code] = minute, count
            if count <= REFUSAL_LINES:
                _write_refusal(code, asked)
            elif count == REFUSAL_LINES + 1:
                log.warning("postiz gate: refused %s: over %d in a minute, the rest are counted", code, REFUSAL_LINES)
    return write


def answer(request: Request, tenants: Iterable[Tenant], clock: Callable[[], datetime],
           refused: Callable[[str, str], None] = _write_refusal) -> Response:
    """204 lets the request through, everything else is 503 and one call of `refused`: the code, then the method and the
    head of the path if they could be read. Reads three headers, never a cookie or a body."""
    try:
        values = [request.headers.getlist(name) for name in GATE_HEADERS]
        if any(len(value) != 1 for value in values):
            decision = postiz_gate.Decision(False, "bad_headers", "each X-Forwarded header is needed exactly once")
        else:
            # The platform window, as in admission.decide_context. A generator, so that `shabbat.check` does the
            # reading: a tenant whose places cannot be read is its `shabbat_unknown`.
            locations = (place for tenant in tenants for place in tenant.shabbat_locations)
            decision = postiz_gate.decide(*(value for [value] in values), clock(), locations)
    except Exception:
        log.exception("policy gate failed; answering deny")
        decision = postiz_gate.Decision(False, "internal_error", "internal_error")
    if decision.allow:
        response = Response(status_code=204)
    else:
        refused(decision.code, decision.asked)
        body = {"verdict": "deny", "allow": False, "code": decision.code, "reasons": [decision.reason]}
        response = Response(json.dumps(body, sort_keys=True, separators=(",", ":")).encode(), status_code=503,
                            media_type="application/json")
    response.headers["X-CF-Gate-Code"] = decision.code
    if decision.retry_after is not None:
        response.headers["Retry-After"] = str(decision.retry_after)
    return response


def load_tenants(root: Path) -> list[Tenant]:
    """Every tenant under `root`; one that does not load, or sits in a directory of another name, is a ValueError."""
    tenants = []
    for path in sorted(root.glob("*/tenant.yaml")):
        tenant = load_tenant(path)
        if tenant.slug != path.parent.name:
            raise ValueError(f"tenant slug {tenant.slug!r} differs from directory name {path.parent.name!r}")
        tenants.append(tenant)
    return tenants


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(*, tenants: Iterable[Tenant], clock: Callable[[], datetime] = _now) -> FastAPI:
    everyone, refused = list(tenants), limited_refusals()
    shabbat.baseline()  # an installation without its places file does not start
    # No slash redirects: a 307 is one more answer that is neither "yes" nor "no".
    app = FastAPI(title="content-factory postiz gate", docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)

    @app.get(GATE_PATH)
    def gate(request: Request) -> Response:
        return answer(request, everyone, clock, refused)

    return app


def app_from_env() -> FastAPI:
    """`uvicorn content_factory.api.gate:app_from_env --factory`. Bad configuration stops the start: a gate that starts
    without hosts refuses everything, one that starts without a tenant forgets its Shabbat places and opens too early.
    So the tenants are named in the environment, and the directories under the root must be exactly those."""
    hosts = postiz_gate._hosts()
    if not hosts:
        raise ValueError(f"{postiz_gate.HOSTS_ENV} is empty: every request to Postiz would be refused")
    if wrong := sorted(host for host in hosts if not HOST.fullmatch(host)):
        raise ValueError(f"{postiz_gate.HOSTS_ENV} takes host names without a scheme or a path, got {wrong}")
    root = os.environ.get(TENANTS_ENV, "")
    if not root:
        raise ValueError(f"{TENANTS_ENV} is not set")
    expected = {slug.strip() for slug in os.environ.get(EXPECTED_ENV, "").split(",")} - {""}
    if not expected:
        raise ValueError(f"{EXPECTED_ENV} is empty: a tenant lost from {root} would go unnoticed")
    tenants = load_tenants(Path(root))
    if missing := sorted(expected - {tenant.slug for tenant in tenants}):
        raise ValueError(f"no tenant under {root} for {missing}: their Shabbat places are unknown")
    if extra := sorted({path.name for path in Path(root).glob("*") if path.is_dir()} - expected):
        raise ValueError(f"{extra} under {root} are not in {EXPECTED_ENV}")
    # One decision on the real hosts and places: config.py accepts places that shabbat.py refuses, and one of them turns
    # every answer into a 503. /launches is an open route, so a start inside the window passes.
    now, places = _now(), [place for tenant in tenants for place in tenant.shabbat_locations]
    trial = postiz_gate.decide("GET", min(hosts), "/launches", now, places)
    if not trial.allow:
        raise ValueError(f"every request to Postiz would be refused: {trial.code}, {shabbat.check(now, places).reason}")
    return create_app(tenants=tenants)
