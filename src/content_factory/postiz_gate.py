"""The Postiz gate (OPS-3): may this request reach Postiz now? Asked by Caddy `forward_auth`, one call a request.

One table of routes and one function. `decide(method, host, uri, now, locations)` never raises; the HTTP side is
`GET /policy/gate` in api/gate.py. Contract and deploy notes: docs/policy-api.md. The table serves two versions of
Postiz at once: the fork (v2.26.0) and prod (v2.31.0).

* The Shabbat window is the union of the platform baseline and `locations`, the places of every tenant.
* Outside the window every well-formed request passes, a route missing from the table too: that one
  carries the code `route_unlisted`, so it is seen before the next window. Inside, only the classes of `OPEN` pass.
* A request that cannot be read in exactly one way is refused at any time. nginx of the fork decodes and normalises the
  path before it picks a location, so `/api/%6dedia` or `/uploads/../api/x` would reach another route than the one
  judged here.
* The query is never returned or logged: Postiz puts tokens there (`?loggedAuth=`). One thing is asked of it: the key
  `org` (an invitation) makes any open route a write, because proxy.ts of both versions answers it with its own
  `POST /user/join-org`, past Caddy.
* When several rows fit one path, the one without parameters wins (Postiz declares those first), then a closed one.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import logging
import math
import os
import re
from typing import Any
from urllib.parse import parse_qsl

from . import shabbat

log = logging.getLogger("content_factory.postiz_gate")

HOSTS_ENV = "CF_POSTIZ_HOSTS"  # comma separated public hosts of Postiz, a port only if clients send one


class Route(StrEnum):
    READ = "read"          # a page of the UI, or a GET behind it that stays in the database
    STATIC = "static"      # files
    PREVIEW = "preview"    # the public preview of a post
    INTAKE = "intake"      # passive webhook: journal and answer, nothing leaves
    WRITE = "write"        # changes or computes something here
    OUTBOUND = "outbound"  # calls, or may call, a provider, Stripe, mail, storage, Temporal or a URL; connecting too
    AGENT = "agent"        # LLM, copilot, MCP and its widgets
    API = "api"            # local reads by API clients, not by the UI


OPEN = frozenset({Route.READ, Route.STATIC, Route.PREVIEW, Route.INTAKE})

# class, method (`*` = any), path as the client sends it. `:name` is one segment, a final `*` is one segment or more.
# Rows under /api are the controller routes of both versions (tests/fixtures/postiz_routes*.json, one row each), except
# the mounts at the end of the table. A row is open only if the route is harmless in both. HEAD is judged as GET.
TABLE = """
read      GET     /api
read      GET     /api/admin/errors
read      GET     /api/admin/errors/platforms
read      GET     /api/admin/stats
outbound  GET     /api/analytics/:integration
outbound  GET     /api/analytics/:integration/posts
outbound  GET     /api/analytics/post/:postId
read      GET     /api/announcements
write     POST    /api/announcements
write     DELETE  /api/announcements/:id
outbound  POST    /api/auth/activate                         # newsletter sign-up
read      GET     /api/auth/attribution
read      GET     /api/auth/can-register
outbound  GET     /api/auth/farcaster/signer
outbound  POST    /api/auth/farcaster/signer
outbound  POST    /api/auth/forgot
write     POST    /api/auth/forgot-return
write     POST    /api/auth/login                            # with a provider: outbound
outbound  GET     /api/auth/oauth-mobile-callback            # only a redirect, but a step of OAuth
outbound  GET     /api/auth/oauth/:provider
outbound  POST    /api/auth/oauth/:provider/exists
outbound  POST    /api/auth/oauth/:provider/redirect
outbound  POST    /api/auth/register
outbound  POST    /api/auth/resend-activation
read      GET     /api/automations
outbound  POST    /api/automations                           # subscribes the channel to webhooks
write     DELETE  /api/automations/:id
read      GET     /api/automations/:id
outbound  PUT     /api/automations/:id
outbound  PUT     /api/automations/:id/activate
read      GET     /api/automations/post/:id
read      GET     /api/automations/types
read      GET     /api/autopost
outbound  POST    /api/autopost
write     DELETE  /api/autopost/:id
outbound  PUT     /api/autopost/:id
outbound  POST    /api/autopost/:id/active
outbound  POST    /api/autopost/send
read      GET     /api/billing
write     POST    /api/billing/add-subscription
outbound  POST    /api/billing/apply-coupon
outbound  POST    /api/billing/apply-discount
outbound  POST    /api/billing/cancel
outbound  POST    /api/billing/cancel-coupon
outbound  POST    /api/billing/cancel-subscription
outbound  GET     /api/billing/charges
outbound  POST    /api/billing/chatbase-refund
outbound  GET     /api/billing/chatbase-refund/preview
outbound  GET     /api/billing/check-discount
outbound  GET     /api/billing/check/:id
outbound  GET     /api/billing/coupon-info
read      GET     /api/billing/credits-usage
outbound  POST    /api/billing/embedded
outbound  POST    /api/billing/finish-trial
write     POST    /api/billing/grant-credits
read      GET     /api/billing/granted-credits
outbound  GET     /api/billing/invoices
read      GET     /api/billing/is-trial-finished
outbound  GET     /api/billing/portal
outbound  POST    /api/billing/prorate
outbound  POST    /api/billing/refund-charges
outbound  GET     /api/billing/renewal
outbound  POST    /api/billing/subscribe
outbound  POST    /api/billing/sync
read      GET     /api/clipping
outbound  POST    /api/clipping
agent     GET     /api/clipping-widget/status
outbound  GET     /api/clipping/:id                          # a stale one: removes files from storage, refunds
agent     GET     /api/copilot/:thread/list
agent     POST    /api/copilot/agent
agent     POST    /api/copilot/chat
agent     GET     /api/copilot/credits
agent     GET     /api/copilot/list
write     POST    /api/enterprise/create-user
write     POST    /api/enterprise/delete-channel
outbound  POST    /api/enterprise/url
read      GET     /api/factory/token                         # signs a JWT here, the /factory pages need it
write     DELETE  /api/integrations
read      GET     /api/integrations
read      GET     /api/integrations/:id
write     PUT     /api/integrations/:id/custom-name
write     PUT     /api/integrations/:id/customer-name
write     PUT     /api/integrations/:id/group
outbound  POST    /api/integrations/:id/nickname
read      GET     /api/integrations/:id/plugs
write     POST    /api/integrations/:id/plugs
write     POST    /api/integrations/:id/settings
write     POST    /api/integrations/:id/time
read      GET     /api/integrations/:identifier/internal-plugs
read      GET     /api/integrations/customers
write     PUT     /api/integrations/customers/:id
write     POST    /api/integrations/disable
write     POST    /api/integrations/enable
outbound  POST    /api/integrations/extension-refresh
outbound  POST    /api/integrations/function
outbound  GET     /api/integrations/list                     # 2.31.0: may ask providers for scopes, saves them
outbound  POST    /api/integrations/mentions
outbound  POST    /api/integrations/moltbook/register
outbound  GET     /api/integrations/moltbook/status
read      GET     /api/integrations/plug/list
write     PUT     /api/integrations/plugs/:id/activate
outbound  POST    /api/integrations/provider/:id/connect
read      GET     /api/integrations/public/connect/:token
outbound  POST    /api/integrations/public/connect/:token
outbound  POST    /api/integrations/public/provider/:id/connect
outbound  POST    /api/integrations/social-connect/:integration
outbound  GET     /api/integrations/social/:integration
outbound  GET     /api/integrations/telegram/links           # asks Telegram for the bot name
outbound  GET     /api/integrations/telegram/updates
read      GET     /api/media
agent     GET     /api/media-widget/status
agent     POST    /api/media-widget/upload
outbound  POST    /api/media/:endpoint
write     DELETE  /api/media/:id
read      GET     /api/media/:id/status
outbound  POST    /api/media/generate-image
outbound  POST    /api/media/generate-image-with-prompt
outbound  POST    /api/media/generate-video
read      GET     /api/media/generate-video/:type/allowed
write     POST    /api/media/information
write     POST    /api/media/save-media
write     POST    /api/media/upload-server
write     POST    /api/media/upload-simple
read      GET     /api/media/video-options
outbound  POST    /api/media/video/function
read      GET     /api/monitor/queue/:name
read      GET     /api/notifications
write     GET     /api/notifications/list                    # sets User.lastReadNotifications
read      GET     /api/oauth/authorize                       # data of the consent page
write     POST    /api/oauth/authorize
outbound  POST    /api/oauth/authorize/self-hosted
outbound  GET     /api/oauth/hubspot/callback
write     POST    /api/oauth/register
write     POST    /api/oauth/token
api       GET     /api/oauth/userinfo
api       POST    /api/oauth/userinfo
outbound  POST    /api/payment/:provider                     # a webhook, but handled at once, not only journaled
read      GET     /api/posts
outbound  POST    /api/posts
write     DELETE  /api/posts/:group
write     GET     /api/posts/:id                             # may rewrite Post.image (updateMedia)
write     POST    /api/posts/:id/comments
outbound  PUT     /api/posts/:id/date
outbound  GET     /api/posts/:id/missing
outbound  PUT     /api/posts/:id/release-id                  # asks the provider for the post URL
outbound  GET     /api/posts/:id/release-url
outbound  GET     /api/posts/:id/statistics
write     PUT     /api/posts/comments/:commentId/resolve
read      GET     /api/posts/find-slot
read      GET     /api/posts/find-slot/:id
agent     POST    /api/posts/generator
write     POST    /api/posts/generator/draft
write     GET     /api/posts/group/:group                    # may rewrite Post.image (updateMedia)
read      GET     /api/posts/group/:group/debug-export
outbound  GET     /api/posts/link-preview                    # fetches the URL it is given
read      GET     /api/posts/list
read      GET     /api/posts/old
write     GET     /api/posts/search                          # 2.31.0: a read; the fork takes it for /api/posts/:id
agent     POST    /api/posts/separate-posts
write     POST    /api/posts/should-shortlink
read      GET     /api/posts/tags
write     POST    /api/posts/tags
write     DELETE  /api/posts/tags/:id
write     PUT     /api/posts/tags/:id
write     POST    /api/posts/valid
agent     POST    /api/public/agent
outbound  GET     /api/public/automations/:platform          # a step of subscribing to webhooks
outbound  POST    /api/public/automations/:platform          # a webhook, but it queues replies
write     POST    /api/public/delete-account-link            # a read, but a step of deleting
outbound  POST    /api/public/delete-account-link/delete     # cancels the subscriptions too
write     POST    /api/public/modify-subscription
outbound  GET     /api/public/posts/:id                      # 2.31.0: fetches the link of the post for its card
preview   GET     /api/public/posts/:id/comments
write     POST    /api/public/posts/:id/comments
write     POST    /api/public/review-ask/:action
outbound  GET     /api/public/stream                         # fetches the URL it is given
outbound  POST    /api/public/t
outbound  GET     /api/public/v1/analytics/:integration
outbound  GET     /api/public/v1/analytics/post/:postId
api       GET     /api/public/v1/clipping
outbound  POST    /api/public/v1/clipping
outbound  GET     /api/public/v1/clipping/:id                # as /api/clipping/:id
write     POST    /api/public/v1/credits/reset
api       GET     /api/public/v1/debug/account
api       GET     /api/public/v1/debug/activity
api       GET     /api/public/v1/debug/channels
api       GET     /api/public/v1/debug/posts/:id
api       GET     /api/public/v1/find-slot/:id
outbound  POST    /api/public/v1/generate-video
api       GET     /api/public/v1/groups
api       GET     /api/public/v1/integration-settings/:id
outbound  POST    /api/public/v1/integration-trigger/:id
api       GET     /api/public/v1/integrations
write     DELETE  /api/public/v1/integrations/:id
outbound  POST    /api/public/v1/integrations/connect
api       GET     /api/public/v1/is-connected
api       GET     /api/public/v1/me
api       GET     /api/public/v1/media
api       GET     /api/public/v1/media/:id/status
api       GET     /api/public/v1/notifications
api       GET     /api/public/v1/posts
outbound  POST    /api/public/v1/posts
write     DELETE  /api/public/v1/posts/:id
write     PUT     /api/public/v1/posts/:id/attachments
outbound  PUT     /api/public/v1/posts/:id/date
outbound  GET     /api/public/v1/posts/:id/missing
outbound  PUT     /api/public/v1/posts/:id/release-id
write     PUT     /api/public/v1/posts/:id/settings
outbound  PUT     /api/public/v1/posts/:id/status
write     DELETE  /api/public/v1/posts/group/:group
outbound  GET     /api/public/v1/social/:integration
write     POST    /api/public/v1/upload
outbound  POST    /api/public/v1/upload-from-url
api       GET     /api/public/v1/users
outbound  POST    /api/public/v1/video/function
read      GET     /api/sets
write     POST    /api/sets
write     PUT     /api/sets
write     DELETE  /api/sets/:id
read      GET     /api/settings/auto-link-preview
write     POST    /api/settings/auto-link-preview
read      GET     /api/settings/shortlink
write     POST    /api/settings/shortlink
read      GET     /api/settings/team
outbound  POST    /api/settings/team
write     DELETE  /api/settings/team/:id
outbound  PUT     /api/settings/team/:id                     # mails the member
write     POST    /api/settings/team/add
read      GET     /api/signatures
write     POST    /api/signatures
write     DELETE  /api/signatures/:id
write     PUT     /api/signatures/:id
read      GET     /api/signatures/default
outbound  POST    /api/stripe                                # as /api/payment/:provider
read      GET     /api/third-party
write     DELETE  /api/third-party/:id
outbound  POST    /api/third-party/:id/import
outbound  POST    /api/third-party/:id/submit
outbound  POST    /api/third-party/:identifier
outbound  POST    /api/third-party/function/:id/:functionName
read      GET     /api/third-party/list
write     POST    /api/user/api-key/rotate
read      GET     /api/user/approved-apps
write     DELETE  /api/user/approved-apps/:id
write     POST    /api/user/change-org
read      GET     /api/user/chatbase-token
outbound  POST    /api/user/delete-account
read      GET     /api/user/delete-account-info
read      GET     /api/user/email-notifications
write     POST    /api/user/email-notifications
read      GET     /api/user/impersonate
write     POST    /api/user/impersonate
outbound  POST    /api/user/impersonate/send-deletion-link
write     POST    /api/user/join-org
write     POST    /api/user/logout
write     DELETE  /api/user/oauth-app
read      GET     /api/user/oauth-app
write     POST    /api/user/oauth-app
write     PUT     /api/user/oauth-app
write     POST    /api/user/oauth-app/rotate-secret
read      GET     /api/user/organizations
read      GET     /api/user/personal
write     POST    /api/user/personal
read      GET     /api/user/review-ask
write     POST    /api/user/review-ask
read      GET     /api/user/self
read      GET     /api/user/subscription
outbound  GET     /api/user/subscription/tiers
outbound  POST    /api/user/switch
outbound  POST    /api/user/t
write     POST    /api/user/timezone
read      GET     /api/webhooks
write     POST    /api/webhooks
write     PUT     /api/webhooks
write     DELETE  /api/webhooks/:id
outbound  POST    /api/webhooks/send

