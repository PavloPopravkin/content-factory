"""scripts/approve_via_admin.py: approve a slot through the real admin, as a person does (NEXT 10, C5).

The factory admin is the real app served by uvicorn on 127.0.0.1. In front of it sits the one thing that is not ours,
the Postiz fork, reduced to its two endpoints (`POST /api/auth/login`, `GET /api/factory/token`); the token it signs
is a real HS256 token with the test secret. Both share one origin, as the gateway of the clean install does. The
script runs as a subprocess, like the operator runs it.
"""
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote, quote_plus
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
import jwt
import pytest
import uvicorn

from adminkit import SECRET, Clock, seed, settings
from content_factory.admin.app import create_app
from content_factory.config import load_tenant
from content_factory.storage import Store

SCRIPT = Path(__file__).parents[1] / "scripts" / "approve_via_admin.py"
PASSWORD = "correct-horse-9f3c"
# Postiz email -> (Postiz user id, Postiz organisation id). adminkit links `demo-<role>` users to tenant `demo` (org-a).
USERS = {"approver@demo.test": ("demo-approver", "org-a"), "admin@demo.test": ("demo-admin", "org-a"),
         "ghost@demo.test": ("never-linked", "org-a")}


@dataclass
class Fork:
    clock: Clock
    not_secured: bool
    auths: dict = field(default_factory=dict)      # login value -> (user, org)
    tokens: list = field(default_factory=list)     # every factory token signed
    logins: list = field(default_factory=list)     # what each login request carried
    paths: list = field(default_factory=list)      # every request line the gateway saw, query included
    set_cookies: list = field(default_factory=list)
    password: str = PASSWORD                       # the one password the fork accepts
    after_card = None                              # called once the card was rendered, before the client reads it
    tamper = None                                  # async (request, call_next) -> Response | None: a hostile gateway


def fork_app(fork: Fork) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/auth/login")
    async def login(request: Request):
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = {}
        fork.logins.append({"content_type": request.headers.get("content-type"), "body": body})
        if not (request.headers.get("content-type", "").startswith("application/json") and body.get("provider") == "LOCAL"
                and body.get("password") == fork.password and body.get("email") in USERS):
            # Postiz answers 400 with a plain message. This one also echoes the password it was given, to prove that
            # the script scrubs what a server says before it prints it.
            return PlainTextResponse(f"Invalid user name or password ({body.get('password')})", status_code=400)
        auth = secrets.token_urlsafe(32)
        fork.auths[auth] = USERS[body["email"]]
        response = JSONResponse({"login": True}, headers={"reload": "true"})
        if fork.not_secured:  # NOT_SECURED: a plain cookie and the value again as a header
            response.headers["auth"] = auth
            response.set_cookie("auth", auth, domain="127.0.0.1")
        else:                 # the default: only the Secure cookie, which a cookie jar will not send over http
            response.set_cookie("auth", auth, domain="127.0.0.1", secure=True, httponly=True, samesite="none")
        return response

    @app.get("/factory/token")
    async def token(request: Request):
        who = fork.auths.get(request.headers.get("auth") or request.cookies.get("auth") or "")
        if who is None:
            return JSONResponse({"message": "Forbidden"}, status_code=403)
        now = int(fork.clock.now.timestamp())
        signed = jwt.encode({"iss": "postiz-cf", "aud": "content-factory", "sub": who[0], "org": who[1], "role": "ADMIN",
                             "jti": uuid4().hex, "iat": now, "exp": now+60}, SECRET, algorithm="HS256")
        fork.tokens.append(signed)
        return JSONResponse({"token": signed}, headers={"Cache-Control": "no-store"})
    return app


