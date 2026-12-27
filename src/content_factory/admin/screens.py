"""HTML routes use the existing authorization and approval contracts without adding writers."""
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, Response
from jinja2 import Environment, FileSystemLoader, StrictUndefined, pass_context, select_autoescape
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..models import Role, Slot
from ..storage import ApprovalDenied, ApprovalError, Store, Via
from . import i18n, views
from .auth import COOKIE, Session, load_session, require_platform_admin, require_roles

LOG = logging.getLogger(__name__)
MAX_APPROVE_BODY = 4096
ICONS = {"inbox": "tray", "library": "images", "plan": "calendar-blank", "approvals": "check-circle",
         "policy": "shield-check", "channels": "broadcast", "journal": "notebook", "members": "users",
         "health": "heartbeat", "bots": "robot", "tenants": "buildings"}
ENV = Environment(loader=FileSystemLoader(Path(__file__).with_name("pages")),
                  autoescape=select_autoescape(default=True), undefined=StrictUndefined)


# What a template says comes from the catalogs, in the language of its own context: `lang` is set by `common()` for
# each request, and a page rendered without it fails with KeyError.
@pass_context
def text(context: Any, key: str, /, **params: object) -> str:
    return i18n.t(context["lang"], key, **params)


@pass_context
def word(context: Any, group: str, code: object) -> str:
    return i18n.word(context["lang"], group, code)


@pass_context
def reason(context: Any, raw: object) -> str:
    return i18n.reason(context["lang"], raw)


@pass_context
def day(context: Any, value: date) -> str:
    return i18n.day_text(context["lang"], value)


@pass_context
def weekday(context: Any, value: date) -> str:
    return i18n.weekday(context["lang"], value)


@pass_context
def month(context: Any, value: date) -> str:
    return i18n.month(context["lang"], value)


@pass_context
def filesize(context: Any, size: int | None) -> str:
    if size is None:
        return text(context, "size.unknown")
    for power, unit in ((3, "gib"), (2, "mib"), (1, "kib")):
        if size >= 1024 ** power:
            return f"{size / 1024 ** power:.1f} {word(context, 'size', unit)}"
    return f"{size} {word(context, 'size', 'b')}"


@pass_context
def local(context: Any, dt: datetime | str | None, tz: str | None = None) -> str:
    value = views.moment(dt)
    if value is None:
        return text(context, "common.none")
    tenant = context.get("tenant")
    try:
        target = ZoneInfo(tz or (tenant.timezone if tenant else "UTC"))
    except (ValueError, KeyError):
        target = ZoneInfo("UTC")
    return i18n.local_text(context["lang"], value.astimezone(target))


@pass_context
def utc(context: Any, dt: datetime | str | None) -> str:
    value = views.moment(dt)
    return i18n.utc_text(context["lang"], value) if value else text(context, "common.none")


