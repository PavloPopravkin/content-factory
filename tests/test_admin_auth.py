"""Admin sign-in from the Postiz iframe (PLAN-PLATFORM 6.1 п.3, H12; task T5.1).

Done when: the app accepts a 60 second HS256 token from the Postiz fork, opens a session bound to the tenant that
owns the token's organisation, checks the Member's role on every page, and shows nothing of any other tenant.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sys
import time
import types

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import jwt
import pytest
import yaml

from content_factory.admin.app import PLATFORM_SCREENS, TENANT_SCREENS, app_from_env, create_app
from content_factory.admin.auth import (COOKIE, CSRF_HEADER, MAX_TOKEN_AGE, AuthSettings, link_postiz_user,
                                        unlink_postiz_user)
from content_factory.models import Member, Role
from content_factory.storage import Store

SECRET = "s" * 40
NOW = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)  # a Friday; the sign-in itself is not time-of-week gated
ORG_A, ORG_B = "org-a", "org-b"
SCREENS = [*TENANT_SCREENS, *PLATFORM_SCREENS]


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def org_keys(monkeypatch):
    """The Postiz organisation API keys the real policy app needs at start (each >= 16 bytes, invented)."""
    monkeypatch.setenv("POSTIZ_KEY_A", "a" * 40)
    monkeypatch.setenv("POSTIZ_KEY_B", "b" * 40)


@pytest.fixture
def settings():
    return AuthSettings(jwt_secret=SECRET.encode(), cookie_secure=False, platform_admins=frozenset({"u-root"}))


@pytest.fixture
def db_path(tmp_path, tenant):
    """Tenant `demo` (org-a) and tenant `other` (org-b), each with its own people. Postiz user ids are per person."""
    path = tmp_path / "factory.sqlite3"
    with Store(path) as store:
        store.migrate()
        tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG_A, "POSTIZ_KEY_A"
        store.register(tenant)
        other = tenant.model_copy(deep=True)
        other.slug, other.name = "other", "Other"
        other.channels[0].id = "other-feed"
        other.postiz_org_id, other.postiz_api_key_ref = ORG_B, "POSTIZ_KEY_B"
        store.register(other)
        for slug, people in {"demo": [("admin", "u-admin-a", 1), ("approver", "u-approver-a", 2),
                                      ("viewer", "u-viewer-a", 3), ("contributor", "u-contrib-a", 4)],
                             "other": [("admin", "u-admin-b", 10), ("approver", "u-approver-b", 11)]}.items():
            for role, postiz_user, tg in people:
                member = Member(tenant_slug=slug, tg_user_id=tg, role=Role(role), display_name=f"{role} {slug}",
                                language="en")
                store.add_member(member)
                link_postiz_user(store, slug, member.id, postiz_user)
    return path


@pytest.fixture
def app(db_path, settings, clock):
    return create_app(db_path, settings, clock=clock)


@pytest.fixture
def http(app):
    with TestClient(app, raise_server_exceptions=False) as http:
        yield http


def mint(user="u-admin-a", org=ORG_A, *, secret=SECRET, ttl=MAX_TOKEN_AGE, issued=NOW, jti=None, alg="HS256",
         iss="postiz-cf", aud="content-factory", drop=(), **extra):
    claims = {"sub": user, "org": org, "iss": iss, "aud": aud, "iat": int(issued.timestamp()),
              "exp": int(issued.timestamp()) + ttl, "jti": jti or f"jti-{time.monotonic_ns()}", **extra}
    for name in drop:
        claims.pop(name)
    return jwt.encode(claims, secret, algorithm=alg)


def opens_session(response) -> bool:
    """True when the response hands out a session cookie (a refusal may instead clear one, which is not a session)."""
    header = response.headers.get("set-cookie", "").lower()
    return f"{COOKIE}=" in header and "max-age=0" not in header


def sign_in(http, token, **fields):
    """The way the Postiz page does it (FACTORY-P2-SSO.md section 3): a urlencoded form POST, never the URL."""
    return http.post("/cf/sso", data={"token": token, **fields}, follow_redirects=False)


def login(http, user="u-admin-a", org=ORG_A, **kw):
    response = sign_in(http, mint(user, org, **kw))
    assert response.status_code == 303, response.text
    return response


def events(db_path, tenant, event):
    with Store(db_path) as store:
        return [json.loads(r[0]) for r in store.db.execute(
            "SELECT details FROM event_log WHERE tenant_slug=? AND event=? ORDER BY at,rowid", (tenant, event))]


def sessions(db_path):
    with Store(db_path) as store:
        return store.db.execute("SELECT * FROM admin_session").fetchall()


# --- the happy path ----------------------------------------------------------------------------------------

def test_token_opens_a_session_bound_to_the_organisations_tenant(http, db_path):
    response = login(http)
    assert response.headers["location"] == "/cf/"
    me = http.get("/cf/session").json()
    assert (me["tenant"], me["role"], me["platform_admin"], me["display_name"]) == ("demo", "admin", False, "admin demo")
    page = http.get("/cf/plan")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert 'data-tenant="demo"' in page.text
    [login_event] = events(db_path, "demo", "admin_login")
    assert login_event["postiz_user_id"] == "u-admin-a" and login_event["role"] == "admin"


def test_cookie_is_httponly_lax_scoped_and_secure_by_default(db_path, clock):
    strict = create_app(db_path, AuthSettings(jwt_secret=SECRET.encode()), clock=clock)
    with TestClient(strict, raise_server_exceptions=False, base_url="https://testserver") as https:
        header = sign_in(https, mint()).headers["set-cookie"].lower()
    assert f"{COOKIE}=" in header
    assert all(part in header for part in ("httponly", "secure", "samesite=lax", "path=/cf"))


def test_session_is_stored_only_as_a_hash(http, db_path):
    login(http)
    [row] = sessions(db_path)
    assert http.cookies[COOKIE] not in tuple(row) and len(row["session_hash"]) == 64


def test_pages_are_not_cacheable_and_only_our_origin_may_frame_them(http):
    for response in (http.get("/cf/plan"), login(http), http.get("/cf/plan")):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-security-policy"] == (
            "frame-ancestors 'self'; default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; media-src 'self'; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'")
        assert response.headers["referrer-policy"] == "no-referrer"


def test_next_is_a_path_inside_the_mount_and_anything_else_means_home(http):
    # The sender's own values: the menu item sends "/", a deep link "/plan" or "/approvals/<id>".
    for sent, expected in (("/", "/cf/"), ("/plan", "/cf/plan"), ("/approvals/9f2c-41", "/cf/approvals/9f2c-41")):
        assert sign_in(http, mint(), next=sent).headers["location"] == expected, sent
    assert sign_in(http, mint()).headers["location"] == "/cf/"  # no next at all
    for bad in ("https://evil.test/plan", "//evil.test", "/../x", "/a/../b", "/./x", "/x?y=1", "/.hidden", "\\\\evil.test",
                "plan", "/%2e%2e/x", "/x y", "/x\n/cf/y"):
        response = sign_in(http, mint(), next=bad)
        assert response.status_code == 303, bad
        assert response.headers["location"] == "/cf/", bad  # never an off-site or off-mount redirect


def test_the_menu_entry_lands_on_the_plan(http):
    assert sign_in(http, mint(), next="/").headers["location"] == "/cf/"
    assert http.get("/cf/", follow_redirects=False).headers["location"] == "/cf/plan"
    assert http.get("/cf", follow_redirects=False).headers["location"] == "/cf/plan"
    page = http.get("/cf/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert 'data-tenant="demo"' in page.text


def test_the_token_is_never_taken_from_the_url(http, db_path):
    token = mint()
    # The retired GET entry is gone, and a token in the query string of the POST is ignored.
    assert http.get("/cf/auth", params={"token": token}, follow_redirects=False).status_code == 404
    assert http.get("/cf/sso", params={"token": token}, follow_redirects=False).status_code == 405
    query_only = http.post("/cf/sso", params={"token": token}, data={"next": "/plan"}, follow_redirects=False)
    assert query_only.status_code == 401 and not sessions(db_path)
    assert sign_in(http, token).status_code == 303  # the token itself was not spent by the attempts above


def test_the_form_must_be_one_small_urlencoded_body(http, db_path):
    token = mint()
    assert http.post("/cf/sso", json={"token": token}, follow_redirects=False).status_code == 415
    assert http.post("/cf/sso", content=f"token={token}", headers={"content-type": "text/plain"},
                     follow_redirects=False).status_code == 415
    assert http.post("/cf/sso", data={"token": "x" * 200_000}, follow_redirects=False).status_code == 413
    assert http.post("/cf/sso", content="token=\xe9", headers={"content-type": "application/x-www-form-urlencoded"},
                     follow_redirects=False).status_code == 400
    assert http.post("/cf/sso", data={"token": [token, token]}, follow_redirects=False).status_code == 401  # ambiguous
    assert not sessions(db_path)
    assert sign_in(http, token).status_code == 303


# --- the token ---------------------------------------------------------------------------------------------

def test_token_works_once(http):
    token = mint(jti="once")
    assert sign_in(http, token).status_code == 303
    again = sign_in(http, token)
    assert again.status_code == 401 and not opens_session(again)


def test_a_refused_token_is_still_spent(http):
    token = mint("u-nobody", jti="spent-on-refusal")
    assert sign_in(http, token).status_code == 403
    assert sign_in(http, token).status_code == 401


def test_concurrent_exchange_of_one_token_yields_one_session(app, db_path):
    token = mint(jti="race")

    def attempt(_):
        with TestClient(app, raise_server_exceptions=False) as client:
            return sign_in(client, token).status_code

    with ThreadPoolExecutor(8) as pool:
        codes = sorted(pool.map(attempt, range(8)))
    assert codes.count(303) == 1 and set(codes) <= {303, 401, 503}
    assert len(sessions(db_path)) == 1


def test_expired_token_is_refused(http, clock):
    token = mint()
    clock.now = NOW + timedelta(seconds=MAX_TOKEN_AGE + 10)
    assert sign_in(http, token).status_code == 401


def test_clock_skew_within_the_leeway_is_tolerated(http, clock):
    clock.now = NOW + timedelta(seconds=MAX_TOKEN_AGE + 3)
    assert sign_in(http, mint()).status_code == 303


def test_token_from_the_future_is_refused(http, clock):
    clock.now = NOW - timedelta(minutes=5)
    assert sign_in(http, mint()).status_code == 401


@pytest.mark.parametrize("ttl", [MAX_TOKEN_AGE + 1, 3600, 0, -5])
def test_a_token_that_lives_longer_than_60_seconds_is_refused(http, ttl):
    assert sign_in(http, mint(ttl=ttl)).status_code == 401


@pytest.mark.parametrize("claim", ["exp", "iat", "sub", "org", "jti", "aud", "iss"])
def test_every_claim_is_required(http, claim):
    assert sign_in(http, mint(drop=(claim,))).status_code == 401


@pytest.mark.parametrize("claims", [{"iss": "someone-else"}, {"aud": "other-service"}, {"aud": ["a", "b"]},
                                    {"sub": 12345}, {"org": ""}, {"jti": "a b"}, {"sub": "x" * 200},
                                    {"sub": "u-admin-a; DROP TABLE member"}])
def test_wrong_or_malformed_claims_are_refused(http, claims):
    assert sign_in(http, mint(**claims)).status_code == 401


def test_token_signed_with_another_secret_is_refused(http):
    assert sign_in(http, mint(secret="x" * 40)).status_code == 401


def test_only_hs256_is_accepted(http):
    unsigned = jwt.encode({"sub": "u-admin-a", "org": ORG_A, "iss": "postiz-cf", "aud": "content-factory",
                           "iat": int(NOW.timestamp()), "exp": int(NOW.timestamp()) + 60, "jti": "none-alg"},
                          None, algorithm="none")
    assert sign_in(http, unsigned).status_code == 401
    assert sign_in(http, mint(alg="HS384", secret="s" * 64)).status_code == 401
    assert sign_in(http, mint(alg="HS512", secret="s" * 64)).status_code == 401


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c", "x" * 5000, "eyJhbGciOiJIUzI1NiJ9.e30."])
def test_garbage_tokens_are_refused(http, token):
    assert sign_in(http, token).status_code == 401


# --- who the user is, and what a token cannot claim ------------------------------------------------------------

def test_role_claims_in_the_token_are_ignored(http):
    login(http, "u-viewer-a", role="SUPERADMIN", admin=True, tenant="other", platform_admin=True, roles=["admin"],
          is_superadmin=True)
    me = http.get("/cf/session").json()
    assert (me["tenant"], me["role"], me["platform_admin"]) == ("demo", "viewer", False)
    assert http.get("/cf/policy").status_code == 403
    assert http.get("/cf/bots").status_code == 403


def test_unknown_organisation_gets_no_session(http, db_path):
    assert sign_in(http, mint(org="org-unknown")).status_code == 403
    assert http.get("/cf/session").status_code == 401 and not sessions(db_path)


def test_user_who_is_not_a_member_gets_no_session_and_the_attempt_is_journaled(http, db_path):
    assert sign_in(http, mint("u-stranger")).status_code == 403
    assert not sessions(db_path)
    [denied] = events(db_path, "demo", "admin_login_denied")
    assert denied["postiz_user_id"] == "u-stranger"


@pytest.mark.parametrize("user,org", [("u-admin-b", ORG_A), ("u-admin-a", ORG_B), ("u-approver-b", ORG_A)])
def test_a_member_of_one_tenant_cannot_enter_through_the_other_ones_organisation(http, db_path, user, org):
    assert sign_in(http, mint(user, org)).status_code == 403
    assert not sessions(db_path)


def test_other_tenant_is_invisible_to_the_session_of_this_one(http):
    login(http, "u-admin-a")
    # Whatever the request names, the tenant is the session's: there is no parameter that switches it.
    for path in ("/cf/plan?tenant=other", "/cf/plan?tenant_slug=other&org=org-b", "/cf/session?tenant=other"):
        response = http.get(path)
        if path.startswith("/cf/session"):
            assert response.json()["tenant"] == "demo"
        else:
            assert 'data-tenant="demo"' in response.text
    assert 'data-tenant="demo"' in http.get("/cf/plan", headers={"X-Tenant": "other", "X-Postiz-Org": ORG_B}).text
    other = TestClient(http.app)
    assert sign_in(other, mint("u-admin-b", ORG_B)).status_code == 303
    assert 'data-tenant="other"' in other.get("/cf/plan").text
    assert 'data-tenant="demo"' in http.get("/cf/plan").text


def test_the_same_postiz_user_in_two_tenants_gets_the_role_of_the_organisation_they_came_through(http, db_path):
    with Store(db_path) as store:
        member = Member(tenant_slug="other", tg_user_id=20, role=Role.VIEWER, display_name="Dual", language="en")
        store.add_member(member)
        link_postiz_user(store, "other", member.id, "u-admin-a")
    login(http, "u-admin-a", ORG_A)
    assert http.get("/cf/session").json()["role"] == "admin"
    login(http, "u-admin-a", ORG_B)
    me = http.get("/cf/session").json()
    assert (me["tenant"], me["role"]) == ("other", "viewer")


# --- roles on every screen ---------------------------------------------------------------------------------------

EXPECTED = {
    "u-admin-a": {s for s, roles in TENANT_SCREENS.items() if Role.ADMIN in roles},
    "u-approver-a": {s for s, roles in TENANT_SCREENS.items() if Role.APPROVER in roles},
    "u-viewer-a": set(),
    "u-contrib-a": set(),
}


def test_the_plan_screens_match_section_6_2():
    assert {s: sorted(r.value for r in roles) for s, roles in TENANT_SCREENS.items()} == {
        "inbox": ["admin"], "library": ["admin"], "plan": ["admin", "approver"], "approvals": ["approver"],
        "policy": ["admin"], "channels": ["admin"], "journal": ["admin"], "members": ["admin"], "health": ["admin"]}
    assert PLATFORM_SCREENS == ("bots", "tenants")


@pytest.mark.parametrize("user", sorted(EXPECTED))
def test_each_role_opens_exactly_its_screens(http, user):
    login(http, user)
    for screen in SCREENS:
        status = http.get(f"/cf/{screen}").status_code
        assert status == (200 if screen in EXPECTED[user] else 403), (user, screen, status)
    assert http.get("/cf/session").status_code == 200  # every member may ask who they are


def test_admin_is_not_an_approver(http):
    login(http, "u-admin-a")
    assert http.get("/cf/approvals").status_code == 403


@pytest.mark.parametrize("screen", SCREENS)
def test_without_a_session_nothing_opens(http, screen):
    assert http.get(f"/cf/{screen}").status_code == 401


def test_a_forged_or_foreign_cookie_opens_nothing(http):
    for value in ("", "x", "a" * 43, "a" * 500):
        http.cookies.set(COOKIE, value, path="/cf")
        assert http.get("/cf/plan").status_code == 401, value


def test_platform_admin_reaches_platform_screens_but_gets_no_tenant_role(http):
    login(http, "u-root", ORG_A)  # not a member of demo
    me = http.get("/cf/session").json()
    assert (me["tenant"], me["role"], me["platform_admin"]) == ("demo", None, True)
    assert {s for s in SCREENS if http.get(f"/cf/{s}").status_code == 200} == set(PLATFORM_SCREENS)


def test_platform_admin_whose_organisation_is_not_a_tenant_still_signs_in(http):
    login(http, "u-root", "org-platform")
    me = http.get("/cf/session").json()
    assert (me["tenant"], me["role"], me["platform_admin"]) == (None, None, True)
    assert http.get("/cf/bots").status_code == 200 and http.get("/cf/plan").status_code == 403


def test_a_tenant_admin_is_not_a_platform_admin(http):
    login(http, "u-admin-a", role="SUPERADMIN")
    assert http.get("/cf/tenants").status_code == 403


# --- rights are re-read on every request -------------------------------------------------------------------------

def test_demoting_a_member_takes_effect_on_the_next_click(http, db_path):
    login(http, "u-admin-a")
    assert http.get("/cf/policy").status_code == 200
    with Store(db_path) as store, store.db:
        store.db.execute("UPDATE member SET role='viewer' WHERE tenant_slug='demo' AND tg_user_id=1")
    assert http.get("/cf/policy").status_code == 403


def test_unlinking_the_postiz_user_ends_the_session(http, db_path):
    login(http, "u-admin-a")
    with Store(db_path) as store:
        unlink_postiz_user(store, "demo", "u-admin-a")
    assert http.get("/cf/plan").status_code == 401
    [row] = sessions(db_path)
    assert row["revoked_at"] is not None
    assert events(db_path, "demo", "postiz_user_unlinked")


def test_unlink_and_relink_to_someone_else_before_the_next_click_does_not_hand_over_the_cookie(http, db_path):
    login(http, "u-admin-a")
    with Store(db_path) as store:
        unlink_postiz_user(store, "demo", "u-admin-a")
        # An operator moves the same Postiz user to another Member (here the approver) straight away.
        store.db.execute("DELETE FROM member_postiz_user WHERE tenant_slug='demo' AND postiz_user_id='u-approver-a'")
        approver = store.db.execute("SELECT id FROM member WHERE tenant_slug='demo' AND role='approver'").fetchone()[0]
        link_postiz_user(store, "demo", approver, "u-admin-a")
    assert http.get("/cf/session").status_code == 401
    assert all(row["revoked_at"] is not None for row in sessions(db_path))


def test_a_session_is_bound_to_the_member_it_was_opened_for(http, db_path):
    """Even without `unlink_postiz_user` (a direct repoint of the link), another Member never inherits the cookie."""
    login(http, "u-admin-a")
    with Store(db_path) as store, store.db:
        approver = store.db.execute("SELECT id FROM member WHERE tenant_slug='demo' AND role='approver'").fetchone()[0]
        store.db.execute("DELETE FROM member_postiz_user WHERE tenant_slug='demo' AND postiz_user_id='u-approver-a'")
        store.db.execute("UPDATE member_postiz_user SET member_id=? WHERE tenant_slug='demo' AND postiz_user_id='u-admin-a'",
                         (approver,))
    assert http.get("/cf/session").status_code == 401
    assert sessions(db_path)[0]["revoked_at"] is not None


def test_a_refused_sign_in_ends_the_session_the_browser_held(http, db_path):
    """Postiz logout and a change of Postiz user never reach us: the failed exchange is the only signal."""
    login(http, "u-admin-a")
    assert http.get("/cf/plan").status_code == 200
    old_cookie = http.cookies[COOKIE]
    response = sign_in(http, mint("u-stranger"))  # B signs in to Postiz in the same browser and is not a member
    assert response.status_code == 403
    assert f"{COOKIE}=" in response.headers["set-cookie"] and "max-age=0" in response.headers["set-cookie"].lower()
    assert http.get("/cf/session").status_code == 401 and http.get("/cf/plan").status_code == 401
    http.cookies.set(COOKIE, old_cookie, path="/cf")  # even a copy of the old cookie is dead
    assert http.get("/cf/session").status_code == 401
    assert all(row["revoked_at"] is not None for row in sessions(db_path))


@pytest.mark.parametrize("failure", ["expired", "replayed", "garbage", "no-token", "unknown-org"])
def test_every_kind_of_failed_sign_in_ends_the_previous_session(http, clock, failure):
    login(http, "u-admin-a")
    token = {"expired": lambda: mint(issued=NOW - timedelta(hours=1)), "replayed": lambda: mint(jti="used-before"),
             "garbage": lambda: "garbage", "no-token": lambda: "", "unknown-org": lambda: mint(org="org-unknown")}[failure]()
    if failure == "replayed":
        assert sign_in(http, token).status_code == 303
        http.cookies.clear()
        login(http, "u-admin-a")
    assert sign_in(http, token).status_code in (401, 403)
    assert http.get("/cf/session").status_code == 401


def test_a_successful_sign_in_replaces_the_session_the_browser_held(http, app, db_path):
    login(http, "u-admin-a")
    first = http.cookies[COOKIE]
    login(http, "u-approver-a")  # same browser, another confirmed person
    second = http.cookies[COOKIE]
    assert first != second and http.get("/cf/session").json()["role"] == "approver"
    stale = TestClient(app, raise_server_exceptions=False)
    stale.cookies.set(COOKIE, first, path="/cf")
    assert stale.get("/cf/session").status_code == 401  # the first person's cookie no longer opens anything
    assert sorted(row["revoked_at"] is None for row in sessions(db_path)) == [False, True]


def test_a_failed_sign_in_without_any_session_is_just_a_refusal(http, db_path):
    response = sign_in(http, mint("u-stranger"))
    assert response.status_code == 403 and not sessions(db_path)


@pytest.mark.parametrize("claims", [{"iat": float("nan"), "exp": float("nan")}, {"exp": float("inf")},
                                    {"iat": float("-inf"), "exp": float("inf")}, {"iat": float("nan")}])
def test_non_finite_times_are_refused(http, claims):
    assert sign_in(http, mint(**claims)).status_code == 401


def test_moving_the_organisation_to_another_tenant_ends_the_session(http, db_path, tenant):
    login(http, "u-admin-a")
    with Store(db_path) as store, store.db:
        store.db.execute("UPDATE tenant SET postiz_org_id='org-moved' WHERE tenant_slug='demo'")
    assert http.get("/cf/plan").status_code == 401


def test_organisation_handed_to_another_tenant_does_not_carry_the_old_session_over(http, db_path):
    """The user belongs to both tenants, so a lookup alone would succeed in the new one with another role."""
    with Store(db_path) as store:
        member = Member(tenant_slug="other", tg_user_id=20, role=Role.VIEWER, display_name="Dual", language="en")
        store.add_member(member)
        link_postiz_user(store, "other", member.id, "u-admin-a")
    login(http, "u-admin-a", ORG_A)
    assert http.get("/cf/session").json()["tenant"] == "demo"
    with Store(db_path) as store, store.db:
        store.db.execute("UPDATE tenant SET postiz_org_id='org-parked' WHERE tenant_slug='demo'")
        store.db.execute("UPDATE tenant SET postiz_org_id=? WHERE tenant_slug='other'", (ORG_A,))
    assert http.get("/cf/session").status_code == 401
    assert http.get("/cf/plan").status_code == 401


def test_removing_a_platform_admin_from_settings_ends_their_rights(db_path, clock, settings):
    first = TestClient(create_app(db_path, settings, clock=clock), raise_server_exceptions=False)
    assert sign_in(first, mint("u-root", "org-platform")).status_code == 303
    cookie = first.cookies[COOKIE]
    demoted = TestClient(create_app(db_path, AuthSettings(jwt_secret=SECRET.encode(), cookie_secure=False), clock=clock),
                         raise_server_exceptions=False)
    demoted.cookies.set(COOKIE, cookie, path="/cf")
    assert demoted.get("/cf/bots").status_code == 401


def test_session_expires_with_the_clock(http, clock, settings):
    login(http)
    clock.now = NOW + settings.session_ttl - timedelta(seconds=1)
    assert http.get("/cf/plan").status_code == 200
    clock.now = NOW + settings.session_ttl
    assert http.get("/cf/plan").status_code == 401


def test_link_cannot_cross_tenants(db_path):
    with Store(db_path) as store:
        foreign = store.members("other")[0]
        with pytest.raises(ValueError):
            link_postiz_user(store, "demo", foreign.id, "u-new")
        with pytest.raises(ValueError):  # a Postiz user is one member of a tenant
            link_postiz_user(store, "demo", store.members("demo")[1].id, "u-admin-a")
        with pytest.raises(ValueError):
            link_postiz_user(store, "demo", store.members("demo")[0].id, "has space")


# --- CSRF and logout -------------------------------------------------------------------------------------------

def test_logout_needs_the_csrf_token_and_ends_the_session(http):
    login(http)
    assert http.post("/cf/logout").status_code == 403
    assert http.post("/cf/logout", headers={CSRF_HEADER: "wrong"}).status_code == 403
    assert http.get("/cf/plan").status_code == 200
    csrf = http.get("/cf/session").json()["csrf"]
    assert http.post("/cf/logout", headers={CSRF_HEADER: csrf}).status_code == 204
    assert http.get("/cf/plan").status_code == 401


def test_a_revoked_session_stays_revoked_even_with_the_old_cookie(http):
    login(http)
    cookie, csrf = http.cookies[COOKIE], http.get("/cf/session").json()["csrf"]
    http.post("/cf/logout", headers={CSRF_HEADER: csrf})
    http.cookies.set(COOKIE, cookie, path="/cf")
    assert http.get("/cf/plan").status_code == 401


def test_csrf_token_of_another_session_does_not_work(http, app):
    login(http, "u-admin-a")
    other = TestClient(app, raise_server_exceptions=False)
    assert sign_in(other, mint("u-admin-b", ORG_B)).status_code == 303
    stolen = other.get("/cf/session").json()["csrf"]
    assert http.post("/cf/logout", headers={CSRF_HEADER: stolen}).status_code == 403


# --- fail closed and wiring ------------------------------------------------------------------------------------

def test_a_broken_database_denies_instead_of_opening(db_path, settings, clock, tmp_path):
    app = create_app(db_path, settings, clock=clock)
    with TestClient(app, raise_server_exceptions=False) as http:
        with Store(db_path) as store, store.db:
            store.db.execute("DROP TABLE admin_token_use")
        response = sign_in(http, mint())
        assert response.status_code == 503 and not opens_session(response)
        assert http.get("/cf/plan").status_code == 401


def test_start_fails_when_the_admin_tables_are_missing(tmp_path, settings):
    old = tmp_path / "old"
    old.mkdir()
    for name in ("001_core.sql", "002_recovery.sql", "003_platform.sql", "004_approval_v2.sql"):
        (old / name).write_text((Path(__file__).parents[1] / "migrations" / name).read_text())
    with Store(tmp_path / "old.sqlite3") as store:
        store.migrate(old)
    with pytest.raises(RuntimeError, match="admin tables"):
        create_app(tmp_path / "old.sqlite3", settings)
    with pytest.raises(RuntimeError, match="does not exist"):
        create_app(tmp_path / "missing.sqlite3", settings)


@pytest.mark.parametrize("secret", [b"", b"short", b"x" * 31])
def test_a_weak_secret_stops_the_start(secret):
    with pytest.raises(ValueError, match="at least"):
        AuthSettings(jwt_secret=secret)


def test_settings_from_env():
    with pytest.raises(ValueError, match="CF_ADMIN_JWT_SECRET"):
        AuthSettings.from_env({})
    configured = AuthSettings.from_env({"CF_ADMIN_JWT_SECRET": SECRET, "CF_PLATFORM_ADMINS": " u-root, u-two ,"})
    assert configured.platform_admins == {"u-root", "u-two"} and configured.cookie_secure
    assert not AuthSettings.from_env({"CF_ADMIN_JWT_SECRET": SECRET, "CF_ADMIN_COOKIE_SECURE": "0"}).cookie_secure
    assert SECRET not in repr(configured)
    with pytest.raises(ValueError, match="platform admin"):
        AuthSettings.from_env({"CF_ADMIN_JWT_SECRET": SECRET, "CF_PLATFORM_ADMINS": "bad id"})


def policy_stub() -> FastAPI:
    """Shaped like T1.5's `content_factory.api.policy.create_app`: a whole application with its own route."""
    policy = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @policy.post("/policy/admit")
    async def admit(request: Request):
        return {"allow": False, "saw": (await request.body()).decode()}

    return policy


