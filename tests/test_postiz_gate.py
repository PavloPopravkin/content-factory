"""The route table of the Postiz gate (OPS-3) against the controllers of both versions of Postiz. The HTTP side, the window
edges and the headers are in tests/test_policy_api.py.

The lists in fixtures/ come from scripts/extract_postiz_routes.py: `postiz_routes.json` is the fork, refresh it on every
rebase; `postiz_routes_v2.31.0.json` is prod, replace it when the prod image changes.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re

import pytest

from content_factory import postiz_gate
from content_factory.postiz_gate import OPEN, ROUTES, Route, decide
from content_factory.shabbat import CHICAGO

HOST = "postiz.test"
WED = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
SABBATH = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)
FIXTURES = {name: json.loads((Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8"))
            for name in ("postiz_routes.json", "postiz_routes_v2.31.0.json")}
CONTROLLERS = {name: {(route["method"], route["path"]): route["source"] for route in fixture}
               for name, fixture in FIXTURES.items()}
# Rows under /api that no controller declares: start.mcp.ts and load.swagger.ts of Postiz.
MOUNTS = {"/api/mcp", "/api/mcp/:id", "/api/mcp-oauth", "/api/mcp-oauth-chatgpt", "/api/mcp-oauth-claude",
          "/api/mcp-oauth-dynamic", "/api/sse/:id", "/api/message/:id", "/api/.well-known/*", "/api/docs", "/api/docs/*"}
# Everything that passes in the window, literal and sorted. Never compute it from the table: a row that moves into or
# out of an open class needs a second look at both versions (does this GET write or call out?) and then an edit here.
OPEN_ROWS = """
intake POST /cf/tg/:bot_id
preview GET /api/public/posts/:id/comments
read GET /
read GET /admin/errors
read GET /admin/stats
read GET /agents
read GET /agents/:id
read GET /analytics
read GET /api
read GET /api/admin/errors
read GET /api/admin/errors/platforms
read GET /api/admin/stats
read GET /api/announcements
read GET /api/auth/attribution
read GET /api/auth/can-register
read GET /api/automations
read GET /api/automations/:id
read GET /api/automations/post/:id
read GET /api/automations/types
read GET /api/autopost
read GET /api/billing
read GET /api/billing/credits-usage
read GET /api/billing/granted-credits
read GET /api/billing/is-trial-finished
read GET /api/clipping
read GET /api/factory/token
read GET /api/integrations
read GET /api/integrations/:id
read GET /api/integrations/:id/plugs
read GET /api/integrations/:identifier/internal-plugs
read GET /api/integrations/customers
read GET /api/integrations/plug/list
read GET /api/integrations/public/connect/:token
read GET /api/media
read GET /api/media/:id/status
read GET /api/media/generate-video/:type/allowed
read GET /api/media/video-options
read GET /api/monitor/queue/:name
read GET /api/notifications
read GET /api/oauth/authorize
read GET /api/posts
read GET /api/posts/find-slot
read GET /api/posts/find-slot/:id
read GET /api/posts/group/:group/debug-export
read GET /api/posts/list
read GET /api/posts/old
read GET /api/posts/tags
read GET /api/sets
read GET /api/settings/auto-link-preview
read GET /api/settings/shortlink
read GET /api/settings/team
read GET /api/signatures
read GET /api/signatures/default
read GET /api/third-party
read GET /api/third-party/list
read GET /api/user/approved-apps
read GET /api/user/chatbase-token
read GET /api/user/delete-account-info
read GET /api/user/email-notifications
read GET /api/user/impersonate
read GET /api/user/oauth-app
read GET /api/user/organizations
read GET /api/user/personal
read GET /api/user/review-ask
read GET /api/user/self
read GET /api/user/subscription
read GET /api/webhooks
read GET /auth
read GET /auth/activate
read GET /auth/activate/:code
read GET /auth/forgot
read GET /auth/forgot/:token
read GET /auth/login
read GET /auth/login-required
read GET /auth/logout
read GET /automations
read GET /billing
read GET /billing/lifetime
read GET /err
read GET /factory
read GET /factory/*
read GET /integrations/connect/:token
read GET /launches
read GET /media
read GET /modal/:style/:platform
read GET /oauth/authorize
read GET /plugs
read GET /provider/:p
read GET /provider/add
read GET /settings
read GET /third-party
static GET /_next/static/*
static GET /auth/avatars/*
static GET /auth/bg-login.png
static GET /auth/login-box.png
static GET /f.js
static GET /favicon.ico
static GET /favicon.png
static GET /form/*
static GET /icons/*
static GET /logo-text.svg
static GET /logo.svg
static GET /magic.svg
static GET /no-channels-colors.svg
static GET /no-channels.svg
static GET /no-picture.jpg
static GET /no-video-youtube.png
static GET /peoplemarketplace.svg
static GET /postiz-fav.png
static GET /postiz-text.svg
static GET /postiz.svg
static GET /stripe.svg
static GET /success.svg
static GET /uploads/*
"""


def real(path):
    """A path a client could send for this row."""
    return re.sub(r":\w+", "cm1x2y3z", path).replace("*", "a/b.png")


@pytest.fixture(autouse=True)
def hosts(monkeypatch):
    monkeypatch.setenv("CF_POSTIZ_HOSTS", f"{HOST}, Other.test:8443")


@pytest.mark.parametrize("name", FIXTURES)
def test_every_controller_route_has_a_class(name):
    assert len(CONTROLLERS[name]) == len(FIXTURES[name]) > 200
    missing = [f"{method} {path} ({source})" for (method, path), source in CONTROLLERS[name].items()
               if (method, path) not in ROUTES]
    assert not missing, f"routes of {name} without a class in postiz_gate.py: {missing}"


def test_no_row_outlives_its_controller_route():
    listed = {key for key in ROUTES if (key[1] + "/").startswith("/api/") and key[1] not in MOUNTS}
    assert listed == set().union(*CONTROLLERS.values())


@pytest.mark.parametrize("method,path", ROUTES, ids=lambda value: value)
def test_a_real_path_gets_the_class_of_its_row(method, path):
    # A row shadowed by a closed one would be refused here though the table says it is open.
    decision = decide("POST" if method == "*" else method, HOST, real(path), SABBATH, ())
    assert decision.route == ROUTES[method, path]
    assert decision.allow is (ROUTES[method, path] in OPEN)


def test_the_open_rows_are_exactly_these():
    assert OPEN == {Route.READ, Route.STATIC, Route.PREVIEW, Route.INTAKE}
    rows = sorted((route.value, method, path) for (method, path), route in ROUTES.items() if route in OPEN)
    assert rows == [tuple(line.split()) for line in OPEN_ROWS.strip().splitlines()]


def test_a_closed_row_wins_over_an_open_one():
    assert ROUTES["GET", "/api/integrations/:id/plugs"] is Route.READ
    assert decide("GET", HOST, "/api/integrations/social/plugs", SABBATH, ()).route is Route.OUTBOUND


@pytest.mark.parametrize("path", ["/api/notifications/list", "/api/posts/cm1x2y3z", "/api/posts/group/cm1x2y3z",
                                  "/api/posts/search"])  # the last one is `/:id` in the fork
def test_a_get_that_writes_is_closed_in_the_window(path):
    decision = decide("GET", HOST, path, SABBATH, ())
    assert (decision.allow, decision.code, decision.route) == (False, "shabbat_window", Route.WRITE)
    assert decide("GET", HOST, path, WED, ()).allow


@pytest.mark.parametrize("path", ["/api/posts/tags", "/api/posts/list", "/api/posts/old", "/api/posts/find-slot"])
def test_an_exact_open_row_is_not_taken_for_a_post_id(path):
    assert decide("GET", HOST, path, SABBATH, ()).allow


@pytest.mark.parametrize("path", ["/api/integrations/list", "/api/public/posts/cm1x2y3z", "/p/cm1x2y3z?share=true"])
def test_a_get_that_calls_out_only_in_2_31_is_closed_in_the_window(path):
    decision = decide("GET", HOST, path, SABBATH, ())
    assert (decision.allow, decision.code, decision.route) == (False, "shabbat_window", Route.OUTBOUND)
    assert decide("GET", HOST, path, WED, ()).allow


@pytest.mark.parametrize("name", FIXTURES)
def test_an_exact_open_row_is_declared_before_the_closed_one_it_shadows(name):
    # Express takes the first declaration that fits. A rebase that moves `/:id` up would send `/posts/tags` to a
    # handler that writes, while the gate still calls it a read.
    shadowed = []
    for (method, path), source in CONTROLLERS[name].items():
        if ":" in path or ROUTES[method, path] not in OPEN:
            continue
        for (other_method, other), other_source in CONTROLLERS[name].items():
            pattern = re.sub(r":\w+", "[^/]+", other)
            if other_method == method and ":" in other and ROUTES[method, other] not in OPEN and re.fullmatch(pattern, path):
                file, line = source.rsplit(":", 1)
                other_file, other_line = other_source.rsplit(":", 1)
                assert file == other_file and int(line) < int(other_line), (path, source, other, other_source)
                shadowed.append(path)
    assert sorted(shadowed) == ["/api/posts/find-slot", "/api/posts/list", "/api/posts/old", "/api/posts/tags"]


@pytest.mark.parametrize("name", FIXTURES)
def test_an_open_row_missing_from_one_version_does_not_hit_a_closed_route_there(name):
    # `/api/posts/search` is a read in 2.31.0, but the fork takes it for `/api/posts/:id`.
    known, hit = CONTROLLERS[name], []
    for (method, path), route in ROUTES.items():
        if route not in OPEN or (method, path) in known or not path.startswith("/api/"):
            continue
        for other_method, other in known:
            if other_method == method and ROUTES[method, other] not in OPEN and re.fullmatch(re.sub(r":\w+", "[^/]+", other), path):
                hit.append((path, other))
    assert not hit


# --- ?org=: proxy.ts of Postiz turns it into POST /user/join-org ---------------------------------------------------

@pytest.mark.parametrize("query", ["org=secret-token", "%6frg=secret-token", "%6F%72%67=secret-token",
                                   "display=week&org=secret-token", "loggedAuth=x&&org=secret-token&a=b", "org=", "org",
                                   "display=week&org", "nxtPorg=secret-token", "nxtIorg=secret-token",
                                   "display=week&%6extPorg=secret-token"])
def test_an_invitation_is_a_write_on_every_open_route(query, caplog):
    caplog.set_level(logging.DEBUG, logger="content_factory")
    for method, path in [key for key, route in ROUTES.items() if route in OPEN]:
        uri = f"{real(path)}?{query}"
        decision = decide(method, HOST, uri, SABBATH, ())
        assert (decision.allow, decision.code, decision.route) == (False, "shabbat_window", Route.WRITE), uri
        assert decision.retry_after
        assert "secret-token" not in repr(decision)
        assert decide(method, HOST, uri, WED, ()).allow, uri
    assert caplog.text == ""


@pytest.mark.parametrize("query", ["organization=1", "nxtPnxtPorg=1", "xorg=1", "Org=1", "+org=1", "org+=1", "%2Borg=1", "next=org",
                                   "next=a%26org%3D1", "a=1;org=2", "?org=1", ""])
def test_another_key_is_not_an_invitation(query):
    assert decide("GET", HOST, f"/launches?{query}", SABBATH, ()).allow


def test_an_invitation_does_not_reopen_a_closed_route():
    decision = decide("POST", HOST, "/api/copilot/chat?org=1", SABBATH, ())
    assert (decision.allow, decision.route) == (False, Route.AGENT)


# --- the window: the platform baseline (Kyiv here) and the places of the tenants --------------------------------------

def test_a_place_of_a_tenant_widens_the_window():
    evening = datetime(2026, 11, 7, 20, tzinfo=timezone.utc)  # Kyiv has reopened, Chicago has not
    assert decide("POST", HOST, "/api/posts", evening, ()).allow
    for at in (SABBATH, evening):
        decision = decide("POST", HOST, "/api/posts", at, [CHICAGO])
        assert (decision.allow, decision.code) == (False, "shabbat_window")
        assert at + timedelta(seconds=decision.retry_after) == datetime(2026, 11, 7, 23, 50, tzinfo=timezone.utc)
    assert decide("GET", HOST, "/launches", evening, [CHICAGO]).allow


@pytest.mark.parametrize("place", [None, {"name": "nowhere"}, {"name": "a", "lat": 0, "lon": 0, "tz": "Nowhere/Land"},
                                   {"name": "pole", "lat": 89.9, "lon": 0, "tz": "UTC"}])
@pytest.mark.parametrize("uri", ["/launches", "/api/posts"])
def test_a_place_that_cannot_be_computed_is_a_deny(place, uri):
    decision = decide("GET", HOST, uri, WED, [CHICAGO, place])
    assert (decision.allow, decision.code, decision.retry_after) == (False, "shabbat_unknown", None)


def test_the_log_has_no_deep_segment_of_an_unlisted_path(caplog):
    decision = decide("POST", HOST, "/api/mcp/pk_live_secret123/messages?key=secret-token", WED, ())
    assert decision.code == "route_unlisted"
    assert caplog.messages == ["postiz gate: unlisted route POST /api/mcp"]
    caplog.clear()
    decide("GET", HOST, "/mcp/pk_live_secret123", WED, ())
    assert caplog.messages == ["postiz gate: unlisted route GET /mcp"]


@pytest.mark.parametrize("uri", [
    "", "launches", "https://postiz.test/launches", "*",
    "/uploads/../api/posts", "/uploads/..", "/./launches", "/uploads/%2e%2e/api/posts", "/uploads/.%2E/api/posts",
    "/uploads%2fa.png", "/uploads/a%5Cb", "/uploads/a%252fb", "/%6caunches", "/launches%00", "/launches%0a", "/launches%7f",
    "//launches", "/uploads//a.png", "/launches//", "/uploads\\a.png",
    "/launches\n", "/launches\t", "/laun\x00ches", "/launches\x7f", "/launches ", "/launches?a=\r\nb", "/launches?a=b c",
    "/запуск", "/launches#top", "/launches%", "/launches%2", "/launches%zz",
])
@pytest.mark.parametrize("at", [WED, SABBATH])
def test_a_path_that_is_not_canonical_is_refused_at_any_time(uri, at):
    decision = decide("GET", HOST, uri, at, ())
    assert (decision.allow, decision.code, decision.retry_after) == (False, "bad_path", None)


@pytest.mark.parametrize("uri", ["/launches/", "/Launches", "/launches?next=/../%2e%2e//x", "/uploads/%D1%84%20a..b.png",
                                 "/uploads/...", "/api/public/posts/post-1/comments?a=1"])
def test_an_ordinary_path_is_read(uri):
    assert decide("GET", HOST, uri, SABBATH, ()).allow


@pytest.mark.parametrize("method", ["", "get", "GET ", "GET,POST", "GET\n", "G3T"])
def test_a_malformed_method_is_refused(method):
    assert decide(method, HOST, "/launches", WED, ()).code == "bad_method"


@pytest.mark.parametrize("host,allow", [("postiz.test", True), ("POSTIZ.test", True), ("other.test:8443", True),
                                        ("other.test", False), ("postiz.test:443", False), ("postiz.test.", False),
                                        ("a.postiz.test", False), ("postiz.test,other.test:8443", False), ("", False)])
def test_only_configured_hosts_pass(host, allow):
    decision = decide("GET", host, "/launches", WED, ())
    assert (decision.allow, decision.code) == ((True, "ok") if allow else (False, "unknown_host"))


@pytest.mark.parametrize("args", [(None, HOST, "/", WED), ("GET", None, "/", WED), ("GET", HOST, None, WED)])
def test_a_bug_in_the_caller_is_a_deny(args):
    assert decide(*args, ()) == postiz_gate.Decision(False, "internal_error", "internal_error")


def test_a_time_without_a_zone_is_a_deny():
    assert decide("GET", HOST, "/", datetime(2026, 11, 4, 12), ()).code == "shabbat_unknown"


@pytest.mark.parametrize("line", ["read GET /launches\nread GET /launches", "maybe GET /x", "read /x"])
def test_a_broken_table_does_not_load(line):
    with pytest.raises(ValueError):
        postiz_gate._parse(line)
