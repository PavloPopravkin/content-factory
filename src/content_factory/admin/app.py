"""The factory's HTTP process: the policy API for the Postiz guard plus the admin pages (PLAN-PLATFORM 3, 6, 7.5).

Caddy proxies `/cf/*` here and the policy API is reached by the guard over the internal network. The two surfaces
authenticate differently on purpose: the policy API checks its own request signature (T1.5), the admin pages use
the session from `auth.py`. Neither relies on the other.
"""
from collections.abc import Callable
from datetime import datetime
import importlib
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ..models import Role
from ..storage import Store
from .auth import AdminContext, AuthSettings, Session, require_platform_admin, require_roles, router as auth_router, utc_now

LOG = logging.getLogger(__name__)

# PLAN-PLATFORM 6.2: who opens which screen. A role is the Member's own. `admin` does not imply `approver`:
# approval of a commerce post is given only by the designated approver (7.2).
TENANT_SCREENS: dict[str, frozenset[Role]] = {
    "inbox": frozenset({Role.ADMIN}),
    "library": frozenset({Role.ADMIN}),
    "plan": frozenset({Role.ADMIN, Role.APPROVER}),
    "approvals": frozenset({Role.APPROVER}),
    "policy": frozenset({Role.ADMIN}),
    "journal": frozenset({Role.ADMIN}),
    "health": frozenset({Role.ADMIN}),
}
PLATFORM_SCREENS = ("bots", "tenants")


def screen_router() -> APIRouter:
    """One route per screen with its access rule attached. The body is a stub until the pages (T5.2) replace it."""
    router = APIRouter(prefix="/cf")

    def tenant_screen(name: str, roles: frozenset[Role]) -> None:
        @router.get(f"/{name}", name=f"screen_{name}")
        def page(session: Session = Depends(require_roles(*roles))) -> JSONResponse:
            return JSONResponse({"screen": name, "tenant": session.tenant_slug, "role": session.role.value})

    def platform_screen(name: str) -> None:
        @router.get(f"/{name}", name=f"screen_{name}")
        def page(session: Session = Depends(require_platform_admin)) -> JSONResponse:
            return JSONResponse({"screen": name})

    for name, roles in TENANT_SCREENS.items():
        tenant_screen(name, roles)
    for name in PLATFORM_SCREENS:
        platform_screen(name)
    return router


def create_app(db_path: str | Path, settings: AuthSettings, *, policy_app: FastAPI | None = None,
               clock: Callable[[], datetime] = utc_now) -> FastAPI:
    """Build the app. `policy_app` is T1.5's own application (`content_factory.api.policy.create_app`; it serves
    `POST /policy/admit` with its own request signature). It is mounted whole, after every admin route, so its
    configuration, errors and responses stay its own. Without it nothing answers on `/policy/*`, which the Postiz
    guard reads as deny (7.5 item 6)."""
    path = Path(db_path)
    # Fail at start, not on the first click: the admin tables come from migration 010.
    if not path.is_file():
        raise RuntimeError(f"factory database {path} does not exist; run `cf db migrate` first")
    with Store(path) as store:
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='admin_session'").fetchone() is None:
            raise RuntimeError("admin tables are missing; run `cf db migrate`")
    # No generated docs: this app sits behind the public domain and its schema is not a public contract.
    app = FastAPI(title="content-factory", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.admin = AdminContext(db_path=path, settings=settings, clock=clock)

    @app.middleware("http")
    async def admin_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/cf"):
            # Pages embed per-user data and may carry a one-time token in the URL: keep both out of caches and
            # Referer, and let only the Postiz page on our own origin frame them.
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        return response

    app.include_router(auth_router)
    app.include_router(screen_router())
    if policy_app is not None:
        app.mount("/", policy_app)
    return app


def app_from_env() -> FastAPI:
    """Entrypoint for `uvicorn content_factory.admin.app:app_from_env --factory`."""
    policy_app = None
    try:
        policy = importlib.import_module("content_factory.api.policy")
    except ModuleNotFoundError as exc:
        if exc.name not in ("content_factory.api", "content_factory.api.policy"):
            raise
        LOG.warning("content_factory.api.policy is not installed: /policy/* will not answer")
    else:
        # Its own entrypoint reads its own settings (secret, tenants) and refuses a bad configuration at start.
        policy_app = policy.app_from_env()
    return create_app(os.environ.get("CF_DB", ".cf/content_factory.sqlite3"), AuthSettings.from_env(),
                      policy_app=policy_app)
