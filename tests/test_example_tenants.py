from pathlib import Path

import pytest
from typer.testing import CliRunner

from content_factory.cli import app
from content_factory.config import load_tenant
from content_factory.facts import load_facts_policy


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tenants"
KOLOS = EXAMPLES / "kolos"
YIA = Path(__file__).resolve().parents[1] / "tenants" / "yia"


@pytest.mark.parametrize(
    "directory", [*sorted(path for path in EXAMPLES.iterdir() if path.is_dir()), YIA], ids=lambda path: path.name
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


def test_yia_is_a_dry_charity_that_waits_for_approval():
    tenant = load_tenant(YIA)

    assert (tenant.slug, tenant.kind, tenant.approval.mode) == ("yia", "charity", "manual")
    assert {c.id: c.type for c in tenant.channels} == {"yia-fb": "fb_page", "yia-ig": "ig"}
    assert all(c.publisher == "dry" and c.active_publisher == "factory" for c in tenant.channels)
    assert tenant.schedule.daily_caps["post"] == 1 and tuple(tenant.schedule.hours) == ("10:00", "20:00")
    assert [place.name for place in tenant.shabbat_locations] == ["odesa"]


def test_yia_sample_captions_compose_from_pinned_facts():
    import re

    from content_factory.curator.compose import compose

    tenant = load_tenant(YIA)
    policy = load_facts_policy(YIA / "claims.yaml", YIA / tenant.facts_ref, tenant_slug=tenant.slug)
    assert tenant.facts_version == policy.version

    # The indented blocks of curator.md are the captions the curator is told to copy.
    text = (YIA / "curator.md").read_text(encoding="utf-8")
    captions = [block for block in re.findall(r"(?:^(?: {4}.*)?\n)+", text, re.MULTILINE) if "{{claim:" in block]
    assert len(captions) == 10
    for caption in captions:
        refs = re.findall(r"\{\{claim:([a-z][a-z0-9_]*)\}\}", caption)
        composed = compose(caption, sorted(set(refs)), policy)
        assert composed.ok, (caption, composed.reasons)


@pytest.mark.parametrize("prose", ["It will cure you.", "#SocialFamily", "Meet Olena", "#youthinaction", "YouthInAction",
                                   "#YouthInActionNow", "a", "x_1",
                                   "\U0001F1E8 \U0001F1FA \U0001F1F7 \U0001F1EA",     # flags: C U R E
                                   "\u24d2\u24e4\u24e1\u24d4", "\U0001F172\U0001F184\U0001F181\U0001F174",  # circled, squared
                                   ".\u0368.\u0367.\u036c.\u0364", "#YouthInAction\u0364",  # combining letters
                                   "\u338f", "\u2122", "\u2809\u2825", "\u2776", "\u2675", "\u2684", "\U0001F51D", "\U0001F3E7",
                                   "\U0001F3B1", "\U0001F947", "\U0001F550", "\U0001F6BE", "\U0001FA60", "\U0001F4AF", "\u200b"])
def test_yia_prose_has_no_words_but_the_hashtag(prose):
    from content_factory.curator.compose import compose

    tenant = load_tenant(YIA)
    policy = load_facts_policy(YIA / "claims.yaml", YIA / tenant.facts_ref, tenant_slug=tenant.slug)
    assert compose("{{claim:fund_mission}}\n\n\U0001F49B #YouthInAction", ["fund_mission"], policy).ok
    assert compose("{{claim:fund_mission}} \u2764\ufe0f \U0001F469\u200d\U0001F4BB\u2026", ["fund_mission"], policy).ok
    ordinary = "\u2b07\ufe0f\u25b6\ufe0f\u203c\ufe0f\u2b50\u23f0\U0001F7E2\u27a1\ufe0f\U0001F44D\U0001F3FD\U0001F54A\ufe0f\U0001F426\u200d\u2b1b"
    assert compose("{{claim:fund_mission}} " + ordinary, ["fund_mission"], policy).ok
    refused = compose("{{claim:fund_mission}} " + prose, ["fund_mission"], policy)
    assert not refused.ok and any("prose may use only the words" in reason for reason in refused.reasons)


@pytest.mark.parametrize("tenant_dir", [YIA, KOLOS])
def test_a_tenant_that_does_not_write_in_english_closes_its_prose(tenant_dir):
    tenant = load_tenant(tenant_dir)
    policy = load_facts_policy(tenant_dir / "claims.yaml", tenant_dir / tenant.facts_ref, tenant_slug=tenant.slug)
    assert "en" not in tenant.languages.content and policy.prose_words is not None


def test_yia_disputed_claims_stay_on_hold():
    tenant = load_tenant(YIA)
    policy = load_facts_policy(YIA / "claims.yaml", YIA / tenant.facts_ref, tenant_slug=tenant.slug)

    held = {claim.fact_id for claim in policy.claims.values() if claim.status == "hold"}
    assert held == {"mentoring_lessons_done", "warrior_anonymous", "camp_years", "done_water"}