def gateway_app(admin: FastAPI, fork: Fork) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def watch(request: Request, call_next):
        fork.paths.append(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
        if fork.tamper is not None and (forged := await fork.tamper(request, call_next)) is not None:
            return forged
        response = await call_next(request)
        fork.set_cookies += response.headers.getlist("set-cookie")
        if request.method == "GET" and request.url.path.startswith("/cf/approvals/") and fork.after_card:
            fork.after_card()
        return response

    app.mount("/api", fork_app(fork))
    app.mount("/", admin)
    return app


@dataclass
class World:
    base: str
    db_path: Path
    ids: dict
    fork: Fork


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """Seed once per module and copy the file per test: the seed commits hundreds of rows, each one an fsync."""
    config = load_tenant(Path(__file__).parents[1] / "examples/tenants/demo/tenant.yaml")
    config.schedule.blackout = []
    config.schedule.min_gap_minutes = 0
    config.approval.mode = "auto"
    config.approval.require_for_kinds = []
    directory = tmp_path_factory.mktemp("approve-via-admin-seed")
    return directory, seed(directory / "admin.sqlite3", config)


@pytest.fixture
def make_world(tmp_path, seeded):
    stack = ExitStack()

    def make(*, not_secured: bool = True, cookie_secure: bool = False) -> World:
        directory, ids = seeded
        path = tmp_path / "admin.sqlite3"
        shutil.copy2(directory / "admin.sqlite3", path)
        clock = Clock()
        fork = Fork(clock, not_secured)
        admin = create_app(path, replace(settings(), cookie_secure=cookie_secure), clock=clock)
        server = uvicorn.Server(uvicorn.Config(gateway_app(admin, fork), host="127.0.0.1", port=0, log_level="error",
                                               access_log=False))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic()+10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started

        def stop():
            server.should_exit = True
            thread.join(10)
        stack.callback(stop)
        port = server.servers[0].sockets[0].getsockname()[1]
        return World(f"http://127.0.0.1:{port}", path, {**ids, "seed-dir": str(directory)}, fork)

    yield make
    stack.close()


def run_script(world, tmp_path, *, email="approver@demo.test", password=PASSWORD, slot=None, tenant=None, base=None,
               password_file=None) -> subprocess.CompletedProcess:
    secret_file = tmp_path / "password.txt"
    secret_file.write_text(password+"\n")
    command = [sys.executable, "-I", str(SCRIPT), "--base", base or world.base, "--email", email,
               "--password-file", str(password_file or secret_file), "--slot", slot or world.ids["demo-awaiting"]]
    if tenant:
        command += ["--tenant", tenant]
    # A proxy in the environment must not be used for loopback: this one would refuse the connection.
    proxy = "http://127.0.0.1:9"
    env = {"PATH": os.environ.get("PATH", ""), "http_proxy": proxy, "HTTP_PROXY": proxy, "all_proxy": proxy}
    return subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)


def secret_values(world, password=PASSWORD) -> list[str]:
    """Everything the run must never print: the password, the Postiz login, the factory token, both session cookies
    and the CSRF value."""
    cookies = [line.split(";", 1)[0].partition("=")[2] for line in world.fork.set_cookies]
    with Store(world.db_path) as store:
        csrf = [row["csrf"] for row in store.db.execute("SELECT csrf FROM admin_session")]
    return [password, *world.fork.auths, *world.fork.tokens, *[c for c in cookies if c], *csrf]


def assert_nothing_leaked(world, result, password=PASSWORD) -> None:
    printed = result.stdout + result.stderr
    for value in secret_values(world, password):
        assert value not in printed
    assert "Traceback" not in printed


def approvals(world, slot_id) -> list:
    with Store(world.db_path) as store:
        return store.approvals("demo", slot_id)


@pytest.mark.parametrize("not_secured,cookie_secure", [(True, False), (False, True)],
                         ids=["not-secured-fork-plain-cookie", "secured-fork-secure-cookie"])
