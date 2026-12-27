"""Closed set of business claims for commerce tenants (plan F1 T1.4, sections 7.3 and 4 FactClaim).

Every statement about the company in a commerce post comes from a typed template (`tenants/<slug>/claims.yaml`)
whose values are read from the client's approved facts file. Free prose may not add facts: numbers, prices,
guarantees, credentials and the other claim-bearing vocabulary below are rejected unless they sit inside a
rendered template. The facts version is the digest of the canonical facts file, never a hand-assigned number,
so any edit of the file changes the version and every approval bound to the old version stops matching.

This is a deterministic floor, not a semantic fact checker: prose that asserts something without using the
vocabulary below (a place name, a negated claim) is out of reach and is covered by the owner's approval and the
media QA, see docs/facts.md. Errors in loading are `FactsError` (fail-fast at startup); errors while checking a
text deny it (`internal_error`), they are never read as "no violations". A policy whose facts file has changed since it
was compiled denies everything (`facts_changed`) until `reload()`.
"""

from dataclasses import dataclass
from datetime import datetime
import hashlib
import itertools
import json
from pathlib import Path
import re
from string import Formatter
from typing import Annotated, Any, Literal
import unicodedata

from pydantic import ConfigDict, Field, field_validator, model_validator
import yaml
from yaml.constructor import ConstructorError

from .models import Model

_SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_NAME = r"^[a-z][a-z0-9_]*$"
_MASK = "\x00"


class FactsError(ValueError):
    """The facts file or claims.yaml is unusable. Startup must fail, nothing may fall back to 'no rules'."""


class FactsViolation(ValueError):
    def __init__(self, report: "FactsReport"):
        self.report = report
        super().__init__("; ".join(f"{v.code}: {v.match}" for v in report.violations))


# --- text normalisation -------------------------------------------------------------------------------------

_QUOTES = {0x2018: "'", 0x2019: "'", 0x201B: "'", 0x2032: "'", 0x02BC: "'", 0x201C: '"', 0x201D: '"'}
_DASHES = {cp: "-" for cp in (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212)}


_BLANKS = frozenset("\u115f\u1160\u2800\u3164\uffa0")  # render as nothing, yet are letters or symbols to Unicode


def _is_invisible(ch: str) -> bool:
    """Characters a reader does not see but a regex does: they could split a word and hide it from the checks."""
    category = unicodedata.category(ch)
    if category == "Cc":
        return not ch.isspace()  # NUL, C1 controls; real whitespace is collapsed later. NUL is also the claim mask.
    return category in ("Cf", "Co", "Mn", "Me") or ch in _BLANKS  # format, private use, combining marks, variation selectors


def _normalise(text: str) -> str:
    """NFKC (fullwidth digits, ligatures), drop invisible characters, one kind of quote, dash and space. Case is kept."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if not _is_invisible(ch)).translate(_QUOTES).translate(_DASHES)
    return re.sub(r"\s+", " ", text).strip()


def _fold(text: str) -> str:
    return _normalise(text).casefold()


def _tokens(folded: str) -> list[str]:
    return re.findall(r"[^\W_]+", folded)


def _has_run(tokens: list[str], run: list[str]) -> bool:
    n = len(run)
    return any(tokens[i : i + n] == run for i in range(len(tokens) - n + 1))


# --- facts file ---------------------------------------------------------------------------------------------


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _canonical_digest(data: Any) -> str:
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class FactsFile:
    path: Path
    data: dict[str, Any]
    digest: str
    approved_by: str
    approved_at: datetime
    prohibited: tuple[str, ...]

    @property
    def version(self) -> str:
        return f"sha256:{self.digest}"

    def lookup(self, dotted: str) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                raise FactsError(f"unknown fact path {dotted!r} in {self.path.name}")
            node = node[part]
        return node


def load_facts(path: str | Path) -> FactsFile:
    """Read an approved-business-facts file. Provenance (who approved, when) is mandatory: facts without an
    approver are not facts. The digest covers the whole parsed file, key order and whitespace aside."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise FactsError(f"cannot read facts file {path}: {exc}") from exc
    try:
        if not isinstance(data, dict) or data.get("schemaVersion") != 1:
            raise ValueError("expected an object with schemaVersion 1")
        approver = data["approvedBy"]["name"]
        if not isinstance(approver, str) or not approver.strip():
            raise ValueError("approvedBy.name is empty")
        approved_at = datetime.fromisoformat(str(data["approvedAtUtc"]).replace("Z", "+00:00"))
        if approved_at.tzinfo is None:
            raise ValueError("approvedAtUtc needs a UTC offset")
        prohibited = data["prohibitedPublicClaims"]
        if not isinstance(prohibited, list) or not all(isinstance(p, str) and _tokens(_fold(p)) for p in prohibited):
            raise ValueError("prohibitedPublicClaims must be a list of non-empty strings")
    except (KeyError, TypeError, ValueError) as exc:
        raise FactsError(f"invalid facts file {path}: {exc!r}") from exc
    return FactsFile(path, data, _canonical_digest(data), approver.strip(), approved_at, tuple(prohibited))


