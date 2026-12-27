import json
import os
from pathlib import Path
import shutil
import time

import pytest
import yaml

from content_factory import facts as facts_module
from content_factory.facts import FactsError, FactsViolation, load_facts, load_facts_policy

ROOT = Path(__file__).parents[1]
CLAIMS = ROOT / "tenants/wwg/claims.yaml"
SAMPLE = ROOT / "tests/fixtures/wwg_facts_sample.json"
REAL_FACTS = Path(os.environ.get(
    "CF_WWG_FACTS", "~/www/wwgwow/.planning/facebook-pilot/approved-business-facts.json")).expanduser()


@pytest.fixture
def facts_path(tmp_path):
    return shutil.copy(SAMPLE, tmp_path / "facts.json")


@pytest.fixture
def policy(facts_path):
    return load_facts_policy(CLAIMS, facts_path, tenant_slug="wwg")


def edit_facts(path, change):
    data = json.loads(Path(path).read_text())
    change(data)
    Path(path).write_text(json.dumps(data, indent=2))


def codes(report):
    return {(v.code, v.category) for v in report.violations}


SOURCED = "    requires: {path: approvedClaims.fullyInsured, equals: true}\n"  # every claim needs a source in the facts


def write_claims(tmp_path, body):
    path = tmp_path / "claims.yaml"
    path.write_text("schema_version: 1\ntenant: wwg\nfacts_schema_version: 1\n" + body)
    return path


# --- done-criteria: unknown numbers and guarantees are rejected ----------------------------------------------


@pytest.mark.parametrize("text", [
    "200+ reviews",
    "Trusted by 200+ reviews and counting",
    "200 + Reviews",
    "200+reviews",
    "２００+ reviews",  # fullwidth digits
    "200+ re\u200bviews",  # zero-width space
    "We have 200+ REVIEWS!",
])
def test_200_plus_reviews_is_rejected(policy, text):
    report = policy.check_text(text)
    assert not report.ok
    assert any(v.code in ("prohibited_phrase", "unknown_number") for v in report.violations)


def test_200_plus_reviews_is_named_as_prohibited(policy):
    report = policy.check_text("Join the families behind our 200+ reviews.")
    assert ("prohibited_phrase", None) in codes(report)
    assert ("unknown_number", None) in codes(report)


def test_99_99_bacteria_is_rejected(policy):
    assert ("prohibited_phrase", None) in codes(policy.check_text("Kills 99.99% bacteria on every surface"))
    other = policy.check_text("Our cleaners remove 99.99% of germs")
    assert not other.ok and ("unknown_number", None) in codes(other) and ("unapproved_claim", "efficacy") in codes(other)


@pytest.mark.parametrize("text", ["Fully licensed and bonded", "Serving 31 cities", "Deep cleaning from $175", "Recurring cleaning from $123"])
def test_prohibited_claims_from_the_facts_file(policy, text):
    assert ("prohibited_phrase", None) in codes(policy.check_text(text))


@pytest.mark.parametrize("text", [
    "100% satisfaction guaranteed",
    "Spotless or your money back",
    "We guarantee a sparkling home",
    "Backed by our warranty",
    "We promise you will love it",
    "Risk-free first clean",
])
def test_guarantees_are_rejected(policy, text):
    assert ("unapproved_claim", "guarantee") in codes(policy.check_text(text))


@pytest.mark.parametrize("text,category", [
    ("We use eco-safe products", "product"),
    ("Non-toxic and pet-safe cleaning", "product"),
    ("We bring our own supplies", "product"),
    ("Licensed and certified team", "credential"),
    ("The best cleaners in town", "superlative"),
    ("Free estimate for everyone", "offer"),
    ("A local owner-run company", "identity"),
    ("Family-owned and operated", "identity"),
    ("Serving Naperville and Aurora", "identity"),
    ("Hospital-grade disinfecting", "efficacy"),
    ("Five-star service", "reviews"),
    ("Visit https://other.example.test today", "contact"),
    ("Write to owner@example.test", "contact"),
])
def test_unapproved_claim_vocabulary_is_rejected(policy, text, category):
    assert ("unapproved_claim", category) in codes(policy.check_text(text))