@pass_context
def ago(context: Any, dt: datetime | str | None, now: datetime) -> str:
    value = views.moment(dt)
    if value is None:
        return text(context, "ago.never")
    seconds = max(0, int((now-value).total_seconds()))
    if seconds < 60:
        return text(context, "ago.now")
    if seconds < 3600:
        return text(context, "ago.minutes", n=seconds//60)
    if seconds < 86400:
        return text(context, "ago.hours", n=seconds//3600)
    return text(context, "ago.days", n=seconds//86400)


def excerpt(text: object, n: int = 90) -> str:
    value = str(text or "")
    return value if len(value) <= n else value[:max(0, n-1)] + "…"


ENV.globals.update(t=text, word=word)
ENV.filters.update(filesize=filesize, local=local, utc=utc, short=lambda value, n=10: str(value or "")[:n], ago=ago, excerpt=excerpt,
                   reason=reason, day=day, weekday=weekday, month=month,
                   state_class=lambda state: f"st-{re.sub(r'[^a-z0-9_-]', '-', str(state).lower())}")


def common(request: Request, session: Session | None, screen: str, store: Store) -> dict[str, Any]:
    from .app import PLATFORM_SCREENS, TENANT_SCREENS

    now = request.app.state.admin.clock().astimezone(timezone.utc)
    data = views.tenant_data(store, session.tenant_slug) if session and session.tenant_slug else None
    names = [name for name, roles in TENANT_SCREENS.items() if session and session.role in roles]
    if session and session.platform_admin:
        names.extend(PLATFORM_SCREENS)
    lang = views.language(data)
    nav = [{"name": name, "label": i18n.word(lang, "screen", name), "icon": ICONS[name], "href": f"/cf/{name}", "active": name == screen}
           for name in names]
    fragment = (request.headers.get("HX-Request", "").lower() == "true"
                and request.headers.get("HX-History-Restore-Request", "").lower() != "true")
    return {"lang": lang, "session": session, "screen": screen, "tenant": data["summary"] if data else None,
            "nav": nav, "now": now, "banner": views.banner(now, data), "tenant_data": data,
            "layout": "_fragment.html" if fragment else "base.html"}


def render(template: str, context: dict[str, Any], status: int = 200, *, panel: bool = False,
           trigger: str | None = None) -> HTMLResponse:
    headers = {"Vary": "HX-Request"}
    if panel:
        headers["X-CF-Fragment"] = "1"
    if trigger:
        headers["HX-Trigger"] = trigger  # admin.js reacts to it; the page works without it
    return HTMLResponse(ENV.get_template(template).render(**context), status_code=status, headers=headers)


async def error_response(request: Request, exc: StarletteHTTPException) -> Response:
    """The approve target must survive auth failures too, so every POST error stays a panel."""
    panel = request.method == "POST" and request.url.path.startswith("/cf/approvals/") and request.url.path.endswith("/approve")
    if not panel and ("text/html" not in request.headers.get("accept", "") or exc.status_code not in {401, 403, 404}):
        return await http_exception_handler(request, exc)
    session = getattr(request.state, "admin_session", None)
    with Store(request.app.state.admin.db_path) as store:
        if session is None:
            try:
                ctx = request.app.state.admin
                session = load_session(store, ctx.settings, request.cookies.get(COOKIE), ctx.clock())
            except Exception:
                session = None
        context = common(request, session, "error", store)
    lang = context["lang"]
    message = (i18n.t(lang, "error.open_from_postiz") if exc.status_code == 401 else
               i18n.t(lang, "error.not_found") if exc.status_code == 404 else i18n.phrase(lang, "http", str(exc.detail)))
    if panel:
        context["approve"] = {"can_approve": False, "reason_not": message, "slot_version": None,
                              "content_hash": None, "slot_id": None, "message": None, "history": []}
        return render("_approve_panel.html", context, exc.status_code, panel=True)
    return render("error.html", {**context, "status": exc.status_code, "message": message}, exc.status_code)


def screen_router() -> APIRouter:
    from .app import PLATFORM_SCREENS, TENANT_SCREENS

    router = APIRouter(prefix="/cf")

    def add_screen(name: str) -> None:
        dependency = require_platform_admin if name in PLATFORM_SCREENS else require_roles(*TENANT_SCREENS[name])

        @router.get(f"/{name}", name=f"screen_{name}")
        def page(request: Request, session: Session = Depends(dependency)) -> HTMLResponse:
            request.state.admin_session = session
            with Store(request.app.state.admin.db_path) as store:
                context = common(request, session, name, store)
                slug, data, now = session.tenant_slug, context["tenant_data"], context["now"]
                query = request.query_params
                if name == "inbox":
                    model = views.inbox_view(store, slug, query)
                elif name == "library":
                    model = views.library_view(store, slug, query, now)
                elif name == "plan":
                    model = views.plan_view(store, slug, data, query, now, request.app.state.img_hosts)
                elif name == "approvals":
                    model = views.approvals_view(store, slug, data, now, request.app.state.img_hosts)
                elif name == "policy":
                    model = views.policy_view(store, slug, data, now)
                elif name == "channels":
                    model = views.channels_view(store, slug, data, now)
                elif name == "journal":
                    model = views.journal_view(store, slug, query)
                elif name == "members":
                    model = views.members_view(store, slug, context["lang"])
                elif name == "health":
                    model = views.health_view(store, slug, data, now)
                elif name == "bots":
                    model = views.bots_view(store, now)
                else:
                    model = views.tenants_view(store, now)
                return render(f"{name}.html", {**context, **model})

    for name in (*TENANT_SCREENS, *PLATFORM_SCREENS):
        add_screen(name)

    def detail_route(path: str, screen: str, roles: tuple[Role, ...]) -> None:
        @router.get(path)
        def detail(request: Request, slot_id: str, session: Session = Depends(require_roles(*roles))) -> HTMLResponse:
            request.state.admin_session = session
            with Store(request.app.state.admin.db_path) as store:
                slot = get_slot(store, session, slot_id)
                context = common(request, session, screen, store)
                model = views.slot_detail(store, session, slot, context["tenant_data"], context["now"],
                                          request.app.state.img_hosts)
                return render("slot.html", {**context, **model})

    detail_route("/plan/{slot_id}", "plan", (Role.ADMIN, Role.APPROVER))
    detail_route("/approvals/{slot_id}", "approvals", (Role.APPROVER,))

    @router.get("/media/{slot_id}/{asset_id}")
    def media(request: Request, slot_id: str, asset_id: str,
              session: Session = Depends(require_roles(Role.ADMIN, Role.APPROVER))) -> Response:
        """A local media file of one of this tenant's slots, so an approver can look at what is being approved.
        The slot comes from the session's tenant; a file that is not in that slot answers 404 like a missing one."""
        request.state.admin_session = session
        with Store(request.app.state.admin.db_path) as store:
            slot = get_slot(store, session, slot_id)
            try:
                asset = store.get_asset(session.tenant_slug, asset_id) if asset_id in slot.all_media_ids else None
            except ValueError:
                asset = None
        mime = views.served_type(asset) if asset else None
        if mime is None:
            raise HTTPException(404, "Page not found")
        return FileResponse(asset.source, media_type=mime, headers={"Content-Disposition": "inline"})

    @router.post("/approvals/{slot_id}/approve")
    async def approve(request: Request, slot_id: str, session: Session = Depends(require_roles(Role.APPROVER))) -> HTMLResponse:
        request.state.admin_session = session
        # Only the body is read on the event loop. Hashing the media and the SQLite writer lock can take seconds, and
        # this process also answers the Postiz guard's /policy/admit for every tenant: that work runs in a thread.
        form_type = request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/x-www-form-urlencoded"
        body: bytes | None = b""
        if form_type:
            received = bytearray()
            async for chunk in request.stream():
                received += chunk
                if len(received) > MAX_APPROVE_BODY:
                    received = None
                    break
            body = bytes(received) if received is not None else None
        return await run_in_threadpool(decide_approval, request, slot_id, session, form_type, body)

    return router


def decide_approval(request: Request, slot_id: str, session: Session, form_type: bool, body: bytes | None) -> HTMLResponse:
    """Everything after the body is read: the checks, the nonce and the one write. Runs in a worker thread, so the
    Store is opened and closed here."""
    ctx = request.app.state.admin
    with Store(ctx.db_path) as store:
        slot = get_slot(store, session, slot_id)
        context = common(request, session, "approvals", store)
        row = views.slot_row(store, session.tenant_slug, slot, context["tenant_data"], verify=True)
        lang = context["lang"]
        panel = views.approve_panel(store, session, row, lang)
        context["approve"] = panel

        def refuse(status: int, message: str) -> HTMLResponse:
            panel.update(can_approve=False, reason_not=message)
            return render("_approve_panel.html", context, status, panel=True)

        try:
            if not form_type:
                return refuse(415, i18n.t(lang, "approve.form_type"))
            if body is None:
                return refuse(413, i18n.t(lang, "approve.form_large"))
            try:
                fields = parse_qs(body.decode("ascii"), keep_blank_values=True, max_num_fields=8,
                                  encoding="ascii", errors="strict")
                if set(fields) != {"slot_version", "content_hash"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError("invalid fields")
                version = int(fields["slot_version"][0])
                fingerprint = fields["content_hash"][0]
                if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                    raise ValueError("invalid hash")
            except ValueError:
                return refuse(409, i18n.t(lang, "approve.form_invalid"))
            if version != slot.version or fingerprint != row["hash"]:
                return refuse(409, i18n.t(lang, "approve.changed"))
            if (slot.cancelled or slot.missed or row["approved"] or not row["required"] or row["hash"] is None
                    or not row["preview_ok"]):
                return refuse(409, panel["reason_not"] or i18n.t(lang, "approve.impossible"))
            actor = f"tg:{session.member.tg_user_id}"
            challenge = store.issue_approval_nonce(session.tenant_slug, slot_id,
                                                   expires_at=context["now"]+timedelta(minutes=10), at=context["now"])
            if challenge.slot_version != version or challenge.content_hash != fingerprint:
                return refuse(409, i18n.t(lang, "approve.changed"))
            store.approve(session.tenant_slug, slot_id, actor=actor, via=Via.ADMIN, nonce=challenge.nonce, clock=ctx.clock)
            refreshed = views.slot_detail(store, session, store.get_slot(session.tenant_slug, slot_id),
                                          context["tenant_data"], context["now"])
            panel.update(refreshed["approve"])
            panel.update(message=i18n.t(lang, "approve.done", name=session.member.display_name), history=refreshed["approvals"][:1])
            return render("_approve_panel.html", context, panel=True, trigger="cf:approved")
        except ApprovalDenied as exc:
            return refuse(403, i18n.t(lang, "approve.denied", detail=i18n.phrase(lang, "approval_error", str(exc))))
        except ApprovalError as exc:
            return refuse(409, i18n.t(lang, "approve.not_saved", detail=i18n.phrase(lang, "approval_error", str(exc))))
        except ValueError:
            return refuse(409, i18n.t(lang, "approve.not_saved_review"))
        except Exception:
            LOG.exception("admin approval failed")
            return refuse(503, i18n.t(lang, "approve.unavailable"))


def get_slot(store: Store, session: Session, slot_id: str) -> Slot:
    if store.db.execute("SELECT 1 FROM slot WHERE tenant_slug=? AND id=?", (session.tenant_slug, slot_id)).fetchone() is None:
        raise HTTPException(404, "Page not found")
    return store.get_slot(session.tenant_slug, slot_id)
