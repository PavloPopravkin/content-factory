from pathlib import Path
import shutil

import pytest
from typer.testing import CliRunner
import yaml

from content_factory.api.policy import create_app
from content_factory.cli import app
from content_factory.config import Tenant, load_tenant
from content_factory.health import HealthConfig
from content_factory.models import ActivePublisher, ApprovalMode, TenantKind

DEMO = Path(__file__).parents[1] / "examples/tenants/demo"


def test_full_demo():
    tenant = load_tenant(DEMO)
    assert tenant.schema_version == 1
    assert tenant.channels[0].publisher == "dry"
    assert tenant.schedule.blackout[0].from_ == "fri 15:00"
    assert Tenant.model_validate_json(tenant.model_dump_json(by_alias=True)) == tenant


def test_yourhelp_shadow_tenant(tmp_path):
    tenant = load_tenant(Path(__file__).parents[1] / "tenants/yourhelp/tenant.yaml")
    assert tenant.slug == "yourhelp"
    assert tenant.kind == TenantKind.CHARITY
    assert tenant.approval_mode == ApprovalMode.NONE
    assert [(loc.name, loc.tz) for loc in tenant.shabbat_locations] == [("kyiv", "Europe/Kyiv")]
    assert {channel.type for channel in tenant.channels} == {"fb_page", "ig", "tg_channel"}
    assert len(tenant.channels) == 3
    assert all(channel.publisher == "dry" for channel in tenant.channels)
    assert all(channel.active_publisher == ActivePublisher.LEGACY_YOURHELP for channel in tenant.channels)
    # The shadow Postiz organisation lives only in the copy deploy/shadow/entry.sh writes at start: the shared YAML
    # must not make the policy API or the health watchdog of any other deployment expect a Postiz key.
    assert (tenant.postiz_org_id, tenant.postiz_api_key_ref) == (None, None)
    create_app(db_path=tmp_path / "policy.sqlite3", tenants=[tenant], secret="p" * 32, keys={})
    HealthConfig(tmp_path / "factory.sqlite3", tmp_path / "health.sqlite3", (tenant,), "bot", "CF_ALERT_BOT_TOKEN", 1)


@pytest.mark.parametrize("field,value,expected", [
    ("schema_version", 2, "schema_version"),
    ("slug", "../other", "slug"),
    ("timezone", "Moon/Sea", "timezone"),
    ("languages", {"content": [], "ops": "en", "contributors": ["en"]}, "content"),
    ("unknown", 1, "Extra inputs"),
])
def test_invalid_top_level(tenant, field, value, expected):
    data = tenant.model_dump(mode="json", by_alias=True)
    data[field] = value
    with pytest.raises(ValueError, match=expected):
        Tenant.model_validate(data)


@pytest.mark.parametrize("path,value", [
    (("channels", 0, "secret_ref"), "1234:actual-token"),
    (("channels", 0, "token"), "forbidden"),
    (("channels", 0, "publisher"), "unknown"),
    (("channels", 0, "capabilities"), ["invented"]),
    (("schedule", "daily_caps"), {"post": 1}),
    (("schedule", "daily_caps"), {"post": -1, "reel": 2, "story": 2}),
    (("schedule", "min_gap_minutes"), -1),
    (("schedule", "hours"), ["99:00", "24:00"]),
    (("schedule", "hours"), ["00:00", "00:00"]),
    (("schedule", "blackout"), [{"type": "weekly", "from": "friday 15:00", "to": "sat 21:00"}]),
    (("schedule", "blackout"), [{"type": "weekly", "from": "fri 15:00", "to": "fri 15:00"}]),
    (("schedule", "blackout"), [{"type": "sunset_shabbat", "lat": 91, "lon": 0,
                                "margin_before_min": 30, "margin_after_min": 70}]),
])
def test_invalid_nested(tenant, path, value):
    data = tenant.model_dump(mode="json", by_alias=True)
    current = data
    for part in path[:-1]:
        current = current[part]
    current[path[-1]] = value
    with pytest.raises(ValueError):
        Tenant.model_validate(data)


def test_duplicate_channels(tenant):
    data = tenant.model_dump(mode="json", by_alias=True)
    data["channels"] *= 2
    with pytest.raises(ValueError, match="unique"):
        Tenant.model_validate(data)


@pytest.mark.parametrize("publisher,channel_type", [("telegram", "ig"), ("meta", "yt")])
def test_wrong_publisher_type(tenant, publisher, channel_type):
    data = tenant.model_dump(mode="json", by_alias=True)
    data["channels"][0].update(publisher=publisher, type=channel_type)
    with pytest.raises(ValueError, match="requires"):
        Tenant.model_validate(data)