@pytest.mark.parametrize("text", ["Over ten years of experience", "Hundreds of happy homes", "Since 2015", "Save 20% today", "Only $99"])
def test_unknown_numbers_and_money_are_rejected(policy, text):
    assert ("unknown_number", None) in codes(policy.check_text(text))


@pytest.mark.parametrize("text", [
    "We guar\x00antee it",  # NUL is also the mask for a set-aside claim
    "We guar\u034fantee it",  # combining grapheme joiner
    "We guar\ufe0fantee it",  # variation selector
    "We guar\x7fantee it",  # DEL
    "We guar\x9fantee it",  # C1 control
    "We guar\u3164antee it",  # hangul filler
    "We guar\u00adantee it",  # soft hyphen
    "2\x000 reviews",
])
def test_invisible_characters_cannot_split_a_word(policy, text):
    assert not policy.check_text(text).ok


@pytest.mark.parametrize("text,category", [
    ("We use environmentally safe detergents", "product"),
    ("Your deposit is always returned if we miss a spot", "guarantee"),
    ("We will re-clean it if needed", "guarantee"),
    ("Standard cleaning from $175 per bedroom.", "pricing"),
    ("Standard cleaning from $175/hour", "pricing"),
    ("Standard cleaning from $175 and up", "pricing"),
    ("We are fully insured against floods", "qualifier"),
    ("We are not fully insured yet", "qualifier"),
    ("Fully insured only in Illinois", "qualifier"),
    ("Full liability coverage included", "credential"),
])
def test_wording_around_a_claim_cannot_stretch_it(policy, text, category):
    assert ("unapproved_claim", category) in codes(policy.check_text(text))


@pytest.mark.parametrize("text", ["Cleaning costs one dollar", "Zero dollars due today", "Done in one hour", "Zero risk"])
def test_one_and_zero_count_as_numbers_next_to_money_and_time(policy, text):
    assert not policy.check_text(text).ok


def test_ordinary_prose_around_claims_still_passes(policy):
    for text in [
        "Fully insured, background-checked and ID-verified. Not just a clean, a fresh start.",
        "Questions? Call (555) 010-0199 if you want to talk.",
        "Book one clean at https://cleaning.example.test/book/ and we handle the rest.",
    ]:
        report = policy.check_text(text)
        assert report.ok, (text, report.violations)


def test_a_link_carries_tags_not_wording(policy):
    base = "https://cleaning.example.test/book/"
    assert policy.check_text(f"{base}?utm_source=fb&utm_content=20261030-bathroom#top").ok
    for tail in ["?msg=we-guarantee-satisfaction", "#fully-licensed-and-eco-safe", "?x=best_cleaners_free_estimate"]:
        assert not policy.check_text(base + tail).ok, tail


def test_url_path_keeps_its_case_but_host_does_not(policy):
    assert policy.check_text("HTTPS://Cleaning.Example.Test/book/").ok
    assert not policy.check_text("https://cleaning.example.test/BOOK/").ok
    assert not policy.check_text("https://cleaning.example.test/Book").ok


def test_check_time_does_not_grow_with_a_long_unbroken_word(policy):
    start = time.monotonic()
    policy.check_text("a" * 60000)
    policy.check_text("a." * 20000)
    assert time.monotonic() - start < 5


# --- approved claims pass and are reported ------------------------------------------------------------------


def test_price_is_bound_to_its_service(policy):
    assert policy.check_text("Standard cleaning from $175.").ok
    assert policy.check_text("Deep cleaning from $255, recurring cleaning from $125.").ok
    assert not policy.check_text("Deep cleaning from $175").ok
    assert not policy.check_text("Cleaning from $175").ok
    assert not policy.check_text("Standard cleaning from $255").ok
    assert not policy.check_text("Standard cleaning from $175.50").ok


