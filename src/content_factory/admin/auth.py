"""Sign-in for the admin pages that Postiz embeds in an iframe (PLAN-PLATFORM 6.1 п.3, changelog H12).

The Postiz fork mints a 60 second HS256 token for the logged-in user and organisation. This module trades it once
for a server-side session bound to the tenant that owns that organisation. Postiz proves only WHO the user is and
WHICH organisation they are in; what they may do comes from our own Member row, re-read on every request, so
removing a link, changing a role or moving an organisation takes effect on the next click.

Fail-closed: anything unexpected (bad token, missing tables, database error) ends in a refusal, never a session.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Mapping

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from ..models import Member, Role
from ..storage import Store, utc_text

LOG = logging.getLogger(__name__)

COOKIE = "cf_session"
CSRF_HEADER = "X-CF-CSRF"
COOKIE_PATH = "/cf"
DEFAULT_ISSUER = "postiz-cf"
DEFAULT_AUDIENCE = "content-factory"
MAX_TOKEN_AGE = 60  # seconds from iat to exp: the plan's "JWT на 60 секунд", enforced here, not only by the minter
LEEWAY = 5  # seconds of clock skew tolerated between the Postiz host and this one
MAX_TOKEN_CHARS = 4096
MIN_SECRET_BYTES = 32
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")
NEXT_PATH = re.compile(r"/cf/[A-Za-z0-9_/-]*")
DEFAULT_NEXT = "/cf/plan"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
REQUIRED_CLAIMS = ("exp", "iat", "sub", "org", "jti", "aud", "iss")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuthError(Exception):
    """A refusal with the HTTP status to report. The reason is for the log, the client gets a fixed sentence."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class AuthSettings:
    """Shared secret with the Postiz fork and the platform administrators, who are not tenant members."""
    jwt_secret: bytes = field(repr=False)
    issuer: str = DEFAULT_ISSUER
    audience: str = DEFAULT_AUDIENCE
    session_ttl: timedelta = timedelta(hours=8)
    cookie_secure: bool = True
    # Postiz user ids of platform administrators. Deliberately a process setting, not a table a tenant editor or
    # an organisation's own SUPERADMIN could reach (H12: platform admin is separate from the organisation's roles).
    platform_admins: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if len(self.jwt_secret) < MIN_SECRET_BYTES:
            raise ValueError(f"admin JWT secret must be at least {MIN_SECRET_BYTES} bytes")
        if self.session_ttl <= timedelta(0):
            raise ValueError("session_ttl must be positive")
        if not self.issuer or not self.audience:
            raise ValueError("issuer and audience must not be empty")
        bad = sorted(u for u in self.platform_admins if not IDENT.fullmatch(u))
        if bad:
            raise ValueError(f"invalid platform admin ids: {bad}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "AuthSettings":
        secret = env.get("CF_ADMIN_JWT_SECRET", "")
        if not secret:
            raise ValueError("CF_ADMIN_JWT_SECRET is required: the admin pages cannot start without it")
        admins = frozenset(u.strip() for u in env.get("CF_PLATFORM_ADMINS", "").split(",") if u.strip())
        # Plain HTTP is for a local stand only; anything but an explicit "0"/"false" keeps the Secure attribute.
        secure = env.get("CF_ADMIN_COOKIE_SECURE", "1").strip().lower() not in ("0", "false")
        return cls(jwt_secret=secret.encode(), cookie_secure=secure, platform_admins=admins)


@dataclass(frozen=True)
class AdminContext:
    db_path: Path
    settings: AuthSettings
    clock: Callable[[], datetime] = utc_now


@dataclass(frozen=True)
class Session:
    """The caller as the factory sees them right now. Handlers take the tenant from here and from nowhere else."""
    tenant_slug: str | None
    postiz_org_id: str
    postiz_user_id: str
    member: Member | None
    platform_admin: bool
    csrf: str
    expires_at: datetime

    @property
    def role(self) -> Role | None:
        return self.member.role if self.member else None


@dataclass(frozen=True)
class Claims:
    user: str
    org: str
    jti: str
    expires_at: datetime


def _text(claim: str, value: object) -> str:
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        raise AuthError(401, f"claim {claim} is not a valid id")
    return value


def _seconds(claim: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AuthError(401, f"claim {claim} is not a number")
    return float(value)


def verify_token(settings: AuthSettings, token: str, now: datetime) -> Claims:
    """Check signature, issuer, audience and the 60 second lifetime. Role-like claims are never read."""
    if not token or len(token) > MAX_TOKEN_CHARS:
        raise AuthError(401, "token missing or too long")
    try:
        # Time claims are checked below against the injected clock; PyJWT would use the host clock. The algorithm
        # list pins HS256, so "none" and any other algorithm in the header are refused.
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience=settings.audience,
                             issuer=settings.issuer,
                             options={"require": list(REQUIRED_CLAIMS), "verify_exp": False, "verify_iat": False,
                                      "verify_nbf": False})
    except jwt.PyJWTError as exc:
        raise AuthError(401, f"token rejected: {type(exc).__name__}") from exc
    issued, expires = _seconds("iat", payload["iat"]), _seconds("exp", payload["exp"])
    moment = now.timestamp()
    if expires <= issued or expires - issued > MAX_TOKEN_AGE:
        raise AuthError(401, "token lifetime is not within 60 seconds")
    if moment > expires + LEEWAY:
        raise AuthError(401, "token expired")
    if issued > moment + LEEWAY:
        raise AuthError(401, "token issued in the future")
    if "nbf" in payload and _seconds("nbf", payload["nbf"]) > moment + LEEWAY:
        raise AuthError(401, "token not yet valid")
    return Claims(user=_text("sub", payload["sub"]), org=_text("org", payload["org"]),
                  jti=_text("jti", payload["jti"]), expires_at=datetime.fromtimestamp(expires, timezone.utc))


# --- persistence ------------------------------------------------------------------------------------------

def session_hash(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()


def tenant_for_org(store: Store, org: str) -> str | None:
    row = store.db.execute("SELECT tenant_slug FROM tenant WHERE postiz_org_id=?", (org,)).fetchone()
    return row[0] if row else None


def member_for(store: Store, tenant: str, postiz_user_id: str) -> Member | None:
    row = store.db.execute("""SELECT m.* FROM member_postiz_user l
        JOIN member m ON m.tenant_slug=l.tenant_slug AND m.id=l.member_id
        WHERE l.tenant_slug=? AND l.postiz_user_id=?""", (tenant, postiz_user_id)).fetchone()
    return Member.model_validate({k: row[k] for k in Member.model_fields}) if row else None


def link_postiz_user(store: Store, tenant: str, member_id: str, postiz_user_id: str) -> None:
    """Say that this Postiz user is this tenant's member. Run by an operator; no HTTP route reaches it."""
    if not IDENT.fullmatch(postiz_user_id):
        raise ValueError("postiz_user_id must be a plain id without spaces")
    store.get_member(tenant, member_id)  # raises for a member of another tenant or none at all
    try:
        with store.db:
            store.db.execute("INSERT INTO member_postiz_user VALUES(?,?,?,?)",
                             (tenant, postiz_user_id, member_id, utc_text(utc_now())))
            store._event(tenant, "postiz_user_linked", details={"member_id": member_id, "postiz_user_id": postiz_user_id})
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"cannot link Postiz user {postiz_user_id!r} to member {member_id}: {exc}") from exc


def unlink_postiz_user(store: Store, tenant: str, postiz_user_id: str) -> None:
    with store.db:
        removed = store.db.execute("DELETE FROM member_postiz_user WHERE tenant_slug=? AND postiz_user_id=?",
                                   (tenant, postiz_user_id)).rowcount
        if removed:
            store._event(tenant, "postiz_user_unlinked", details={"postiz_user_id": postiz_user_id})


def _burn(store: Store, claims: Claims, now: datetime) -> None:
    """Spend the token's jti in its own transaction, so a refusal later does not hand the token back."""
    keep_until = claims.expires_at + timedelta(seconds=LEEWAY)
    try:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            store.db.execute("DELETE FROM admin_token_use WHERE expires_at < ?", (utc_text(now - timedelta(minutes=1)),))
            store.db.execute("INSERT INTO admin_token_use VALUES(?,?)", (claims.jti, utc_text(keep_until)))
    except sqlite3.IntegrityError as exc:
        raise AuthError(401, "token already used") from exc


def _revoke(store: Store, digest: str, now: datetime) -> None:
    with store.db:
        store.db.execute("UPDATE admin_session SET revoked_at=? WHERE session_hash=? AND revoked_at IS NULL",
                         (utc_text(now), digest))


def sign_in(store: Store, settings: AuthSettings, token: str, now: datetime) -> tuple[str, Session]:
    """Exchange a Postiz token for a session cookie value and the session it opens."""
    claims = verify_token(settings, token, now)
    _burn(store, claims, now)
    tenant = tenant_for_org(store, claims.org)
    member = member_for(store, tenant, claims.user) if tenant else None
    platform_admin = claims.user in settings.platform_admins
    if member is None and not platform_admin:
        if tenant:
            with store.db:
                store._event(tenant, "admin_login_denied",
                             details={"postiz_user_id": claims.user, "reason": "not a member of the tenant"})
        raise AuthError(403, "no access to this organisation" if tenant else "organisation is not a tenant")
    cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    expires = now + settings.session_ttl
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store.db.execute("DELETE FROM admin_session WHERE expires_at < ?", (utc_text(now - timedelta(days=1)),))
        store.db.execute("INSERT INTO admin_session VALUES(?,?,?,?,?,?,?,NULL)",
                         (session_hash(cookie), tenant, claims.org, claims.user, csrf, utc_text(now), utc_text(expires)))
        if tenant:
            store._event(tenant, "admin_login",
                         details={"postiz_user_id": claims.user, "member_id": member.id if member else None,
                                  "role": member.role.value if member else None, "platform_admin": platform_admin})
    return cookie, Session(tenant, claims.org, claims.user, member, platform_admin, csrf, expires)


def load_session(store: Store, settings: AuthSettings, cookie: str | None, now: datetime) -> Session:
    """Rebuild the caller's rights from current data. A session whose basis is gone is revoked, not just refused."""
    if not cookie or len(cookie) > 256:
        raise AuthError(401, "no session")
    digest = session_hash(cookie)
    row = store.db.execute("SELECT * FROM admin_session WHERE session_hash=?", (digest,)).fetchone()
    if row is None or row["revoked_at"] is not None or datetime.fromisoformat(row["expires_at"]) <= now:
        raise AuthError(401, "session unknown, revoked or expired")
    tenant = tenant_for_org(store, row["postiz_org_id"])
    member = member_for(store, tenant, row["postiz_user_id"]) if tenant else None
    platform_admin = row["postiz_user_id"] in settings.platform_admins
    if tenant != row["tenant_slug"] or (member is None and not platform_admin):
        _revoke(store, digest, now)
        raise AuthError(401, "organisation or membership changed since sign-in")
    return Session(tenant, row["postiz_org_id"], row["postiz_user_id"], member, platform_admin, row["csrf"],
                   datetime.fromisoformat(row["expires_at"]))


# --- FastAPI ----------------------------------------------------------------------------------------------

def _context(request: Request) -> AdminContext:
    return request.app.state.admin


def require_session(request: Request) -> Session:
    ctx = _context(request)
    try:
        # A Store is opened per call: sqlite connections stay in the thread that made them, and FastAPI runs
        # sync dependencies in a pool.
        with Store(ctx.db_path) as store:
            session = load_session(store, ctx.settings, request.cookies.get(COOKIE), ctx.clock())
    except AuthError as exc:
        LOG.info("admin request refused: %s", exc.reason)
        raise HTTPException(exc.status, "authentication required") from exc
    except Exception as exc:
        LOG.exception("admin authorization failed")
        raise HTTPException(503, "authorization unavailable") from exc
    if request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        if not hmac.compare_digest(sent.encode(), session.csrf.encode()):
            raise HTTPException(403, "missing or wrong CSRF token")
    return session


def require_roles(*roles: Role) -> Callable[..., Session]:
    """Dependency for a tenant screen. The role is the Member's own; Postiz roles and claims play no part."""
    allowed = frozenset(roles)

    def check(session: Session = Depends(require_session)) -> Session:
        if session.role not in allowed:
            raise HTTPException(403, "this role cannot open the page")
        return session
    return check


def require_platform_admin(session: Session = Depends(require_session)) -> Session:
    if not session.platform_admin:
        raise HTTPException(403, "platform administrators only")
    return session


router = APIRouter(prefix=COOKIE_PATH)


@router.get("/auth")
def auth(request: Request, token: str = "", next: str = DEFAULT_NEXT) -> Response:
    """Entry point of the iframe: `/cf/auth?token=<jwt>&next=/cf/plan`. One use per token."""
    if not NEXT_PATH.fullmatch(next):
        raise HTTPException(400, "next must be a path under /cf/")
    ctx = _context(request)
    try:
        with Store(ctx.db_path) as store:
            cookie, session = sign_in(store, ctx.settings, token, ctx.clock())
    except AuthError as exc:
        LOG.info("admin sign-in refused: %s", exc.reason)
        raise HTTPException(exc.status, "authentication required" if exc.status == 401 else "access denied") from exc
    except Exception as exc:
        LOG.exception("admin sign-in failed")
        raise HTTPException(503, "authorization unavailable") from exc
    response = RedirectResponse(next, status_code=303)
    response.set_cookie(COOKIE, cookie, max_age=int(ctx.settings.session_ttl.total_seconds()), path=COOKIE_PATH,
                        secure=ctx.settings.cookie_secure, httponly=True, samesite="lax")
    return response


@router.get("/session")
def whoami(session: Session = Depends(require_session)) -> JSONResponse:
    """What the pages need to know about the caller, including the token to send as X-CF-CSRF on writes."""
    return JSONResponse({"tenant": session.tenant_slug, "role": session.role.value if session.role else None,
                         "platform_admin": session.platform_admin, "csrf": session.csrf,
                         "display_name": session.member.display_name if session.member else None,
                         "expires_at": utc_text(session.expires_at)})


@router.post("/logout", status_code=204)
def logout(request: Request, session: Session = Depends(require_session)) -> Response:
    ctx = _context(request)
    with Store(ctx.db_path) as store:
        _revoke(store, session_hash(request.cookies[COOKIE]), ctx.clock())
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path=COOKIE_PATH)
    return response