@pytest.mark.parametrize("policy", ["../outside.md", "missing.md", "policy.txt"])
def test_policy_path(tmp_path, tenant, policy):
    data = tenant.model_dump(mode="json", by_alias=True)
    data["policy_file"] = policy
    (tmp_path / "tenant.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="Invalid tenant config"):
        load_tenant(tmp_path)


def test_policy_symlink_escape(tmp_path, tenant):
    directory = tmp_path / "tenant"
    directory.mkdir()
    (tmp_path / "outside.md").write_text("policy")
    (directory / "policy.md").symlink_to(tmp_path / "outside.md")
    (directory / "tenant.yaml").write_text(yaml.safe_dump(tenant.model_dump(mode="json", by_alias=True)))
    with pytest.raises(ValueError, match="inside"):
        load_tenant(directory)


@pytest.mark.parametrize("contents", ["[broken", "null", "name: only"])
def test_invalid_yaml(tmp_path, contents):
    (tmp_path / "tenant.yaml").write_text(contents)
    with pytest.raises(ValueError, match="Invalid tenant config"):
        load_tenant(tmp_path)


# --- Platform tenancy (PLAN-PLATFORM T1.2) ---------------------------------------------------------------

def dump(tenant):
    return tenant.model_dump(mode="json", by_alias=True)


def test_demo_declares_platform_fields():
    tenant = load_tenant(DEMO)
    assert tenant.kind == TenantKind.CHARITY
    assert [(loc.name, loc.tz) for loc in tenant.shabbat_locations] == [("Kyiv", "Europe/Kyiv")]
    assert tenant.channels[0].active_publisher == ActivePublisher.FACTORY
    assert tenant.approval_mode == ApprovalMode.REQUIRED  # demo approval.mode is manual


@pytest.mark.parametrize("value,expected", [([], "at least one location"), (None, "valid list")])
def test_empty_shabbat_locations_fail_validation(tenant, value, expected):
    data = dump(tenant)
    data["shabbat_locations"] = value
    with pytest.raises(ValueError, match=expected):
        Tenant.model_validate(data)


def test_missing_shabbat_locations_fail_validation(tenant):
    data = dump(tenant)
    del data["shabbat_locations"]
    with pytest.raises(ValueError, match="shabbat_locations"):
        Tenant.model_validate(data)


def broken_location_tenants(tmp_path, tenant, locations):
    directory = tmp_path / "tenants" / "demo"
    shutil.copytree(DEMO, directory)
    data = dump(tenant)
    data["shabbat_locations"] = locations
    (directory / "tenant.yaml").write_text(yaml.safe_dump(data))
    return directory


def test_startup_fails_with_empty_locations(tmp_path, tenant):
    """Every entry point loads the tenant through load_tenant, so an empty list stops the process there."""
    directory = broken_location_tenants(tmp_path, tenant, [])
    with pytest.raises(ValueError, match="(?s)Invalid tenant config.*shabbat_locations"):
        load_tenant(directory)
    runner = CliRunner()
    base = ["--db", str(tmp_path / "db.sqlite3"), "--tenants-root", str(tmp_path / "tenants")]
    for args in (["tenant", "validate", str(directory)], ["tick", "--tenant", "demo"]):
        result = runner.invoke(app, [*base, *args])
        assert result.exit_code == 1 and "shabbat_locations" in result.output, args
    assert not (tmp_path / "db.sqlite3").exists()  # failed before any state was touched


@pytest.mark.parametrize("patch", [
    {"lat": 91}, {"lat": -91}, {"lon": 181}, {"lon": -181}, {"tz": "Moon/Sea"}, {"name": ""}, {"extra": 1},
])
def test_invalid_shabbat_location(tenant, patch):
    data = dump(tenant)
    data["shabbat_locations"][0].update(patch)
    with pytest.raises(ValueError):
        Tenant.model_validate(data)


def test_shabbat_location_names_unique_and_multiple_allowed(tenant):
    data = dump(tenant)
    data["shabbat_locations"].append({"name": "Chicago", "lat": 41.8781, "lon": -87.6298, "tz": "America/Chicago"})
    assert len(Tenant.model_validate(data).shabbat_locations) == 2
    data["shabbat_locations"].append({"name": "KYIV", "lat": 1, "lon": 1, "tz": "UTC"})
    with pytest.raises(ValueError, match="unique"):
        Tenant.model_validate(data)


@pytest.mark.parametrize("kind", [None, "church", "Commerce"])
def test_kind_required_and_closed(tenant, kind):
    data = dump(tenant)
    if kind is None:
        del data["kind"]
    else:
        data["kind"] = kind
    with pytest.raises(ValueError, match="kind"):
        Tenant.model_validate(data)


@pytest.mark.parametrize("mode,kinds,expected", [
    ("manual", [], ApprovalMode.REQUIRED),
    ("manual", ["reel"], ApprovalMode.REQUIRED),
    ("auto", [], ApprovalMode.NONE),
    ("auto", ["reel", "story"], ApprovalMode.REQUIRED_FOR),
])
def test_approval_mode_is_derived_not_duplicated(tenant, mode, kinds, expected):
    data = dump(tenant)
    data["approval"] = {"mode": mode, "require_for_kinds": kinds}
    assert Tenant.model_validate(data).approval_mode == expected
    # The property follows later changes, so there is no second copy that can drift.
    tenant.approval.mode, tenant.approval.require_for_kinds = mode, kinds
    assert tenant.approval_mode == expected


def commerce(tenant, **changes):
    data = dump(tenant)
    data.update(kind="commerce", approval={"mode": "manual", "require_for_kinds": []},
                facts_ref="approved-business-facts.json", facts_version="2026-11-03")
    data.update(changes)
    return data


def test_commerce_requires_owner_approval_of_every_post_and_facts(tenant):
    assert Tenant.model_validate(commerce(tenant)).kind == TenantKind.COMMERCE
    for approval in ({"mode": "auto", "require_for_kinds": []}, {"mode": "auto", "require_for_kinds": ["reel"]}):
        with pytest.raises(ValueError, match="commerce tenants require approval"):
            Tenant.model_validate(commerce(tenant, approval=approval))
    with pytest.raises(ValueError, match="commerce tenants require facts_ref"):
        Tenant.model_validate(commerce(tenant, facts_ref=None, facts_version=None))


@pytest.mark.parametrize("extra", [
    {"facts_ref": "facts.json"}, {"facts_version": "1"}, {"postiz_org_id": "org-1"}, {"postiz_api_key_ref": "KEY"},
])
def test_paired_optional_fields(tenant, extra):
    with pytest.raises(ValueError, match="go together"):
        Tenant.model_validate({**dump(tenant), **extra})
    paired = {"facts_ref": "facts.json", "facts_version": "1", "postiz_org_id": "org-1", "postiz_api_key_ref": "KEY"}
    assert Tenant.model_validate({**dump(tenant), **paired}).postiz_org_id == "org-1"


def postiz_tenant(tenant, **changes):
    data = dump(tenant)
    data["channels"][0].update(publisher="postiz", secret_ref="DEMO_POSTIZ_KEY")
    data.update(changes)
    return data


def test_postiz_channels_use_the_tenants_own_organisation_key(tenant):
    own = {"postiz_org_id": "org-1", "postiz_api_key_ref": "DEMO_POSTIZ_KEY"}
    assert Tenant.model_validate(postiz_tenant(tenant, **own)).postiz_org_id == "org-1"
    # No organisation declared: the channel would publish with whatever key its secret_ref names.
    with pytest.raises(ValueError, match="require postiz_org_id"):
        Tenant.model_validate(postiz_tenant(tenant))
    # Another tenant's key on this tenant's channel is refused before any request is built.
    with pytest.raises(ValueError, match=r"\['demo-feed'\] must use secret_ref OTHER_ORG_KEY"):
        Tenant.model_validate(postiz_tenant(tenant, postiz_org_id="org-1", postiz_api_key_ref="OTHER_ORG_KEY"))
    # Channels of other publishers are not bound to the Postiz key.
    data = postiz_tenant(tenant, **own)
    data["channels"].append({**data["channels"][0], "id": "tg", "publisher": "dry", "secret_ref": "TG_TOKEN"})
    assert len(Tenant.model_validate(data).channels) == 2
    data["channels"].append({**data["channels"][0], "id": "second-postiz", "secret_ref": "OTHER_ORG_KEY"})
    with pytest.raises(ValueError, match=r"\['second-postiz'\] must use secret_ref DEMO_POSTIZ_KEY"):
        Tenant.model_validate(data)


def test_postiz_key_is_a_secret_name_not_a_value(tenant):
    with pytest.raises(ValueError):
        Tenant.model_validate({**dump(tenant), "postiz_org_id": "org-1", "postiz_api_key_ref": "abc123-actual-key"})


@pytest.mark.parametrize("caps,expected", [({"ghost": 1}, "unknown channels"), ({"demo-feed": -1}, "nonnegative")])
def test_per_channel_caps_validated(tenant, caps, expected):
    data = dump(tenant)
    data["schedule"]["per_channel_caps"] = caps
    with pytest.raises(ValueError, match=expected):
        Tenant.model_validate(data)


@pytest.mark.parametrize("value", [None, "everyone", "Factory"])
def test_active_publisher_is_explicit_and_closed(tenant, value):
    data = dump(tenant)
    if value is None:
        del data["channels"][0]["active_publisher"]
    else:
        data["channels"][0]["active_publisher"] = value
    with pytest.raises(ValueError, match="active_publisher"):
        Tenant.model_validate(data)