def test_approved_claims_pass_and_are_listed(policy):
    text = ("Our team is fully insured, background-checked and ID-verified. You pay after the clean. "
            "Standard cleaning from $175. Call (555) 010-0199 or get your estimate: "
            "https://cleaning.example.test/book/?utm_source=facebook&utm_content=20261030-bathroom")
    report = policy.check_text(text)
    assert report.ok, report.violations
    assert report.fact_ids == ["background_checked", "estimate_url", "fully_insured", "id_verified",
                               "pay_after_clean", "phone", "price_standard"]


def test_longest_wording_is_taken_whole(policy):
    report = policy.check_text("You pay after the clean.")
    assert report.ok and [c.text for c in report.claims] == ["you pay after the clean"]


def test_location_may_be_one_side_of_the_approved_value(policy):
    assert policy.check_text("Before and after: master bathroom, The River Valley.").fact_ids == ["public_location"]
    assert policy.check_text("Based in Springfield, IL").ok
    assert policy.check_text("Springfield, IL | The River Valley").ok


def test_free_prose_without_claims_passes(policy):
    for text in [
        "A freshly cleaned double-vanity bathroom, ready for the weekend.",
        "Streak-free glass and dust-free shelves. #cleaningservice #housecleaning",
        "Before and after. Book your clean today.",
        "",
    ]:
        report = policy.check_text(text)
        assert report.ok and report.fact_ids == [], (text, report.violations)


def test_url_claim_is_exact_apart_from_query_and_fragment(policy):
    assert policy.check_text("https://cleaning.example.test/book/?utm_campaign=gbp#top").ok
    assert not policy.check_text("https://cleaning.example.test/book/extra").ok
    assert not policy.check_text("https://cleaning.example.test.evil.test/book/").ok
    assert policy.check_text("Book here: https://cleaning.example.test/book/.").ok  # sentence-final dot


# --- held and unsupported claims ----------------------------------------------------------------------------


def test_review_count_is_on_hold_until_a_person_decides(policy):
    report = policy.check_text("Loved by clients: 100+ reviews across platforms")
    assert ("claim_on_hold", None) in codes(report)
    assert "reviews" not in policy.catalog()
    with pytest.raises(FactsError, match="hold"):
        policy.render("reviews")


def test_claim_stops_when_the_facts_file_withdraws_it(tmp_path, facts_path):
    edit_facts(facts_path, lambda d: d["approvedClaims"].update(fullyInsured=False))
    policy = load_facts_policy(CLAIMS, facts_path, tenant_slug="wwg")
    report = policy.check_text("Our team is fully insured")
    assert ("claim_unsupported", None) in codes(report)
    assert "fully_insured" not in policy.catalog()
    assert policy.check_text("Our team is background-checked").ok


# --- facts version ------------------------------------------------------------------------------------------


def test_version_is_the_digest_of_the_canonical_file(tmp_path, facts_path):
    original = load_facts(facts_path)
    assert original.version == f"sha256:{original.digest}" and len(original.digest) == 64

    data = json.loads(Path(facts_path).read_text())
    reordered = tmp_path / "reordered.json"
    reordered.write_text(json.dumps(dict(reversed(list(data.items()))), separators=(",", ":")))
    assert load_facts(reordered).version == original.version  # whitespace and key order are not edits

    edit_facts(facts_path, lambda d: d["approvedStartingPricesUsd"].update(standard=180))
    assert load_facts(facts_path).version != original.version


def test_editing_the_facts_changes_the_version_in_every_report(tmp_path, facts_path):
    before = load_facts_policy(CLAIMS, facts_path, tenant_slug="wwg").check_text("Standard cleaning from $175")
    edit_facts(facts_path, lambda d: d["notes"].append("one more note"))
    after = load_facts_policy(CLAIMS, facts_path, tenant_slug="wwg").check_text("Standard cleaning from $175")
    assert before.ok and after.ok
    assert before.facts_version != after.facts_version  # a hash that includes it no longer matches the approval
    assert before.claims_digest == after.claims_digest


