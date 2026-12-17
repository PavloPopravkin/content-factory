"""scripts/approve_via_admin.py: approve a slot through the real admin, as a person does (NEXT 10, C5).

The factory admin is the real app served by uvicorn on 127.0.0.1. In front of it sits the one thing that is not ours,
the Postiz fork, reduced to its two endpoints (`POST /api/auth/login`, `GET /api/factory/token`); the token it signs
is a real HS256 token with the test secret. Both share one origin, as the gateway of the clean install does. The
script runs as a subprocess, like the operator runs it.
"""
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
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
    after_card = None                              # called once the card was rendered, before the client reads it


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
                and body.get("password") == PASSWORD and body.get("email") in USERS):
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
    assert "opened tenant 'demo', not 'other'; nothing was approved" in result.stderr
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