# Mounts of the backend outside controllers: start.mcp.ts and load.swagger.ts of Postiz.
agent     *       /api/mcp
agent     *       /api/mcp/:id
agent     *       /api/mcp-oauth
agent     *       /api/mcp-oauth-chatgpt
agent     *       /api/mcp-oauth-claude
agent     *       /api/mcp-oauth-dynamic
agent     *       /api/sse/:id
agent     *       /api/message/:id
agent     *       /api/.well-known/*
api       GET     /api/docs
api       GET     /api/docs/*

# Next.js: files, then pages. A page is only its HTML; what it loads or sends is judged on its own row above.
static    GET     /_next/static/*
outbound  GET     /_next/image                               # the server fetches the image; the UI does not use it
static    GET     /uploads/*
static    GET     /favicon.ico
static    GET     /favicon.png
static    GET     /f.js
static    GET     /icons/*
static    GET     /form/*
static    GET     /auth/avatars/*
static    GET     /auth/bg-login.png
static    GET     /auth/login-box.png
static    GET     /logo.svg
static    GET     /logo-text.svg
static    GET     /magic.svg
static    GET     /no-channels-colors.svg
static    GET     /no-channels.svg
static    GET     /no-picture.jpg
static    GET     /no-video-youtube.png
static    GET     /peoplemarketplace.svg
static    GET     /postiz-fav.png
static    GET     /postiz.svg
static    GET     /postiz-text.svg
static    GET     /stripe.svg
static    GET     /success.svg
read      GET     /
read      GET     /launches
read      GET     /analytics
read      GET     /media
read      GET     /settings
read      GET     /plugs
read      GET     /third-party
read      GET     /automations
read      GET     /billing
read      GET     /billing/lifetime
read      GET     /agents
read      GET     /agents/:id
read      GET     /admin/stats
read      GET     /admin/errors
read      GET     /err
read      GET     /factory
read      GET     /factory/*
read      GET     /auth
read      GET     /auth/login
read      GET     /auth/login-required
read      GET     /auth/activate
read      GET     /auth/activate/:code
read      GET     /auth/forgot
read      GET     /auth/forgot/:token
read      GET     /auth/logout
read      GET     /integrations/connect/:token
outbound  GET     /integrations/social/:provider             # the provider sends the person back here with a code
read      GET     /oauth/authorize
read      GET     /modal/:style/:platform
read      GET     /provider/add
read      GET     /provider/:p
outbound  GET     /p/:id                                     # the server asks /public/posts/:id itself, past Caddy
write     GET     /review-ask/:action                        # the page sends the answer as soon as it opens
write     GET     /delete-account/:token                     # the page only serves the closed routes above

# The factory's own passive intake on the same host (bot/gateway.py).
intake    POST    /cf/tg/:bot_id
"""


@dataclass(frozen=True)
class Decision:
    """`code` is stable: `ok`, `route_unlisted` (on an allow too), `shabbat_window`, `shabbat_unknown`, `bad_method`,
    `bad_path`, `unknown_host`, `hosts_not_configured`, `internal_error`."""
    allow: bool
    code: str
    reason: str = ""
    route: Route | None = None
    retry_after: int | None = None  # seconds until the window ends
    asked: str = ""  # for the log: method and head of the path; empty when the request could not be read


@dataclass(frozen=True)
class _Row:
    route: Route
    method: str
    fixed: tuple[str | None, ...]  # None = any one segment
    tail: bool

    def fits(self, method: str, segments: tuple[str, ...]) -> bool:
        if self.method not in ("*", method):
            return False
        if len(segments) <= len(self.fixed) if self.tail else len(segments) != len(self.fixed):
            return False
        return all(want is None or want == got for want, got in zip(self.fixed, segments))


def _parse(table: str) -> tuple[dict[tuple[str, str], Route], tuple[_Row, ...]]:
    routes: dict[tuple[str, str], Route] = {}
    rows = []
    for line in table.splitlines():
        cells = line.partition("#")[0].split()
        if not cells:
            continue
        name, method, path = cells
        if (method, path) in routes:
            raise ValueError(f"route {method} {path} is listed twice")
        route = routes[method, path] = Route(name)
        parts = [part for part in path.split("/") if part]
        tail = bool(parts) and parts[-1] == "*"
        rows.append(_Row(route, method, tuple(None if part.startswith(":") else part.lower()
                                              for part in parts[:-1 if tail else None]), tail))
    return routes, tuple(rows)


ROUTES, _ROWS = _parse(TABLE)  # ROUTES: (method, path as written in the table) -> class

_METHOD = re.compile(r"[A-Z]{1,20}")
_URI = re.compile(r"/[!-~]*")  # printable ASCII without a space; a browser encodes the rest
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})?")
# An escape of these reads as one path here and as another after a proxy decodes it. The unreserved characters of
# RFC 3986 (the dot among them) never need one.
_AMBIGUOUS = frozenset(b"/\\%" + b"-._~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                       + bytes(range(0x20)) + b"\x7f")


def _segments(uri: str) -> tuple[str, ...] | None:
    """Path of a request URI as lowercase segments (Express ignores case and one final slash); None if not canonical."""
    if not _URI.fullmatch(uri) or "#" in uri:
        return None
    path = uri.partition("?")[0]
    if "//" in path or "\\" in path:
        return None
    for escape in _ESCAPE.finditer(path):
        if escape[1] is None or int(escape[1], 16) in _AMBIGUOUS:
            return None
    segments = path[1:].removesuffix("/").split("/") if path != "/" else []
    if "." in segments or ".." in segments:
        return None
    return tuple(segment.lower() for segment in segments)


def _classify(method: str, segments: tuple[str, ...]) -> Route | None:
    asked = "GET" if method == "HEAD" else method
    fits = [row for row in _ROWS if row.fits(asked, segments)]
    # An exact row first (`/api/posts/tags` is not `/api/posts/:id`), then closed before open, then the most literal.
    best = max(fits, key=lambda row: (None not in row.fixed and not row.tail, row.route not in OPEN,
                                      len(row.fixed) - row.fixed.count(None)), default=None)
    return best.route if best else None


def _joins_org(uri: str) -> bool:
    """Whether proxy.ts of Postiz would see the key `org`. Next strips one `nxtP` or `nxtI` prefix before it runs."""
    return any(key in ("org", "nxtPorg", "nxtIorg") for key, _ in parse_qsl(uri.partition("?")[2], keep_blank_values=True))


def _hosts() -> frozenset[str]:
    return frozenset(host.strip().lower() for host in os.environ.get(HOSTS_ENV, "").split(",") if host.strip())


def decide(method: str, host: str, uri: str, now: datetime, locations: Iterable[Any]) -> Decision:
    """Judge one request to Postiz by its method, host and request URI (path and query) at `now`. Never raises.
    `locations`: the places of every tenant, as `shabbat.check` takes them; it adds the platform baseline."""
    try:
        return _decide(method, host, uri, now, locations)
    except Exception:  # fail closed: a bug must never read as "not Shabbat"
        log.exception("postiz gate failed; answering deny")
        return Decision(False, "internal_error", "internal_error")


def _decide(method: str, host: str, uri: str, now: datetime, locations: Iterable[Any]) -> Decision:
    if not _METHOD.fullmatch(method):
        return Decision(False, "bad_method", "malformed method")
    segments = _segments(uri)
    if segments is None:
        return Decision(False, "bad_path", "the path is not canonical")
    hosts = _hosts()
    if not hosts:
        return Decision(False, "hosts_not_configured", f"{HOSTS_ENV} is empty")
    if host.lower() not in hosts:
        return Decision(False, "unknown_host", "not a host of Postiz")
    route = _classify(method, segments)
    # The head of the path and never the query: a deeper segment may be a key (`/api/mcp/<key>/messages`, or `/mcp/<key>`
    # from a client that lost `/api`). Cut, because a client may send one segment of many kilobytes.
    head = segments[:2] if segments[:1] == ("api",) else segments[:1]
    asked = f"{method} /{'/'.join(head)}"[:100]
    if route in OPEN and _joins_org(uri):
        route = Route.WRITE
    verdict = shabbat.check(now, locations)
    if verdict.allowed:
        if route is None:  # a row to add; inside the window it is a refusal, and api/gate.py writes those
            log.warning("postiz gate: unlisted route %s", asked)
        return Decision(True, "ok" if route else "route_unlisted", route=route)
    if verdict.is_error or verdict.resume_at is None:
        return Decision(False, "shabbat_unknown", f"shabbat_error:{verdict.code.value}", route, asked=asked)
    if route in OPEN:
        return Decision(True, "ok", route=route)
    retry_after = max(1, math.ceil((verdict.resume_at - now).total_seconds()))
    return Decision(False, "shabbat_window" if route else "route_unlisted", "shabbat_window", route, retry_after, asked)