def test_price_edit_makes_the_old_text_invalid(facts_path):
    edit_facts(facts_path, lambda d: d["approvedStartingPricesUsd"].update(standard=180))
    policy = load_facts_policy(CLAIMS, facts_path, tenant_slug="wwg")
    assert not policy.check_text("Standard cleaning from $175").ok
    assert policy.check_text("Standard cleaning from $180").ok


def test_claims_digest_follows_claims_not_comments(tmp_path, facts_path):
    base = load_facts_policy(write_claims(tmp_path, "claims:\n  fully_insured:\n    texts: [fully insured]\n" + SOURCED), facts_path, tenant_slug="wwg")
    commented = tmp_path / "c2.yaml"
    commented.write_text("# a comment\n" + (tmp_path / "claims.yaml").read_text())
    assert load_facts_policy(commented, facts_path, tenant_slug="wwg").claims_digest == base.claims_digest
    other = write_claims(tmp_path, "claims:\n  fully_insured:\n    texts: [fully insured, totally insured]\n" + SOURCED)
    assert load_facts_policy(other, facts_path, tenant_slug="wwg").claims_digest != base.claims_digest


def test_claims_digest_ignores_an_unset_word_list_and_follows_a_set_one(tmp_path, facts_path):
    # Stored QA verdicts carry the digest: a new optional key must not make the verdicts of other tenants stale.
    path = write_claims(tmp_path, "claims:\n  fully_insured:\n    texts: [fully insured]\n" + SOURCED)
    base = load_facts_policy(path, facts_path, tenant_slug="wwg").claims_digest
    parsed = facts_module.ClaimsFile.model_validate(yaml.safe_load(path.read_text())).model_dump(mode="json")
    assert parsed.pop("prose_words") is None and facts_module._canonical_digest(parsed) == base
    path.write_text(path.read_text() + "prose_words: []\n")
    assert load_facts_policy(path, facts_path, tenant_slug="wwg").claims_digest != base


def test_a_policy_loaded_from_an_older_file_denies_until_reloaded(facts_path, policy):
    old_version = policy.version
    assert policy.check_text("Fully insured. Standard cleaning from $175.").ok
    edit_facts(facts_path, lambda d: (d["approvedClaims"].update(fullyInsured=False), d["approvedStartingPricesUsd"].update(standard=180)))
    report = policy.check_text("Fully insured. Standard cleaning from $175.")
    assert not report.ok and ("facts_changed", None) in codes(report)
    assert not policy.check_text("A freshly cleaned bathroom").ok  # everything waits for the reload, not only the old claims
    fresh = policy.reload()
    assert fresh.version != old_version
    assert ("claim_unsupported", None) in codes(fresh.check_text("Fully insured"))
    assert fresh.check_text("Standard cleaning from $180").ok


def test_whitespace_in_the_facts_file_is_not_a_change(facts_path, policy):
    Path(facts_path).write_text(json.dumps(json.loads(Path(facts_path).read_text()), indent=8, sort_keys=True))
    assert policy.check_text("Standard cleaning from $175").ok


def test_a_vanished_or_broken_facts_file_denies(facts_path, policy):
    Path(facts_path).write_text("{broken")
    report = policy.check_text("Standard cleaning from $175")
    assert not report.ok and ("internal_error", None) in codes(report)
    Path(facts_path).unlink()
    assert not policy.check_text("A freshly cleaned bathroom").ok
    with pytest.raises(FactsError):
        policy.reload()


def test_the_tenant_must_be_named_by_the_caller(facts_path):
    with pytest.raises(TypeError):
        load_facts_policy(CLAIMS, facts_path)  # type: ignore[call-arg]


