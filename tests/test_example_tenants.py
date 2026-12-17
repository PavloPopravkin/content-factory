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
    assert "hours" in policy.catalog()
