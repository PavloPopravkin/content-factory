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

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..models import Role
from ..shabbat import baseline
from ..storage import Store
from .auth import AdminContext, AuthSettings, router as auth_router, utc_now
from . import i18n, screens, views

LOG = logging.getLogger(__name__)

# PLAN-PLATFORM 6.2: who opens which screen. A role is the Member's own. `admin` does not imply `approver`:
# approval of a commerce post is given only by the designated approver (7.2).
TENANT_SCREENS: dict[str, frozenset[Role]] = {
    "inbox": frozenset({Role.ADMIN}),
    "library": frozenset({Role.ADMIN}),
    "plan": frozenset({Role.ADMIN, Role.APPROVER}),
    "approvals": frozenset({Role.APPROVER}),
    "policy": frozenset({Role.ADMIN}),
    "channels": frozenset({Role.ADMIN}),
    "journal": frozenset({Role.ADMIN}),
    "members": frozenset({Role.ADMIN}),
    "health": frozenset({Role.ADMIN}),
}
PLATFORM_SCREENS = ("bots", "tenants")


def content_security_policy(img_hosts: tuple[str, ...] = ()) -> str:
    """`img_hosts` are origins already checked by `views.image_origins`; they only widen img-src."""
    images = " ".join(("'self'", "data:", *img_hosts))
    return ("frame-ancestors 'self'; default-src 'none'; script-src 'self'; style-src 'self'; "
            f"img-src {images}; media-src 'self'; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'")


CSP = content_security_policy()


def create_app(db_path: str | Path, settings: AuthSettings, *, policy_app: FastAPI | None = None,
               clock: Callable[[], datetime] = utc_now, img_hosts: str | tuple[str, ...] = ()) -> FastAPI:
    """Build the app. `policy_app` is T1.5's own application (`content_factory.api.policy.create_app`; it serves
    `POST /policy/admit` with its own request signature). It is mounted whole, after every admin route, so its
    configuration, errors and responses stay its own. Without it nothing answers on `/policy/*`, which the Postiz
    guard reads as deny (7.5 item 6).

    `img_hosts` (env CF_ADMIN_IMG_HOSTS) lists the https origins whose photos the plan may show as thumbnails. The
    visitor's browser loads them; this process never fetches them. Empty keeps img-src at 'self' data:."""
    img_hosts = views.image_origins(img_hosts)
    csp = content_security_policy(img_hosts)
    path = Path(db_path)
    baseline()  # an installation without its Shabbat places file does not start
    i18n.validate_catalogs()  # a broken text catalog neither
    # Fail at start, not on the first click: the admin tables come from migration 010.
    if not path.is_file():
        raise RuntimeError(f"factory database {path} does not exist; run `cf db migrate` first")
    with Store(path) as store:
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='admin_session'").fetchone() is None:
            raise RuntimeError("admin tables are missing; run `cf db migrate`")
    # No generated docs: this app sits behind the public domain and its schema is not a public contract.
    app = FastAPI(title="content-factory", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.admin = AdminContext(db_path=path, settings=settings, clock=clock)
    app.state.img_hosts = img_hosts

    @app.middleware("http")
    async def admin_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/cf"):
            # Pages embed per-user data and may carry a one-time token in the URL: keep both out of caches and
            # Referer, and let only the Postiz page on our own origin frame them.
            response.headers["Cache-Control"] = ("public, max-age=3600" if request.url.path.startswith("/cf/static/")
                                                 else "no-store")
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = csp
            if "HX-Request" not in response.headers.get("Vary", ""):
                response.headers.add_vary_header("HX-Request")
        return response

    app.include_router(auth_router)
    app.include_router(screens.screen_router())
    app.add_exception_handler(StarletteHTTPException, screens.error_response)
    app.mount("/cf/static", StaticFiles(directory=Path(__file__).with_name("static")), name="admin_static")
    if policy_app is not None:
        app.mount("/", policy_app)
    return app


def app_from_env() -> FastAPI:
    """Entrypoint for `uvicorn content_factory.admin.app:app_from_env --factory`."""
    # Checked before anything else starts: a bad origin list is a configuration error, not a page error.
    img_hosts = views.image_origins(os.environ.get(views.IMG_HOSTS_ENV, ""))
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
                      policy_app=policy_app, img_hosts=img_hosts)
