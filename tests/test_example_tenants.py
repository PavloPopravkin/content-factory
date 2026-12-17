from pathlib import Path

import pytest
from typer.testing import CliRunner

from content_factory.cli import app
from content_factory.config import load_tenant
from content_factory.facts import load_facts_policy


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tenants"
KOLOS = EXAMPLES / "kolos"


@pytest.mark.parametrize(
    "directory", sorted(path for path in EXAMPLES.iterdir() if path.is_dir()), ids=lambda path: path.name
)
def test_example_tenant_validates_with_cli(directory):
    result = CliRunner().invoke(app, ["tenant", "validate", str(directory)])

    assert result.exit_code == 0, result.output


def test_kolos_registers_a_manually_approved_commerce_channel():
    tenant = load_tenant(KOLOS)

    assert tenant.kind == "commerce"
    assert tenant.approval.mode == "manual"
    # IDs from the Postiz fork's deploy/stand/fixtures/identity.json.
    assert tenant.postiz_org_id == "cft-org"
    channel, = tenant.channels
    assert (channel.id, channel.publisher, channel.external_id) == ("cft-telegram", "postiz", "cft-telegram")


def test_kolos_claims_compile_against_pinned_facts():
    tenant = load_tenant(KOLOS)
    assert tenant.facts_ref == "facts.json"

    policy = load_facts_policy(KOLOS / "claims.yaml", KOLOS / tenant.facts_ref, tenant_slug=tenant.slug)

    assert tenant.facts_version == policy.version
    assert set(policy.catalog()) >= {"hours", "address", "rye_bread_price"}  # every claim is active, none held
    # Every placeholder the tenant's own policy.md shows is a claim of the catalogue.
    import re
    refs = set(re.findall(r"\{\{claim:([a-z][a-z0-9_]*)", (KOLOS / "policy.md").read_text()))
    assert refs and refs <= set(policy.catalog()), refs


def test_kolos_keeps_the_platform_rules_of_the_demo_tenant():
    tenant, demo = load_tenant(KOLOS), load_tenant(EXAMPLES / "demo")
    channel, = tenant.channels
    assert channel.active_publisher == "factory" and channel.secret_ref == tenant.postiz_api_key_ref
    assert tenant.schedule.blackout == demo.schedule.blackout  # weekly and sunset Shabbat, the same margins
    assert tenant.shabbat_locations
