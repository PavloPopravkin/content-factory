"""Signed NEXT 3d admission using synthetic tenants, keys and clocks."""
from datetime import datetime, timezone

import pytest

from content_factory.shabbat import CHICAGO, check as shabbat_check
from content_factory.storage import utc_text
from guardkit import ORG, ORG_KEY, OTHER_KEY, OTHER_ORG, SECRET, build_world, second_tenant

ADMIT = "/policy/admit"
AGENT = {"phase": "automation", "org": ORG, "surface": "agent_tool", "action": "create_draft", "features": []}
EMAIL = {"phase": "automation", "org": None, "surface": "email", "action": "send", "features": []}
PLATFORM = {"key_id": "platform", "key": SECRET}
ALLOW = {"allow": True, "verdict": "allow", "code": "ok", "reasons": []}


@pytest.fixture
def world(store, tenant, tmp_path):
    return build_world(store, tenant, tmp_path)


def assert_denied(world, response, reason):
    world.signed(response)
    assert response.status_code == 403
    assert response.json() == {"allow": False, "verdict": "deny", "code": "denied", "reasons": [reason]}
    event = world.events()[-1]
    assert (event["verdict"], event["reasons"], event["ts"]) == ("deny", [reason], utc_text(world.clock()))
    assert (event["postiz_post_id"], event["slot_id"], event["attempt_id"], event["step"]) == ("", None, "", "unknown")
    return event


def test_agent_and_email_can_allow_without_creating_attempts(world):
    for body, auth in [(AGENT, {}), (EMAIL, PLATFORM)]:
        response = world.signed(world.call(ADMIT, body, **auth))
        assert response.status_code == 200 and response.json() == ALLOW
    assert world.attempts() == []


@pytest.mark.parametrize("other_has_postiz", [True, False])
def test_agent_uses_its_own_tenant_window_and_email_uses_every_tenant(world, other_has_postiz):
    other = second_tenant(world.store, world.tenant)
    if not other_has_postiz:
        other.postiz_org_id = other.postiz_api_key_ref = None
    other.shabbat_locations = [world.tenant.shabbat_locations[0].model_copy(update={
        "name": CHICAGO.name, "lat": CHICAGO.lat, "lon": CHICAGO.lon, "tz": CHICAGO.tz,
    })]
    world.tenants = [world.tenant, other]
    # Kyiv and the platform have reopened. Chicago is still within its window. Only the decision clock moves.
    world.clock.at = datetime(2026, 11, 7, 22, 30, tzinfo=timezone.utc)
    assert shabbat_check(world.clock(), world.tenant.shabbat_locations).allowed
    assert not shabbat_check(world.clock(), other.shabbat_locations).allowed

    assert world.signed(world.call(ADMIT, AGENT)).status_code == 200
    if other_has_postiz:
        response = world.call(ADMIT, {**AGENT, "org": OTHER_ORG}, key_id=OTHER_ORG, key=OTHER_KEY)
        event = assert_denied(world, response, "shabbat_window")
        assert (event["tenant_slug"], event["postiz_org_id"], event["path"]) == (other.slug, OTHER_ORG, "agent")
    event = assert_denied(world, world.call(ADMIT, EMAIL, **PLATFORM), "shabbat_window")
    assert (event["tenant_slug"], event["postiz_org_id"], event["path"]) == (None, "platform", "unknown")


def test_platform_locations_gate_both_surfaces(world, places_file):
    # Kyiv, the tenant's own place, has reopened. The place of the platform file is still within the window.
    places_file.write(("madrid", 40.4168, -3.7038, "Europe/Madrid"))
    world.clock.at = datetime(2026, 11, 7, 17, tzinfo=timezone.utc)
    assert_denied(world, world.call(ADMIT, AGENT), "shabbat_window")
    assert_denied(world, world.call(ADMIT, EMAIL, **PLATFORM), "shabbat_window")
    assert len(world.events()) == 2


@pytest.mark.parametrize("body,auth,reason", [
    ({**AGENT, "features": ["comments"]}, {}, "comments_disabled"),
    ({**AGENT, "org": OTHER_ORG}, {}, "org_key_mismatch"),
    ({**AGENT, "org": None}, {}, "org_key_mismatch"),
    (AGENT, PLATFORM, "platform_key"),
    (EMAIL, {}, "email_needs_platform_key"),
    ({**EMAIL, "org": ORG}, PLATFORM, "email_request_disabled"),
    ({**EMAIL, "action": "publish"}, PLATFORM, "email_request_disabled"),
    ({**EMAIL, "features": ["comments"]}, PLATFORM, "email_request_disabled"),
])
def test_disallowed_automation_is_signed_and_journaled(world, body, auth, reason):
    world.tenants = [world.tenant, second_tenant(world.store, world.tenant)]
    event = assert_denied(world, world.call(ADMIT, body, **auth), reason)
    assert event["postiz_org_id"] == auth.get("key_id", ORG)
    assert event["tenant_slug"] == (None if auth else world.tenant.slug)
    assert event["path"] == ("agent" if body["surface"] == "agent_tool" else "unknown")
    assert len(world.events()) == 1 and world.attempts() == []


@pytest.mark.parametrize("body", [
    {key: value for key, value in EMAIL.items() if key != field} for field in EMAIL
] + [
    {**EMAIL, "nonce": "n" * 32}, {**EMAIL, "surface": "provider"}, {**EMAIL, "action": 1},
    {**EMAIL, "action": ""}, {**EMAIL, "features": ["publish"]}, {**EMAIL, "features": "comments"},
    {**EMAIL, "org": 1},
])
def test_malformed_email_is_a_signed_400_and_has_no_policy_event(world, body):
    response = world.signed(world.call(ADMIT, body, **PLATFORM))
    assert response.status_code == 400 and response.json()["code"] == "bad_request"
    assert world.events() == []


def test_email_uses_the_same_authentication_and_nonce_checks(world):
    response = world.call(ADMIT, EMAIL, key_id="platform", key=ORG_KEY)
    assert response.status_code == 401 and "X-CF-Response-Signature" not in response.headers

    nonce = "n" * 32
    assert world.signed(world.call(ADMIT, EMAIL, nonce=nonce, **PLATFORM)).status_code == 200
    replay = world.signed(world.call(ADMIT, EMAIL, nonce=nonce, **PLATFORM))
    assert replay.status_code == 401 and replay.json()["code"] == "unauthorized"
    assert world.events() == []


def test_platform_email_permission_does_not_extend_to_publishing(world):
    assert world.signed(world.call(ADMIT, EMAIL, **PLATFORM)).status_code == 200
    reserve = world.reserve(**PLATFORM)
    assert reserve.status_code == 403 and reserve.json()["reasons"] == ["platform_key"]
    connect = {"phase": "step", "context": "connect",
               "request": {"method": "POST", "host": "api.telegram.org", "path": "/sendPhoto"}}
    provider = world.signed(world.call(ADMIT, connect, **PLATFORM))
    assert provider.status_code == 403 and provider.json()["reasons"] == ["connect_method_disabled"]
    assert world.attempts() == []