def test_policy_api_is_mounted_beside_the_admin_pages_and_has_its_own_auth(db_path, settings, clock):
    with TestClient(create_app(db_path, settings, policy_app=policy_stub(), clock=clock),
                    raise_server_exceptions=False) as http:
        # no admin session needed or consulted, and the body reaches the policy app untouched
        assert http.post("/policy/admit", content=b'{"x":1}').json() == {"allow": False, "saw": '{"x":1}'}
        assert http.get("/cf/plan").status_code == 401  # mounting it opened nothing of the admin side
        assert http.get("/cf/nothing-here").status_code == 404
        assert http.post("/cf/sso", data={"token": "garbage"}, follow_redirects=False).status_code == 401
    with TestClient(create_app(db_path, settings, clock=clock), raise_server_exceptions=False) as http:
        assert http.post("/policy/admit").status_code == 404  # no app, no answer: the guard reads that as deny


def test_the_real_policy_app_mounts_beside_the_admin_pages(db_path, settings, clock, tenant, org_keys):
    """Runs once T1.5 is in the tree. Its app is whole (own signature check), so the admin side adds nothing to it."""
    policy = pytest.importorskip("content_factory.api.policy")
    app = policy.create_app(db_path=db_path, tenants=[tenant], secret="k" * 40)
    with TestClient(create_app(db_path, settings, policy_app=app, clock=clock), raise_server_exceptions=False) as http:
        refused = http.post("/policy/admit", content=b"{}")
        assert refused.status_code == 401 and refused.json()["allow"] is False  # unsigned: the policy app's own answer
        assert http.get("/cf/plan").status_code == 401
        assert sign_in(http, mint()).status_code == 303