# --- render and catalog -------------------------------------------------------------------------------------


def test_render_and_catalog(policy):
    assert policy.render("price_standard") == "standard cleaning from $175"
    assert policy.render("free_reclean") == "free re-clean within 24 hours"
    assert policy.render("public_location") == "based in Springfield, IL | The River Valley"
    assert policy.render("public_location", place="The River Valley") == "based in The River Valley"
    assert policy.catalog()["pay_after_clean"] == ("you pay after the clean", "pay after the clean")
    with pytest.raises(FactsError, match="not an approved value"):
        policy.render("public_location", place="Naperville")
    with pytest.raises(FactsError, match="unknown claim"):
        policy.render("family_owned")
    for fact_id, texts in policy.catalog().items():
        for text in texts:
            assert policy.check_text(text).ok, (fact_id, text)


def test_require_raises_with_the_report(policy):
    assert policy.require("Standard cleaning from $175").ok
    with pytest.raises(FactsViolation) as info:
        policy.require("200+ reviews")
    assert not info.value.report.ok


# --- fail closed ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, 42, b"bytes", ["list"]])
def test_non_text_is_denied(policy, bad):
    report = policy.check_text(bad)
    assert not report.ok and ("internal_error", None) in codes(report)


def test_error_while_checking_is_a_denial(policy, monkeypatch):
    monkeypatch.setattr(facts_module, "_fold", lambda text: 1 / 0)
    report = policy.check_text("Standard cleaning from $175")
    assert not report.ok and report.violations[0].code == "internal_error"


# --- load errors fail fast ----------------------------------------------------------------------------------


def test_facts_without_provenance_are_rejected(tmp_path, facts_path):
    edit_facts(facts_path, lambda d: d.pop("approvedBy"))
    with pytest.raises(FactsError, match="approvedBy"):
        load_facts(facts_path)
    edit_facts(facts_path, lambda d: d.update(approvedBy={"name": " "}))
    with pytest.raises(FactsError, match="approvedBy"):
        load_facts(facts_path)


