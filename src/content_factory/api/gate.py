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

from fastapi import FastAPI, Request, Response

from .. import postiz_gate
from ..config import Tenant, load_tenant
from ..shabbat import baseline

log = logging.getLogger("content_factory.policy")

GATE_PATH = "/policy/gate"
GATE_HEADERS = ("X-Forwarded-Method", "X-Forwarded-Host", "X-Forwarded-Uri")  # Caddy writes them, one of each
TENANTS_ENV = "CF_TENANTS_ROOT"
EXPECTED_ENV = "CF_GATE_TENANTS"  # the tenants of the release, comma separated
HOST = re.compile(r"[a-z0-9.-]+(:[0-9]{1,5})?")


def answer(request: Request, tenants: Iterable[Tenant], clock: Callable[[], datetime]) -> Response:
    """204 lets the request through, everything else is 503. Reads three headers, never a cookie or a body."""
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
    everyone = list(tenants)
    baseline()  # an installation without its places file does not start
    # No slash redirects: a 307 is one more answer that is neither "yes" nor "no".
    app = FastAPI(title="content-factory postiz gate", docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)

    @app.get(GATE_PATH)
    def gate(request: Request) -> Response:
        return answer(request, everyone, clock)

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
    return create_app(tenants=tenants)