def test_approves_through_the_admin_and_the_audit_row_says_admin(make_world, tmp_path, not_secured, cookie_secure):
    world = make_world(not_secured=not_secured, cookie_secure=cookie_secure)
    sid = world.ids["demo-awaiting"]
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"approved slot={sid} via=admin\n" and result.stderr == ""
    [record] = approvals(world, sid)
    assert record.via == "admin" and record.actor == world.ids["demo-actor"]
    with Store(world.db_path) as store:
        nonce = store.db.execute("SELECT consumed_at FROM approval_nonce WHERE tenant_slug=? AND nonce=?", ("demo", record.nonce)).fetchone()
    assert nonce["consumed_at"] is not None
    # the sign-in is the web form's: JSON, provider LOCAL
    assert world.fork.logins == [{"content_type": "application/json", "body": {
        "providerToken": "", "provider": "LOCAL", "email": "approver@demo.test", "password": PASSWORD}}]
    # the token went in the form body; no URL ever carried it
    [token] = world.fork.tokens
    assert "/cf/sso" in world.fork.paths and not any(token in path for path in world.fork.paths)
    if cookie_secure:
        assert any(line.startswith("cf_session=") and "Secure" in line for line in world.fork.set_cookies)
    assert_nothing_leaked(world, result)
    assert secret_values(world)[1:3]  # the leak check had something to look for


def test_stale_card_version_is_refused_and_writes_nothing(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]

    def edit_after_the_card_was_shown():
        world.fork.after_card = None
        with Store(world.db_path) as store:
            store.revise("demo", sid, caption="Changed after opening", at=store.get_slot("demo", sid).at)
    world.fork.after_card = edit_after_the_card_was_shown
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "approval refused: HTTP 409: " in result.stderr and "The post changed after you opened it" in result.stderr
    assert approvals(world, sid) == []
    assert_nothing_leaked(world, result)


def test_wrong_password_exits_1_with_the_fork_error_and_without_the_password(make_world, tmp_path):
    world = make_world()
    wrong = "wrong-password-x1y2"
    result = run_script(world, tmp_path, password=wrong)
    assert result.returncode == 1 and result.stdout == ""
    assert "Postiz login refused: HTTP 400: Invalid user name or password" in result.stderr
    assert "***" in result.stderr  # the fork echoed it; the script scrubbed it
    assert wrong not in result.stdout + result.stderr
    assert world.fork.tokens == [] and "/cf/sso" not in world.fork.paths
    assert approvals(world, world.ids["demo-awaiting"]) == []


def test_postiz_user_without_a_member_is_refused_at_sso(make_world, tmp_path):
    world = make_world()
    result = run_script(world, tmp_path, email="ghost@demo.test")
    assert result.returncode == 1 and result.stdout == ""
    assert "factory sign-in refused: HTTP 403: access denied" in result.stderr
    assert approvals(world, world.ids["demo-awaiting"]) == []
    assert_nothing_leaked(world, result)


def test_member_who_is_not_an_approver_gets_the_pages_error_text(make_world, tmp_path):
    world = make_world()
    result = run_script(world, tmp_path, email="admin@demo.test")
    assert result.returncode == 1 and result.stdout == ""
    assert "approval card refused: HTTP 403: " in result.stderr and "this role cannot open the page" in result.stderr
    assert approvals(world, world.ids["demo-awaiting"]) == []
    assert_nothing_leaked(world, result)


