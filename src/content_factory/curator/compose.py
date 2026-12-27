"""Captions with claims: the curator names a claim, the factory writes it (PLAN-PLATFORM 7.3, 4 FactClaim, F3 T3.3).

A commerce caption carries every statement about the company as a placeholder `{{claim:<ref>}}`. `<ref>` is a
`ref` the runner listed in input.json: `fact_id` for the canonical wording, `fact_id.N` for the N-th approved
rendering of the same claim. The factory replaces the placeholder by that rendering of the compiled FactClaim,
so the words and the values come from claims.yaml and the approved facts file, and from nowhere else.

Four checks decide, two of them with the tenant's FactsPolicy (it never raises; an error inside it is a
violation, so a deny):
1. The prose alone, with the placeholders taken out, holds no claim at all: no claim vocabulary and no number,
   and no approved claim text typed by hand either. A typed claim would be one whose provenance nobody declared,
   so every claim of an admitted caption is a placeholder, traceable to its FactClaim.
2. The rendered caption passes as a whole (words around a placeholder cannot negate or narrow it, prohibited
   phrases are matched across the joins), and the claims it carries are exactly the declared ones.
3. The prose is ASCII letters only (emoji and punctuation are free): the vocabulary is English, and a look-alike
   letter would hide a claim word from it.
4. With `prose_words` in claims.yaml the prose has only those words. The vocabulary knows some English claims, so
   without the list "It will cure you" passes; a tenant that writes in another language has to have it (runner.py).

A tenant without a facts policy (charity, ministry) has no claim catalogue: placeholders and declared claims are
refused there, its captions are prose only.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

from ..facts import FactsPolicy

# Anything inside double braces is a placeholder attempt; only `claim:<ref>` is one.
_BRACES = re.compile(r"\{\{(.*?)\}\}", re.S)
_WORD = re.compile(r"#?\w+")
# What may stand between the words of a closed prose: spaces, ASCII punctuation and pictures. A list of what is allowed,
# because Unicode draws letters in dozens of blocks (circled, squared, flags, combining, braille).
_PICTURE = (r"\u203c\u2049\u2194-\u2199\u21a9\u21aa\u231a\u231b\u23e9-\u23f3\u23f8-\u23fa\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe"
            r"\u2600-\u27bf\u2934\u2935\u2b05-\u2b07\u2b1b\u2b1c\u2b50\u2b55\ufe0f\u200d\U0001f300-\U0001f64f"
            r"\U0001f680-\U0001f6ff\U0001f7e0-\U0001f7eb\U0001f900-\U0001f9ff\U0001fa70-\U0001faff")
# Pictures that show a word or a number: recycling codes, dice, numbered dingbats, ATM, 24, 8, calendar, 100, ZZZ,
# BACK to ABC, clock faces, font sizes, WC, information, medals, jackpot, dollar.
_WRITTEN = (r"\u2673-\u2679\u2680-\u2685\u2776-\u2793\U0001f3e7\U0001f3ea\U0001f3b0\U0001f3b1\U0001f4a4"
            r"\U0001f4af\U0001f4b2\U0001f4c5\U0001f4c6\U0001f502\U0001f519-\U0001f524\U0001f549\U0001f550-\U0001f567"
            r"\U0001f5d3\U0001f5da\U0001f5db\U0001f6be\U0001f6c8\U0001f947-\U0001f949")
_FREE = re.compile(rf"(?![{_WRITTEN}])[\s!-/:-@\[-`{{-~\u2026{_PICTURE}]")
_REF = re.compile(r"claim:([a-z][a-z0-9_]*)(?:\.([0-9]{1,2}))?")


@dataclass(frozen=True)
class Composed:
    text: str                  # the caption to publish; "" when there are reasons
    claims: tuple[str, ...]    # fact ids the caption carries, sorted
    reasons: tuple[str, ...]   # why the caption is refused; empty = admitted

    @property
    def ok(self) -> bool:
        return not self.reasons


def claim_catalog(facts: FactsPolicy) -> list[dict[str, Any]]:
    """What input.json offers the curator: one entry per approved rendering of every active claim."""
    entries = []
    for fact_id, renderings in sorted(facts.catalog().items()):
        for number, text in enumerate(renderings):
            entries.append({"ref": fact_id if number == 0 else f"{fact_id}.{number}", "fact_id": fact_id, "text": text})
    return entries


def _not_usable(facts: FactsPolicy, inner: str) -> str:
    match = _REF.fullmatch(inner)
    if match is None:
        return f"{{{{{inner}}}}} is not a claim placeholder; only {{{{claim:<ref>}}}} may stand in double braces"
    claim = facts.claims.get(match.group(1))
    if claim is not None and claim.status != "active":
        return f"claim {claim.fact_id} is {claim.status}: {claim.reason}"
    return f"{{{{{inner}}}}} names no approved claim rendering"


def compose(caption: str, declared: Sequence[str], facts: FactsPolicy | None) -> Composed:
    """Render the placeholders of one caption and judge the result. Never raises for a bad caption."""
    reasons: list[str] = []
    found = list(_BRACES.finditer(caption))
    if facts is None:
        if found:
            reasons.append("claims: this tenant has no facts policy, a caption cannot carry claim placeholders")
        if declared:
            reasons.append("claims: this tenant has no facts policy, `claims` must be empty")
        if not found and ("{{" in caption or "}}" in caption):
            reasons.append("claims: unbalanced double braces")
        return Composed("" if reasons else caption, (), tuple(reasons))

    refs = {entry["ref"]: entry for entry in claim_catalog(facts)}
    rendered: list[str] = []
    prose: list[str] = []
    used: list[str] = []
    last = 0
    for match in found:
        rendered.append(caption[last:match.start()])
        prose.append(caption[last:match.start()])
        last = match.end()
        ref = _REF.fullmatch(match.group(1))
        entry = refs.get(match.group(1)[len("claim:"):]) if ref else None
        if entry is None:
            reasons.append(f"claims: {_not_usable(facts, match.group(1))}")
            continue
        rendered.append(entry["text"])
        prose.append(" ")  # a word on each side of a placeholder must not fuse into a new one
        used.append(entry["fact_id"])
    rendered.append(caption[last:])
    prose.append(caption[last:])
    prose_text, text = "".join(prose), "".join(rendered)
    if "{{" in prose_text or "}}" in prose_text:
        reasons.append("claims: unbalanced double braces")

    carried = sorted(set(used))
    listed = sorted(set(declared))
    if len(listed) != len(declared):
        reasons.append("claims: `claims` lists a fact twice")
    for fact_id in sorted(set(listed) - set(carried)):
        reasons.append(f"claims: `claims` lists {fact_id} but the caption has no placeholder for it")
    for fact_id in sorted(set(carried) - set(listed)):
        reasons.append(f"claims: the caption uses {fact_id} but `claims` does not list it")

    seen: set[str] = set()

    def add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    lookalikes = sorted({ch for ch in prose_text if ch.isalpha() and not ch.isascii()})
    if lookalikes:
        # The vocabulary of the facts policy is English: a Cyrillic "e" or a dotless "i" inside "insured" would
        # slip past it while a reader still sees the word. Prose of a tenant with a claim catalogue is ASCII letters.
        reasons.append(f"claims: prose may use only ASCII letters (look-alike letters hide claims), found {lookalikes}")
    if facts.prose_words is not None:
        rest = _WORD.sub(lambda word: "" if word.group() in facts.prose_words else word.group(), prose_text)
        strange = sorted({*_WORD.findall(rest), *_FREE.sub("", _WORD.sub("", rest))})
        if strange:
            reasons.append(f"claims: prose may use only the words {sorted(facts.prose_words)}, found {strange}")
    alone = facts.check_text(prose_text)
    for violation in alone.violations:
        add(f"facts: {violation.code}: {violation.match}")
    for use in alone.claims:
        add(f"claims: {use.fact_id} is typed as prose ({use.text!r}); write it as {{{{claim:<ref>}}}}")
    whole = facts.check_text(text)
    for violation in whole.violations:
        add(f"facts: {violation.code}: {violation.match}")
    if not reasons and whole.fact_ids != carried:
        add(f"claims: the rendered caption carries {whole.fact_ids}, the placeholders name {carried}")
    return Composed("" if reasons else text, tuple(carried), tuple(reasons))
