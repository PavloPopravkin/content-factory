"""Claims in curator captions are placeholders the factory renders from FactClaim (PLAN-PLATFORM 7.3, F3 T3.3)."""
import json
from pathlib import Path
import re
import shutil

import pytest

from content_factory.curator.compose import claim_catalog, compose
from content_factory.facts import load_facts_policy

ROOT = Path(__file__).parents[1]
REAL_FACTS = Path.home() / "www/wwgwow/.planning/facebook-pilot/approved-business-facts.json"


@pytest.fixture
def facts(tmp_path):
    path = shutil.copy(ROOT / "tests/fixtures/wwg_facts_sample.json", tmp_path / "facts.json")
    return load_facts_policy(ROOT / "tenants/wwg/claims.yaml", path, tenant_slug="wwg")


def test_the_catalogue_offers_every_rendering_of_active_claims_only(facts):
    entries = claim_catalog(facts)
    refs = {e["ref"]: e for e in entries}
    assert refs["price_standard"]["text"] == "standard cleaning from $175"
    assert refs["pay_after_clean.1"] == {"ref": "pay_after_clean.1", "fact_id": "pay_after_clean",
                                         "text": "pay after the clean"}
    assert refs["public_location.4"]["text"] == "Springfield, IL"
    assert "reviews" not in {e["fact_id"] for e in entries}  # on hold: the curator is never offered it
    assert len(refs) == len(entries)


def test_placeholders_are_rendered_from_the_facts_file(facts):
    composed = compose("Book {{claim:price_standard}} today: {{claim:estimate_url}}",
                       ["price_standard", "estimate_url"], facts)
    assert composed.ok, composed.reasons
    assert composed.text == "Book standard cleaning from $175 today: https://cleaning.example.test/book/"
    assert composed.claims == ("estimate_url", "price_standard")
    variant = compose("Proudly {{claim:public_location.2}}.", ["public_location"], facts)
    assert variant.ok and variant.text == "Proudly based in The River Valley."


def test_plain_prose_without_claims_passes_unchanged(facts):
    text = "A bright kitchen after a long week.\nCome home to calm. #WWGWOW #CleanKitchen"
    assert compose(text, [], facts).text == text
    emoji = "A bright kitchen \u2728 for a calm week \U0001f3e1 \u2014 or not\u2026"
    assert compose(emoji, [], facts).text == emoji  # only look-alike LETTERS are refused, not emoji or punctuation


@pytest.mark.parametrize("caption, claims, expected", [
    ("Book now at https://cleaning.example.test/book/", [], "estimate_url is typed as prose"),
    ("Our team is fully insured.", [], "fully_insured is typed as prose"),
    ("Two rooms done in an hour.", [], "facts: unknown_number: two"),
    ("Eco-friendly products only.", [], "facts: unapproved_claim: eco-friendly"),
    ("We serve the whole area.", [], "facts: unapproved_claim: we serve"),
    ("Trusted by 200+ reviews", [], "facts: prohibited_phrase: 200+ reviews"),
    ("We are not {{claim:fully_insured}}.", ["fully_insured"], "facts: unapproved_claim: not [claim]"),
    ("{{claim:fully_insured}} against floods", ["fully_insured"], "facts: unapproved_claim: [claim] against"),
    ("{{claim:reviews}}", ["reviews"], "claims: claim reviews is hold"),
    ("{{claim:no_such_claim}}", ["no_such_claim"], "names no approved claim rendering"),
    ("{{claim:price_standard.0}}", ["price_standard"], "names no approved claim rendering"),
    ("{{claim:public_location.9}}", ["public_location"], "names no approved claim rendering"),
    ("{{ claim:phone }}", ["phone"], "is not a claim placeholder"),
    ("{{price}}", [], "is not a claim placeholder"),
    ("Call {{claim:phone}", ["phone"], "unbalanced double braces"),
    ("Call {{claim:phone}}", [], "the caption uses phone but `claims` does not list it"),
    ("A clean kitchen.", ["phone"], "`claims` lists phone but the caption has no placeholder"),
    ("Call {{claim:phone}}", ["phone", "phone"], "`claims` lists a fact twice"),
    ("Our team is fully insur\u0435d", [], "prose may use only ASCII letters"),   # Cyrillic e inside "insured"
    ("Our team is fully \u0131nsured", [], "prose may use only ASCII letters"),   # Latin dotless i
    ("A caf\u00e9 kitchen, spotless", [], "prose may use only ASCII letters"),
    ("Hi {{claim:phone}} \u0443es", ["phone"], "prose may use only ASCII letters"),
])
def test_anything_but_placeholder_claims_is_refused(facts, caption, claims, expected):
    composed = compose(caption, claims, facts)
    assert not composed.ok and composed.text == ""
    assert any(expected in r for r in composed.reasons), composed.reasons


def test_a_tenant_without_facts_takes_prose_only():
    assert compose("Сьогодні у нас спортивний день!", [], None).text == "Сьогодні у нас спортивний день!"
    for caption, claims in (("{{claim:phone}}", ["phone"]), ("Plain", ["phone"]), ("{{x", [])):
        composed = compose(caption, claims, None)
        assert not composed.ok and composed.reasons


def test_a_changed_facts_file_refuses_every_caption(facts):
    data = json.loads(facts.facts.path.read_text())
    data["approvedStartingPricesUsd"]["standard"] = 180
    facts.facts.path.write_text(json.dumps(data))
    composed = compose("Book {{claim:price_standard}}", ["price_standard"], facts)
    assert not composed.ok and any("facts_changed" in r for r in composed.reasons)


def test_the_example_in_the_wwg_prompt_is_a_valid_caption(facts):
    prompt = (ROOT / "tenants/wwg/curator.md").read_text()
    example = re.search(r"```json\n(.*?)\n```", prompt, re.S).group(1)
    slot = json.loads(re.sub(r'"visual":.*?\}\},\n', "", example, flags=re.S))
    composed = compose(slot["caption"], slot["claims"], facts)
    assert composed.ok, composed.reasons


@pytest.mark.skipif(not REAL_FACTS.is_file(), reason="the real WWG facts file is not on this machine")
def test_every_rendering_of_the_real_wwg_catalogue_composes():
    policy = load_facts_policy(ROOT / "tenants/wwg/claims.yaml", REAL_FACTS, tenant_slug="wwg")
    for entry in claim_catalog(policy):
        composed = compose(f"Here: {{{{claim:{entry['ref']}}}}}", [entry["fact_id"]], policy)
        assert composed.ok and entry["text"] in composed.text, (entry, composed.reasons)