def test_facts_with_a_bad_header_are_rejected(tmp_path, facts_path):
    edit_facts(facts_path, lambda d: d.update(schemaVersion=2))
    with pytest.raises(FactsError, match="schemaVersion"):
        load_facts(facts_path)
    with pytest.raises(FactsError, match="cannot read"):
        load_facts(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(FactsError, match="cannot read"):
        load_facts(tmp_path / "bad.json")


def test_duplicate_json_keys_are_rejected(tmp_path):
    path = tmp_path / "dup.json"
    path.write_text(SAMPLE.read_text().replace('"standard": 175,', '"standard": 175, "standard": 99,'))
    with pytest.raises(FactsError, match="duplicate key"):
        load_facts(path)


def test_prohibited_list_is_required(facts_path):
    edit_facts(facts_path, lambda d: d.pop("prohibitedPublicClaims"))
    with pytest.raises(FactsError, match="prohibitedPublicClaims"):
        load_facts(facts_path)


@pytest.mark.parametrize("body,message", [
    ("claims:\n  x:\n    texts: ['{n} things']\n    slots: {n: approvedClaims.nope}\n", "unknown fact path"),
    ("claims:\n  x:\n    texts: ['over 500 happy homes']\n" + SOURCED, "numbers come from facts"),
    ("claims:\n  x:\n    texts: ['{n} things']\n" + SOURCED, "undefined slots"),
    ("claims:\n  x:\n    texts: ['things']\n    slots: {n: approvedClaims.rating}\n", "not used by any text"),
    ("claims:\n  x:\n    texts: ['{n:>5} things']\n    slots: {n: approvedClaims.rating}\n", "plain"),
    ("claims:\n  x:\n    texts: ['{n.real} things']\n    slots: {n: approvedClaims.rating}\n", "plain"),
    ("claims:\n  x:\n    texts: ['insured {n}']\n    slots: {n: approvedClaims.fullyInsured}\n", "non-empty string or an integer"),
    ("claims:\n  x:\n    texts: ['insured']\n    requires: {path: approvedClaims.gone, equals: true}\n", "unknown fact path"),
    ("claims:\n  x:\n    texts: ['bonded and insured']\n" + SOURCED, "prohibited phrase"),
    ("claims:\n  x:\n    texts: ['same text']\n" + SOURCED + "  y:\n    texts: ['Same   Text']\n" + SOURCED, "render the same text"),
    ("claims:\n  Bad-Id:\n    texts: ['x']\n" + SOURCED, "snake_case"),
    ("claims:\n  x:\n    texts: ['a']\n  x:\n    texts: ['b']\n", "duplicate key"),
    ("claims:\n  x:\n    texts: ['a']\n    colour: red\n", "colour"),
    ("claims:\n  x:\n    texts: []\n", "texts"),
    ("claims:\n  x:\n    texts: ['a']\n" + SOURCED + "blocked_phrases: ['%%']\n", "no words"),
    ("claims:\n  made_up:\n    texts: ['we guarantee an immaculate result']\n", "needs a slot or a `requires`"),
    ("claims:\n  made_up:\n    texts: ['{n} things']\n    slots: {}\n", "needs a slot or a `requires`"),
])
def test_bad_claims_file_fails_at_load(tmp_path, facts_path, body, message):
    with pytest.raises(FactsError, match=message):
        load_facts_policy(write_claims(tmp_path, body), facts_path, tenant_slug="wwg")


def test_claims_for_another_tenant_are_refused(tmp_path, facts_path):
    path = write_claims(tmp_path, "claims:\n  x:\n    texts: ['a']\n" + SOURCED)
    assert load_facts_policy(path, facts_path, tenant_slug="wwg").tenant_slug == "wwg"
    with pytest.raises(FactsError, match="expected 'other'"):
        load_facts_policy(path, facts_path, tenant_slug="other")


def test_tenant_blocked_phrase_is_added_to_the_facts_list(tmp_path, facts_path):
    path = write_claims(tmp_path, "claims:\n  x:\n    texts: ['a claim']\n" + SOURCED + "blocked_phrases: ['miracle shine']\n")
    policy = load_facts_policy(path, facts_path, tenant_slug="wwg")
    assert ("prohibited_phrase", None) in codes(policy.check_text("Miracle  shine!"))
    assert ("prohibited_phrase", None) in codes(policy.check_text("Fully bonded"))  # from the facts file


# --- the real tenant file against the real facts ------------------------------------------------------------


@pytest.mark.skipif(not REAL_FACTS.is_file(), reason="approved-business-facts.json of WWG is not on this machine")
def test_wwg_claims_are_built_from_the_real_approved_facts():
    real = json.loads(REAL_FACTS.read_text())
    policy = load_facts_policy(CLAIMS, REAL_FACTS, tenant_slug="wwg")
    assert policy.version == load_facts(REAL_FACTS).version
    catalog = policy.catalog()
    prices = real["approvedStartingPricesUsd"]
    assert catalog["price_standard"] == (f"standard cleaning from ${prices['standard']}",)
    assert catalog["price_deep"] == (f"deep cleaning from ${prices['deep']}",)
    assert catalog["phone"] == (real["contact"]["phone"],)
    assert catalog["estimate_url"] == (real["contact"]["estimateUrl"],)
    assert catalog["free_reclean"][0] == f"free re-clean within {real['approvedClaims']['freeRecleanWindowHours']} hours"
    assert policy.claims["reviews"].status == "hold"
    for phrase in real["prohibitedPublicClaims"]:
        assert not policy.check_text(phrase).ok, phrase
    assert not policy.check_text("200+ reviews").ok
    assert not policy.check_text("99.99% bacteria").ok
    for texts in catalog.values():
        for text in texts:
            assert policy.check_text(text).ok, text