def _scalar(value: Any, path: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        raise FactsError(f"fact {path!r} must be a non-empty string or an integer to be used in a claim")
    return str(value).strip()


# --- claims.yaml --------------------------------------------------------------------------------------------


class SlotSource(Model):
    path: str
    # The approved value is a list joined by this separator; any single item (or the whole value) is allowed.
    split: str | None = Field(default=None, min_length=1)


class Requirement(Model):
    path: str
    equals: bool | int | str


class ClaimSpec(Model):
    # First text is canonical (`render`); the others are approved wordings of the same claim.
    texts: list[str] = Field(min_length=1)
    slots: dict[str, SlotSource] = Field(default_factory=dict)
    # The claim may be used only while the facts file says so (e.g. fullyInsured is still true).
    requires: Requirement | None = None
    # Open question: the claim exists but may not be used until a person resolves the reason written here.
    hold: str | None = Field(default=None, min_length=1)
    # url: a rendered link may carry a query string or fragment (utm tags).
    kind: Literal["text", "url"] = "text"

    @field_validator("texts")
    @classmethod
    def nonblank(cls, value: list[str]) -> list[str]:
        if any(not t.strip() for t in value):
            raise ValueError("claim text cannot be blank")
        return value

    @field_validator("slots", mode="before")
    @classmethod
    def shorthand(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: {"path": v} if isinstance(v, str) else v for k, v in value.items()}
        return value

    @model_validator(mode="after")
    def has_a_source(self) -> "ClaimSpec":
        # A wording with no path into the facts file has no provenance: typing it here would approve it.
        if not self.slots and self.requires is None:
            raise ValueError("a claim needs a slot or a `requires` path into the facts file")
        return self


class ClaimsFile(Model):
    schema_version: Literal[1]
    tenant: str = Field(pattern=_SLUG)
    facts_schema_version: int
    claims: dict[str, ClaimSpec] = Field(min_length=1)
    # Extra tenant prohibitions. The facts file's own prohibitedPublicClaims always apply on top.
    blocked_phrases: list[str] = Field(default_factory=list)
    # The only words the curator may type outside placeholders, exact, e.g. ["#YouthInAction"]. The claim vocabulary is
    # English, so a tenant that writes in another language must close its prose. None: any words the vocabulary passes.
    prose_words: list[Annotated[str, Field(pattern=r"^#?[A-Za-z]+$")]] | None = None

    @field_validator("claims")
    @classmethod
    def valid_ids(cls, value: dict[str, ClaimSpec]) -> dict[str, ClaimSpec]:
        for fact_id in value:
            if not re.fullmatch(_NAME, fact_id):
                raise ValueError(f"claim id {fact_id!r} must be snake_case")
        return value


class _UniqueKeyLoader(yaml.SafeLoader):
    """PyYAML keeps the last of two equal keys silently; a duplicated claim id must not override another."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError:  # unhashable key: the base class reports it
                continue
            if duplicate:
                raise ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        return super().construct_mapping(node, deep)


# --- compiled claims ----------------------------------------------------------------------------------------


class FactClaim(Model):
    """One template bound to one facts version (plan section 4: FactClaim)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_slug: str
    fact_id: str
    templates: tuple[str, ...]
    slots_schema: dict[str, str]  # slot name -> path in the facts file
    slot_values: dict[str, tuple[str, ...]]  # slot name -> approved values, whole value first
    facts_version: str
    kind: Literal["text", "url"]
    status: Literal["active", "hold", "unsupported"]
    reason: str | None = None
    renderings: tuple[str, ...]  # every text the claim can take, all slot values filled in


def _placeholders(template: str) -> list[str]:
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as exc:
        raise FactsError(f"bad claim template {template!r}: {exc}") from exc
    names: list[str] = []
    for literal, field, spec, conversion in parsed:
        if re.search(r"[\d{}]", literal):
            raise FactsError(f"claim template {template!r}: digits and braces cannot be typed in, numbers come from facts")
        if field is None:
            continue
        if not re.fullmatch(_NAME, field) or spec or conversion:
            raise FactsError(f"claim template {template!r}: placeholders must be plain {{name}}")
        names.append(field)
    return names


def _compile(tenant: str, fact_id: str, spec: ClaimSpec, facts: FactsFile, blocked: list[tuple[str, list[str]]]) -> FactClaim:
    values: dict[str, tuple[str, ...]] = {}
    for name, source in spec.slots.items():
        whole = _scalar(facts.lookup(source.path), source.path)
        parts = [p.strip() for p in whole.split(source.split)] if source.split else []
        values[name] = tuple(dict.fromkeys([whole, *(p for p in parts if p)]))
    used: set[str] = set()
    renderings: list[str] = []
    for template in spec.texts:
        names = sorted(set(_placeholders(template)))
        unknown = set(names) - set(spec.slots)
        if unknown:
            raise FactsError(f"claim {fact_id!r}: template {template!r} uses undefined slots {sorted(unknown)}")
        used.update(names)
        for combo in itertools.product(*(values[n] for n in names)):
            renderings.append(template.format(**dict(zip(names, combo))))
    if set(spec.slots) - used:
        raise FactsError(f"claim {fact_id!r}: slots {sorted(set(spec.slots) - used)} are not used by any text")
    renderings = list(dict.fromkeys(renderings))
    for text in renderings:
        run = _tokens(_fold(text))
        if not run:
            raise FactsError(f"claim {fact_id!r}: rendering {text!r} is empty")
        for phrase, phrase_run in blocked:
            if _has_run(run, phrase_run):
                raise FactsError(f"claim {fact_id!r}: rendering {text!r} contains the prohibited phrase {phrase!r}")

    status: Literal["active", "hold", "unsupported"] = "active"
    reason = None
    if spec.requires is not None:
        actual = facts.lookup(spec.requires.path)
        if type(actual) is not type(spec.requires.equals) or actual != spec.requires.equals:
            status, reason = "unsupported", f"{spec.requires.path} is {actual!r} in the facts file, not {spec.requires.equals!r}"
    if spec.hold is not None:
        status, reason = "hold", spec.hold
    return FactClaim(
        tenant_slug=tenant, fact_id=fact_id, templates=tuple(spec.texts),
        slots_schema={n: s.path for n, s in spec.slots.items()}, slot_values=values,
        facts_version=facts.version, kind=spec.kind, status=status, reason=reason, renderings=tuple(renderings),
    )


def _rendering_regex(rendering: str, kind: str) -> re.Pattern[str]:
    """Text claims are matched on casefolded text. A url claim is matched on text that keeps its case, because
    only the scheme and host are case-insensitive: /BOOK/ is not the approved /book/."""
    if kind == "url":
        exact = _normalise(rendering).rstrip("/")
        head = re.match(r"[a-z][a-z0-9+.-]*://[^/?#\s]*", exact, re.IGNORECASE)
        end = head.end() if head else len(exact)
        # the optional tail is a query or fragment (utm tags); `_check` still reads its words
        body = (f"(?i:{re.escape(exact[:end])})" + re.escape(exact[end:]) + r"/?(?P<tail>[?#]\S*)?(?!\w|[/-]|\.\w)")
    else:
        folded = _fold(rendering)
        body = r"[\s-]+".join(re.escape(t) for t in re.split(r"[\s-]+", folded) if t) + r"(?!\w)"
    return re.compile(r"(?<!\w)" + body)


# --- vocabulary that may only appear inside a rendered claim -----------------------------------------------
# Minimums live in code: a tenant can add `blocked_phrases`, it cannot make this list shorter.

_NUMBER_WORDS = (
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
    r"eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundreds?|thousands?|millions?|dozens?|zero)\b"
)
# "one" alone is a pronoun; it counts as a number next to money or a span of time ("one dollar", "one hour").
_NUMBER_PATTERNS = tuple(re.compile(p) for p in (
    r"\d(?:[\d.,]*\d)?\+?", r"[%$€£¢]", r"\bpercent\b", _NUMBER_WORDS,
    r"\b(?:dollars?|bucks?|cents?|usd)\b", r"\bone[- ](?:year|month|week|day|hour|minute)s?\b",
))

_LEXICON: dict[str, tuple[str, ...]] = {
    "guarantee": (
        r"\bguarant(?:ee|eed|ees|eeing|y|ies)\b", r"\bwarrant(?:y|ies|ed)\b", r"\bpromis(?:e|es|ed|ing)\b",
        r"\bmoney[- ]?back\b", r"\brefund\w*", r"\bsatisfaction\b", r"\bsatisfied\b", r"\brisk[- ]?free\b",
        r"\bno[- ]risk\b", r"\bno questions asked\b", r"\bor (?:it'?s )?free\b", r"\bre-?clean\w*", r"\bmake it right\b",
        r"\b(?:returned|reimburs\w*|compensat\w*|deposits?|money)\b",
    ),
    "credential": (
        r"\blicen[sc]ed?\b", r"\bbonded\b", r"\bcertifi(?:ed|cations?)\b", r"\baccredited\b", r"\binsured\b",
        r"\binsurance\b", r"\bbbb\b", r"\bbetter business bureau\b", r"\baward[- ]winning\b", r"\bawards?\b",
        r"\bbackground[- ]?check\w*", r"\bvetted\b", r"\bscreened\b", r"\btrained\b", r"\b(?:epa|osha|cdc|iicrc)\b",
        r"\bcoverage\b", r"\bliabilit\w*", r"\bcovered (?:by|against)\b",
    ),
    "product": (
        r"\b(?:eco|environment\w*)[- ]?(?:safe|friendly|conscious)\b", r"\bnon[- ]?toxic\b",
        r"\b(?:detergents?|chemicals?|disinfectants?|cleaning (?:agents?|products?|solutions?))\b", r"\b(?:toxin|chemical|fragrance|allergen)[- ]free\b",
        r"\bgreen[- ]clean\w*", r"\borganic\b", r"\bnatural (?:products?|ingredients?|cleaners?|cleaning)\b",
        r"\bplant[- ]based\b", r"\bbiodegradable\b", r"\bhypoallergenic\b", r"\b(?:pet|kid|child|baby|family)[- ](?:safe|friendly)\b",
        r"\bsafe (?:for|around) (?:kids|children|pets|babies|families|your family)\b",
        r"\bown (?:supplies|products|equipment)\b", r"\b(?:supplies|products|equipment) (?:are )?(?:included|provided)\b",
    ),
    "efficacy": (
        r"\b(?:germs?|bacteria\w*|virus\w*|viral|pathogens?|allergens?)\b", r"\bdisinfect\w*", r"\bsaniti[sz]\w*",
        r"\bsteril[iy]\w*", r"\banti[- ]?(?:bacterial|microbial|viral)\b", r"\bhospital[- ]grade\b", r"\bkills?\b",
        r"\bhealth(?:y|ier|ful)?\b",
    ),
    "reviews": (
        r"\breviews?\b", r"\btestimonials?\b", r"\bratings?\b", r"\brated\b", r"\bstars?\b", r"\btrusted by\b",
        r"\bloved by\b", r"\bhappy (?:clients|customers)\b", r"\b(?:clients|customers) (?:love|trust)\b",
    ),
    "superlative": (
        r"\bbest\b", r"\bnumber (?:one|1)\b", r"\b(?:leading|premier|finest|unmatched|unbeatable|unrivall?ed|world[- ]class)\b",
        r"\bsecond to none\b", r"\btop[- ](?:rated|tier|notch|quality|choice|ranked)\b",
        r"\b(?:highest|lowest|cheapest|fastest)\b", r"\bmost (?:trusted|reliable|affordable|experienced)\b",
        r"\b(?:cheap\w*|affordable)\b",
    ),
    "offer": (
        r"(?<![\w-])free(?![\w-])", r"\bdiscount\w*", r"\bsav(?:e|es|ing|ings)\b", r"\bsale\b", r"\bdeals?\b",
        r"\bspecial offer\b", r"\bcoupons?\b", r"\bpromo\w*", r"\bcomplimentary\b", r"\bno hidden (?:fees|costs)\b",
        r"\bflat[- ]rate\b", r"\bprice[- ]match\w*", r"\bno[- ](?:obligation|commitment|contract)s?\b",
        r"\bno extra (?:charge|cost|fees)\b", r"\bcancel anytime\b",
    ),
    "identity": (
        r"\b(?:family|owner|locally|veteran|women|woman|minority)[- ](?:owned|run|operated)\b", r"\bsmall[- ]business\b",
        r"\bdecades?\b", r"\bgenerations?\b", r"\bexperienced\b", r"\byears? of\b", r"\b(?:established|founded)\b",
        r"\b(?:serving|serves|we serve)\b", r"\b(?:located|based|headquartered)\b", r"\bservice areas?\b",
        r"\bneighbou?rhoods?\b", r"\b(?:same|next)[- ]day\b", r"\bemergency\b", r"\bon[- ]time\b",
    ),
    # A price is bound to its unit and its floor: "$175 per bedroom" is not the approved "from $175".
    "pricing": (
        r"\bper\b", r"\bhourly\b", r"\band up\b", r"\bstarting (?:at|from|price)\b", r"\bhalf[- ](?:price|off)\b",
        r"/\s?(?:hr|hour|mo|month|visit|room|bedroom|bathroom|sq\w*|ft)\b",
    ),
    # A claim set aside as `_MASK` may not be negated, narrowed or made conditional by the words around it.
    "qualifier": (
        r"\b(?:not|never|no longer|isn't|aren't|wasn't|weren't|without|almost|nearly|mostly|partly|partially|soon|pending|barely)"
        r"\b[ ,]+(?:[\w'-]+[ ,]+){0,2}" + _MASK,
        _MASK + r"[ ,]+(?:against|only|except|excluding|unless|beyond|up to|but)\b",
    ),
    "contact": (
        r"https?://", r"\bwww\.", r"(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.]+", r"(?<![\w@])@\w", r"\b[a-z0-9-]+\.(?:com|net|org|io|co|us|info|biz)\b",
    ),
}
_LEXICON_RE = {category: tuple(re.compile(p) for p in patterns) for category, patterns in _LEXICON.items()}


# --- report -------------------------------------------------------------------------------------------------


class ClaimUse(Model):
    fact_id: str
    text: str


class Violation(Model):
    code: Literal[
        "prohibited_phrase", "claim_on_hold", "claim_unsupported", "unknown_number", "unapproved_claim", "facts_changed", "internal_error"
    ]
    match: str
    category: str | None = None
    message: str


class FactsReport(Model):
    """`facts_version` goes into the content hash; `claims_digest` into the journal next to the decision."""

    ok: bool
    tenant_slug: str
    facts_version: str
    claims_digest: str
    claims: list[ClaimUse]
    violations: list[Violation]

    @property
    def fact_ids(self) -> list[str]:
        return sorted({c.fact_id for c in self.claims})


# --- policy -------------------------------------------------------------------------------------------------


class FactsPolicy:
    def __init__(self, tenant_slug: str, facts: FactsFile, claims: list[FactClaim], blocked: list[str], claims_digest: str,
                 claims_path: Path, prose_words: frozenset[str] | None = None):
        self.prose_words = prose_words
        self.tenant_slug = tenant_slug
        self.facts = facts
        self.claims_path = claims_path
        self.claims = {c.fact_id: c for c in claims}
        self.claims_digest = claims_digest
        self._blocked = [(p, _tokens(_fold(p))) for p in blocked]
        seen: dict[str, str] = {}
        matchers: list[tuple[int, FactClaim, re.Pattern[str]]] = []
        for claim in claims:
            for text in claim.renderings:
                key = _fold(text)
                if seen.setdefault(key, claim.fact_id) != claim.fact_id:
                    raise FactsError(f"claims {seen[key]!r} and {claim.fact_id!r} render the same text {text!r}")
                matchers.append((len(key), claim, _rendering_regex(text, claim.kind)))
        # Longest first, so "you pay after the clean" is taken whole before "pay after the clean".
        ordered = [(c, rx) for _, c, rx in sorted(matchers, key=lambda m: -m[0])]
        self._url_matchers = [m for m in ordered if m[0].kind == "url"]  # run on text that keeps its case
        self._text_matchers = [m for m in ordered if m[0].kind == "text"]  # run on casefolded text

    @property
    def version(self) -> str:
        return self.facts.version

    def reload(self) -> "FactsPolicy":
        """A new policy from the same files. The answer to a `facts_changed` violation."""
        return load_facts_policy(self.claims_path, self.facts.path, tenant_slug=self.tenant_slug)

    def catalog(self) -> dict[str, tuple[str, ...]]:
        """The wording the curator may use: fact_id -> approved texts. Held and unsupported claims are absent."""
        return {c.fact_id: c.renderings for c in self.claims.values() if c.status == "active"}

    def render(self, fact_id: str, **choices: str) -> str:
        """Canonical text of a claim. A slot with several approved values takes the whole value unless chosen."""
        claim = self.claims.get(fact_id)
        if claim is None:
            raise FactsError(f"unknown claim {fact_id!r}")
        if claim.status != "active":
            raise FactsError(f"claim {fact_id!r} is {claim.status}: {claim.reason}")
        template = claim.templates[0]
        names = sorted(set(_placeholders(template)))
        values = {}
        for name in names:
            value = choices.get(name, claim.slot_values[name][0])
            if value not in claim.slot_values[name]:
                raise FactsError(f"claim {fact_id!r}: {value!r} is not an approved value of slot {name!r}")
            values[name] = value
        extra = set(choices) - set(names)
        if extra:
            raise FactsError(f"claim {fact_id!r}: unknown slots {sorted(extra)}")
        return template.format(**values)

    def check_text(self, text: str) -> FactsReport:
        """Admit or deny one text. Never raises: an error while checking is a denial, not a pass.

        The facts file is read again on every call. A policy compiled from an older file denies everything
        (`facts_changed`) until `reload()`, so a withdrawn fact cannot be published from a long-lived process."""
        try:
            return self._check(text)
        except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected, including a non-str input
            violation = Violation(code="internal_error", match=type(exc).__name__, message=f"facts check failed: {exc}")
            return self._report([], [violation])

    def require(self, text: str) -> FactsReport:
        report = self.check_text(text)
        if not report.ok:
            raise FactsViolation(report)
        return report

    def _report(self, uses: list[ClaimUse], violations: list[Violation]) -> FactsReport:
        unique = list({(v.code, v.category, v.match): v for v in violations}.values())
        return FactsReport(ok=not unique, tenant_slug=self.tenant_slug, facts_version=self.facts.version,
                           claims_digest=self.claims_digest, claims=uses, violations=unique)

    def _check(self, text: str) -> FactsReport:
        if not isinstance(text, str):
            raise TypeError(f"text must be str, got {type(text).__name__}")
        if load_facts(self.facts.path).digest != self.facts.digest:  # an unreadable file raises: denied as internal_error
            return self._report([], [Violation(code="facts_changed", match=self.facts.path.name,
                                               message="the facts file changed after this policy was loaded, reload it")])
        folded = _fold(text)
        violations: list[Violation] = []
        uses: list[ClaimUse] = []
        tails: list[str] = []

        # Prohibited phrases are matched on the whole text, before claim spans are set aside,
        # so a rendered claim can never hide one.
        tokens = _tokens(folded)
        for phrase, run in self._blocked:
            if _has_run(tokens, run):
                violations.append(Violation(code="prohibited_phrase", match=phrase, message=f"{phrase!r} is on the prohibited list"))

        def set_aside(claim: FactClaim, match: re.Match[str]) -> str:
            if claim.status == "active":
                uses.append(ClaimUse(fact_id=claim.fact_id, text=match.group(0)))
            else:
                code = "claim_on_hold" if claim.status == "hold" else "claim_unsupported"
                violations.append(Violation(code=code, match=match.group(0),
                                            message=f"claim {claim.fact_id!r} cannot be used: {claim.reason}"))
            if match.groupdict().get("tail"):
                tails.append(match.group("tail"))
            return _MASK

        exact = _normalise(text)
        for claim, regex in self._url_matchers:
            exact = regex.sub(lambda m, claim=claim: set_aside(claim, m), exact)
        work = exact.casefold()
        for claim, regex in self._text_matchers:
            work = regex.sub(lambda m, claim=claim: set_aside(claim, m), work)

        for pattern in _NUMBER_PATTERNS:
            for match in pattern.finditer(work):
                violations.append(Violation(code="unknown_number", match=match.group(0),
                                            message=f"{match.group(0)!r} is not a number from an approved claim"))
        # A link may carry utm tags, not wording: the words of a query or fragment get the same vocabulary check.
        for tail in tails:
            work += " " + re.sub(r"[\W_]+", " ", tail.casefold())
        for category, patterns in _LEXICON_RE.items():
            for pattern in patterns:
                for found in pattern.finditer(work):
                    shown = found.group(0).replace(_MASK, "[claim]")
                    violations.append(Violation(code="unapproved_claim", category=category, match=shown,
                                                message=f"{shown!r} makes a {category} claim outside the approved claims"))
        return self._report(uses, violations)


def load_facts_policy(claims_path: str | Path, facts_path: str | Path, *, tenant_slug: str) -> FactsPolicy:
    """Compile `claims.yaml` against the facts file. Anything inconsistent raises `FactsError`.
    The tenant is stated by the caller and must be the one the claims file is written for."""
    claims_path = Path(claims_path)
    facts = load_facts(facts_path)
    try:
        parsed = yaml.load(claims_path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
        claims_file = ClaimsFile.model_validate(parsed)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise FactsError(f"invalid claims file {claims_path}: {exc}") from exc
    if claims_file.tenant != tenant_slug:
        raise FactsError(f"{claims_path} is for tenant {claims_file.tenant!r}, expected {tenant_slug!r}")
    if claims_file.facts_schema_version != facts.data["schemaVersion"]:
        raise FactsError(f"{claims_path} expects facts schema {claims_file.facts_schema_version}, file has {facts.data['schemaVersion']}")
    blocked_phrases = [*facts.prohibited, *claims_file.blocked_phrases]
    blocked = [(p, _tokens(_fold(p))) for p in blocked_phrases]
    if any(not run for _, run in blocked):
        raise FactsError("a blocked phrase has no words")
    compiled = [_compile(claims_file.tenant, fact_id, spec, facts, blocked) for fact_id, spec in claims_file.claims.items()]
    # The digest is compared with stored QA verdicts (media/qa.py): a key nobody set must not change it.
    digest = _canonical_digest(claims_file.model_dump(mode="json", exclude={"prose_words"} if claims_file.prose_words is None else None))
    words = None if claims_file.prose_words is None else frozenset(claims_file.prose_words)
    return FactsPolicy(claims_file.tenant, facts, compiled, blocked_phrases, digest, claims_path, words)