def test_a_card_without_the_approve_form_exits_1_with_the_reason(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-approved"]  # seeded as approved already
    before = approvals(world, sid)
    result = run_script(world, tmp_path, slot=sid)
    assert result.returncode == 1 and result.stdout == ""
    assert "no approve form on the card: This post is already approved." in result.stderr
    assert approvals(world, sid) == before
    assert_nothing_leaked(world, result)


def test_unknown_slot_exits_1_with_the_404_page_text(make_world, tmp_path):
    world = make_world()
    result = run_script(world, tmp_path, slot="no-such-slot")
    assert result.returncode == 1 and "approval card refused: HTTP 404: " in result.stderr and "Page not found" in result.stderr
    assert_nothing_leaked(world, result)


def test_tenant_check_stops_before_any_approval(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    result = run_script(world, tmp_path, tenant="other")
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr == "approve_via_admin: tenant mismatch; nothing was approved\n"
    assert approvals(world, sid) == []
    assert not any(path.endswith("/approve") for path in world.fork.paths)


def test_unusable_inputs_fail_before_any_request(make_world, tmp_path):
    world = make_world()
    unsafe = run_script(world, tmp_path, slot="../x")
    assert unsafe.returncode == 1 and "cannot be a path segment" in unsafe.stderr
    missing = run_script(world, tmp_path, password_file=tmp_path / "nope.txt")
    assert missing.returncode == 1 and "cannot read the password file" in missing.stderr
    empty = tmp_path / "empty.txt"
    empty.write_text("\n")
    assert run_script(world, tmp_path, password_file=empty).returncode == 1
    assert world.fork.paths == []


def test_plain_http_is_for_loopback_only(make_world, tmp_path):
    world = make_world()
    result = run_script(world, tmp_path, base="http://example.com")
    assert result.returncode == 2 and "plain http is for loopback only" in result.stderr
    assert PASSWORD not in result.stdout + result.stderr


def test_unreachable_base_exits_1_without_a_traceback(make_world, tmp_path):
    world = make_world()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    result = run_script(world, tmp_path, base=f"http://127.0.0.1:{port}")
    assert result.returncode == 1 and result.stdout == "" and f"cannot reach http://127.0.0.1:{port}" in result.stderr
    assert "Traceback" not in result.stderr


# --- review round C5: a hostile gateway ------------------------------------------------------------------------
# The real admin answers; the test then edits what the script sees, or never asks the admin at all. Each test is one
# finding of the C5 review: where the approval goes, what counts as approved, what is printed, which session it ran in.

PANEL_OK = ('<section id="approve-panel" class="panel approve"><h2>Approve this post</h2>'
            '<p class="alert alert-ok" role="alert">Approved.</p></section>')


async def read_body(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


def forged(response, body: bytes, *, status: int | None = None, cookies: tuple[str, ...] = ()) -> Response:
    """The real answer's headers with another body (and, if asked, more Set-Cookie lines)."""
    out = Response(body, status_code=status or response.status_code)
    out.raw_headers = [(k, v) for k, v in response.raw_headers if k.lower() != b"content-length"]
    out.raw_headers.append((b"content-length", str(len(body)).encode()))
    out.raw_headers += [(b"set-cookie", cookie.encode()) for cookie in cookies]
    return out


def hostile(world, method: str, path: str, edit, *, status: int | None = None, cookies: tuple[str, ...] = ()) -> None:
    """The admin answers `method path` for real; the script gets `edit(text)` instead of the text."""
    async def tamper(request, call_next):
        if request.method != method or request.url.path != path:
            return None
        response = await call_next(request)
        return forged(response, edit((await read_body(response)).decode()).encode(), status=status, cookies=cookies)
    world.fork.tamper = tamper


def fake(world, method: str, path: str, make) -> None:
    """The admin is never asked: the script gets `make()` for `method path`."""
    async def tamper(request, call_next):
        return make() if request.method == method and request.url.path == path else None
    world.fork.tamper = tamper


def csrf_of(text: str) -> str:
    return re.search(r'name="cf-csrf" content="([^"]+)"', text).group(1)


def approve_posts(world) -> list[str]:
    return [path for path in world.fork.paths if path.split("?")[0].endswith("/approve")]


def load_script():
    spec = importlib.util.spec_from_file_location("approve_via_admin_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their own module up by name
    spec.loader.exec_module(module)
    return module


# P1: the approval goes to the path the script builds, and only a fresh card proves it ---------------------------

@pytest.mark.parametrize("action", [
    "/cf/approvals/{other}/approve", "http://evil.test/cf/approvals/{sid}/approve", "//evil.test/cf/approvals/{sid}/approve",
    "/cf/approvals/{sid}/approve?next=/", "/cf/approvals/{sid}/../{other}/approve", "/cf/approvals/approve",
], ids=["another-slot", "another-origin", "protocol-relative", "query", "dot-segments", "no-such-route"])
def test_form_that_posts_anywhere_but_the_slots_own_path_is_refused_unsent(make_world, tmp_path, action):
    world = make_world()
    sid, other = world.ids["demo-awaiting"], world.ids["demo-next"]
    wanted = action.format(sid=sid, other=other)
    hostile(world, "GET", f"/cf/approvals/{sid}",
            lambda text: text.replace(f'action="/cf/approvals/{sid}/approve"', f'action="{wanted}"'))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "does not post to this slot's approve path; nothing was sent" in result.stderr
    assert approve_posts(world) == []
    assert approvals(world, sid) == [] and approvals(world, other) == []
    assert_nothing_leaked(world, result)


def test_absolute_action_that_resolves_to_the_slots_own_path_is_the_same_form(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "GET", f"/cf/approvals/{sid}", lambda text: text.replace(
        f'action="/cf/approvals/{sid}/approve"', f'action="{world.base}/cf/approvals/{sid}/approve"'))
    result = run_script(world, tmp_path)
    assert result.returncode == 0, result.stderr
    assert approve_posts(world) == [f"/cf/approvals/{sid}/approve"] and len(approvals(world, sid)) == 1


def test_form_with_extra_fields_posts_only_the_two_it_is_known_by(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "GET", f"/cf/approvals/{sid}", lambda text: text.replace(
        '<button', '<input type="hidden" name="slot_id" value="demo-next-slot"><button'))
    result = run_script(world, tmp_path)
    assert result.returncode == 0, result.stderr
    assert len(approvals(world, sid)) == 1 and approvals(world, world.ids["demo-next"]) == []


def test_an_answer_that_only_says_approved_is_not_proof(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    fake(world, "POST", f"/cf/approvals/{sid}/approve", lambda: Response(PANEL_OK, media_type="text/html"))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "the card read again does not show the approval" in result.stderr
    assert approvals(world, sid) == []


def test_answer_that_approves_and_refuses_at_once_is_a_failure(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "POST", f"/cf/approvals/{sid}/approve", lambda text: text.replace(
        "</section>", '<p class="alert alert-bad" role="alert">Could not save.</p></section>'))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "contradicts itself" in result.stderr


def test_answer_longer_than_the_limit_is_cut_off_even_when_its_start_says_approved(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "POST", f"/cf/approvals/{sid}/approve", lambda text: text.replace(
        "</section>", "<!--" + "x"*2_100_000 + '--><p class="alert alert-bad" role="alert">Not saved.</p></section>'))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "is longer than 2000000 bytes, so it is cut off and not trusted" in result.stderr


def test_card_read_again_that_still_offers_the_form_contradicts_the_answer(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    first: list[bytes] = []

    async def tamper(request, call_next):
        if request.method == "GET" and request.url.path == f"/cf/approvals/{sid}":
            response = await call_next(request)
            first.append(await read_body(response))
            return forged(response, first[0])  # the first card, again, after the approval was written
        return None
    world.fork.tamper = tamper
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "the card read again does not show the approval" in result.stderr
    assert len(approvals(world, sid)) == 1  # it was written; the script refuses to say so on the word of a stale card


@pytest.mark.parametrize("reply", [
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 400\r\nConnection: close\r\n\r\n<p class=\"alert alert-ok\">Approved</p>",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n40\r\n<p class=\"alert alert-ok\">Approved</p>",
], ids=["short-content-length", "chunked-cut-short"])
def test_answer_that_ends_before_it_should_is_cut_off(reply):
    module = load_script()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)

        def serve():
            connection, _ = server.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(reply)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = module.Client(f"http://127.0.0.1:{server.getsockname()[1]}")
        with pytest.raises(module.Failure, match="was cut off .* and is not trusted"):
            client.request("POST", "/approve", body=b"a=b")
        thread.join(10)


# secrets: registered when read, masked in every shape, server fields reduced to safe tokens -----------------------

def test_factory_token_in_an_error_answer_is_masked(make_world, tmp_path):
    world = make_world()

    async def tamper(request, call_next):
        if request.url.path != "/api/factory/token":
            return None
        token = json.loads(await read_body(await call_next(request)))["token"]
        return JSONResponse({"token": token, "detail": f"signing failed for {token}"}, status_code=500)
    world.fork.tamper = tamper
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "Postiz gave no factory token: HTTP 500: signing failed for ***" in result.stderr
    assert_nothing_leaked(world, result)


def test_csrf_on_a_card_without_the_form_is_masked(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-approved"]
    hostile(world, "GET", f"/cf/approvals/{sid}", lambda text: text.replace(
        "This post is already approved.", f"This post is already approved. csrf={csrf_of(text)}"))
    result = run_script(world, tmp_path, slot=sid)
    assert result.returncode == 1 and result.stdout == ""
    assert "no approve form on the card: This post is already approved. csrf=***" in result.stderr
    assert_nothing_leaked(world, result)


def test_csrf_in_an_error_answer_of_the_session_is_masked(make_world, tmp_path):
    world = make_world()
    fake(world, "GET", "/cf/session", lambda: JSONResponse(
        {"csrf": "csrf-from-error-9x", "detail": "expired for csrf-from-error-9x"}, status_code=500))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "cannot read the factory session: HTTP 500: expired for ***" in result.stderr
    assert "csrf-from-error-9x" not in result.stderr


ECHOES = {"as-sent": lambda value: value, "collapsed": lambda value: " ".join(value.split()), "url-path": quote,
          "url-strict": lambda value: quote(value, safe=""), "url-form": quote_plus,
          "json": lambda value: json.dumps(value)[1:-1]}


@pytest.mark.parametrize("shape", sorted(ECHOES))
def test_password_is_masked_in_every_shape_a_server_echoes_it(make_world, tmp_path, shape):
    world = make_world()
    odd = "xq  7Kd\t zv/+9"
    fake(world, "POST", "/api/auth/login",
         lambda: PlainTextResponse(f"Invalid user name or password ({ECHOES[shape](odd)})", status_code=400))
    result = run_script(world, tmp_path, password=odd)
    assert result.returncode == 1 and result.stdout == ""
    assert "Postiz login refused: HTTP 400: Invalid user name or password (***)" in result.stderr
    assert "7Kd" not in result.stderr and odd not in result.stderr


def test_password_with_repeated_whitespace_is_masked_when_the_forks_own_error_echoes_it(make_world, tmp_path):
    world = make_world()
    odd = "xq  7Kd\t zv"
    result = run_script(world, tmp_path, password=odd)  # the fork's 400 repeats the password it was sent
    assert result.returncode == 1 and result.stdout == ""
    assert "Invalid user name or password (***)" in result.stderr and "7Kd" not in result.stderr


def test_location_that_echoes_the_password_urlencoded_is_reduced_to_a_safe_token(make_world, tmp_path):
    world = make_world()
    odd = "pa ss/w0rd+Zq9"
    world.fork.password = odd
    sid = world.ids["demo-awaiting"]
    fake(world, "POST", "/cf/sso", lambda: Response(
        status_code=303, headers={"location": f"/{quote(odd, safe='')}/x?{quote_plus(odd)}"}))
    result = run_script(world, tmp_path, password=odd)
    assert result.returncode == 1 and result.stdout == ""
    assert f"factory sign-in sent the browser away from /cf/approvals/{sid} (first path segment: ?)" in result.stderr
    for shape in (odd, quote(odd), quote(odd, safe=""), quote_plus(odd), "Zq9"):
        assert shape not in result.stderr
    assert "/cf/session" not in world.fork.paths and approve_posts(world) == []


def test_location_whose_first_segment_is_a_secret_that_looks_like_a_token_is_masked(make_world, tmp_path):
    world = make_world()
    short = "Short-Pw_9z"  # a plain token: it passes the first-segment filter, so only the mask stands in front of it
    world.fork.password = short
    fake(world, "POST", "/cf/sso", lambda: Response(status_code=303, headers={"location": f"/{short}/x"}))
    result = run_script(world, tmp_path, password=short)
    assert result.returncode == 1 and result.stdout == ""
    assert "(first path segment: ***)" in result.stderr and short not in result.stderr


def test_location_whose_first_segment_is_a_long_login_value_is_dropped(make_world, tmp_path):
    world = make_world()
    fake(world, "POST", "/cf/sso", lambda: Response(
        status_code=303, headers={"location": f"/{next(iter(world.fork.auths))}/x"}))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and result.stdout == ""
    assert "(first path segment: ?)" in result.stderr
    assert_nothing_leaked(world, result)


@pytest.mark.parametrize("location", ["https://evil.test/cf/approvals/{sid}", "/cf/approvals/{sid}?x=1", "/cf/approvals/{sid}#x"],
                         ids=["other-origin", "query", "fragment"])
def test_sso_that_sends_the_browser_anywhere_but_the_card_is_refused(make_world, tmp_path, location):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    fake(world, "POST", "/cf/sso", lambda: Response(status_code=303, headers={"location": location.format(sid=sid)}))
    result = run_script(world, tmp_path)
    assert result.returncode == 1 and "factory sign-in sent the browser away from" in result.stderr
    assert approve_posts(world) == []


def test_tenant_the_server_reports_is_never_echoed(make_world, tmp_path):
    world = make_world()
    marker = "tenant-marker-4e1"
    fake(world, "GET", "/cf/session", lambda: JSONResponse({"tenant": f"{PASSWORD} {marker}", "csrf": "forged"}))
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr == "approve_via_admin: tenant mismatch; nothing was approved\n"
    assert approve_posts(world) == []


# the tenant check is bound to the session that posts ---------------------------------------------------------------

def test_session_cookie_that_changes_when_the_card_is_opened_stops_before_the_post(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "GET", f"/cf/approvals/{sid}", lambda text: text, cookies=("cf_session=hostile-session-value; Path=/cf",))
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 1 and result.stdout == ""
    assert "the card was opened under another session than the tenant check; nothing was sent" in result.stderr
    assert approve_posts(world) == [] and approvals(world, sid) == []
    assert "hostile-session-value" not in result.stderr


def test_card_whose_csrf_is_not_the_checked_sessions_stops_before_the_post(make_world, tmp_path):
    world = make_world()
    hostile(world, "GET", "/cf/session", lambda text: json.dumps({**json.loads(text), "csrf": "forged-csrf-value"}))
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 1 and result.stdout == ""
    assert "the card was opened under another session than the tenant check" in result.stderr
    assert approve_posts(world) == []


def test_session_cookie_that_changes_with_the_approval_answer_is_not_confirmed(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    hostile(world, "POST", f"/cf/approvals/{sid}/approve", lambda text: text,
            cookies=("cf_session=hostile-session-value; Path=/cf",))
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 1 and result.stdout == ""
    assert "the factory session changed during the approval; it is not confirmed, check the card" in result.stderr
    assert len(approvals(world, sid)) == 1  # written under the first session; the run does not vouch for it


def test_tenant_that_differs_after_the_post_is_not_confirmed(make_world, tmp_path):
    world = make_world()
    sid = world.ids["demo-awaiting"]
    reads: list[int] = []

    async def tamper(request, call_next):
        if request.method == "GET" and request.url.path == "/cf/session":
            reads.append(1)
            if len(reads) == 2:  # the read after the approval
                response = await call_next(request)
                data = json.loads(await read_body(response))
                return forged(response, json.dumps({**data, "tenant": "other"}).encode())
        return None
    world.fork.tamper = tamper
    result = run_script(world, tmp_path, tenant="demo")
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr == "approve_via_admin: tenant mismatch after the approval; it is not confirmed, check the card\n"
    assert len(reads) == 2 and len(approvals(world, sid)) == 1