def test_entrypoint_mounts_what_the_policy_module_builds(db_path, monkeypatch):
    """The seam with T1.5: the module exposes `app_from_env()` and no `router`."""
    api = types.ModuleType("content_factory.api")
    api.__path__ = []
    module = types.ModuleType("content_factory.api.policy")
    module.app_from_env = policy_stub
    monkeypatch.setitem(sys.modules, "content_factory.api", api)
    monkeypatch.setitem(sys.modules, "content_factory.api.policy", module)
    monkeypatch.setenv("CF_DB", str(db_path))
    monkeypatch.setenv("CF_ADMIN_JWT_SECRET", SECRET)
    with TestClient(app_from_env(), raise_server_exceptions=False) as http:
        assert http.post("/policy/admit", content=b"{}").json()["allow"] is False
        assert http.get("/cf/plan").status_code == 401


def test_entrypoint_builds_the_app_from_the_environment(db_path, tmp_path, monkeypatch, org_keys):
    # T1.5 is in the tree, so the entrypoint also builds the real policy app from its own environment.
    root = tmp_path / "tenants"
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", root / "demo")
    config = yaml.safe_load((root / "demo/tenant.yaml").read_text())
    config["postiz_org_id"], config["postiz_api_key_ref"] = ORG_A, "POSTIZ_KEY_A"
    (root / "demo/tenant.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setenv("CF_DB", str(db_path))
    monkeypatch.setenv("CF_ADMIN_JWT_SECRET", SECRET)
    monkeypatch.setenv("CF_TENANTS_ROOT", str(root))
    monkeypatch.setenv("CF_POLICY_HMAC_SECRET", "k" * 40)
    with TestClient(app_from_env(), raise_server_exceptions=False) as http:
        assert http.get("/cf/plan").status_code == 401
        refused = http.post("/policy/admit", content=b"{}")  # unsigned: the real policy app's own answer
        assert refused.status_code == 401 and refused.json()["allow"] is False
    monkeypatch.delenv("CF_ADMIN_JWT_SECRET")
    with pytest.raises(ValueError, match="CF_ADMIN_JWT_SECRET"):
        app_from_env()


def test_the_api_documentation_is_not_served(http):
    assert all(http.get(path).status_code == 404 for path in ("/docs", "/redoc", "/openapi.json"))
