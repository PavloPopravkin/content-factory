"""Bot message catalogs: one YAML per language, flat dotted keys, identical key set in every language.

Use `t(language, "card.approved", when=..., channels=...)`. Strings are plain text (the bot sends no parse_mode).
Unknown key or missing parameter raises I18nError: a wrong message must fail in tests or at boot, not reach a person.
Call `validate_catalogs()` once at bot startup (fail-fast, PLAN 4 п.6 spirit: broken config stops the start).
"""
from collections.abc import Hashable, Mapping
from functools import lru_cache
from importlib import resources
from string import Formatter
import re

import yaml

LANGUAGES = ("uk", "ru", "en")
DEFAULT_LANGUAGE = "en"  # used only for a language we have no catalog for, never for a missing key
PLURAL_CATEGORIES = ("one", "few", "many", "other")
REQUIRED_PLURALS = {"en": ("one", "other"), "uk": ("one", "few", "many"), "ru": ("one", "few", "many")}

_SEGMENT = re.compile(r"^[a-z0-9_]+$")
_FIELD = re.compile(r"^[a-z_][a-z0-9_]*$")

Entry = str | dict[str, str]


class I18nError(Exception):
    pass


class _StrictLoader(yaml.SafeLoader):
    """safe_load keeps the last of two equal keys; in a message catalog that silently drops a text."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):  # an unhashable key is rejected by the parent class
                if key in seen:
                    raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep)


def normalize_language(code: str | None) -> str:
    """'uk-UA' -> 'uk'; anything without a catalog -> DEFAULT_LANGUAGE."""
    primary = re.split(r"[-_]", (code or "").strip().lower(), maxsplit=1)[0]
    return primary if primary in LANGUAGES else DEFAULT_LANGUAGE


def plural_category(language: str, n: int) -> str:
    """CLDR category for a non-negative integer. en: one/other; uk and ru: one/few/many."""
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise I18nError(f"plural count must be a non-negative integer, got {n!r}")
    if language == "en":
        return "one" if n == 1 else "other"
    if language in ("uk", "ru"):
        if n % 10 == 1 and n % 100 != 11:
            return "one"
        if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
            return "few"
        return "many"
    raise I18nError(f"no plural rule for language {language!r}")


def _template_fields(template: str, where: str) -> frozenset[str]:
    names = set()
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as exc:
        raise I18nError(f"{where}: bad template {template!r}: {exc}") from None
    for _, field, spec, conversion in parsed:
        if field is None:
            continue
        if not _FIELD.fullmatch(field) or spec or conversion:
            raise I18nError(f"{where}: only plain {{name}} placeholders are allowed, got field {field!r}")
        names.add(field)
    return frozenset(names)


def placeholders(entry: Entry, where: str = "entry") -> frozenset[str]:
    forms = entry.values() if isinstance(entry, dict) else [entry]
    return frozenset().union(*(_template_fields(form, where) for form in forms))


def _flatten(node: Mapping, prefix: str, out: dict[str, Entry], language: str) -> None:
    for segment, value in node.items():
        if not isinstance(segment, str) or not _SEGMENT.fullmatch(segment):
            raise I18nError(f"{language}: bad key segment {segment!r} under {prefix or '<root>'}")
        key = f"{prefix}{segment}"
        if isinstance(value, str):
            if not value or value != value.strip() or "\n" in value:
                raise I18nError(f"{language}: {key} must be a non-empty single line without edge spaces")
            out[key] = value
        elif isinstance(value, dict) and value and set(value) <= set(PLURAL_CATEGORIES):
            expected = REQUIRED_PLURALS[language]
            if set(value) != set(expected):
                raise I18nError(f"{language}: {key} needs plural forms {sorted(expected)}, has {sorted(value)}")
            for form, text in value.items():
                if not isinstance(text, str) or not text or text != text.strip() or "\n" in text:
                    raise I18nError(f"{language}: {key}.{form} must be a non-empty single line without edge spaces")
            # `n` may be left out of a form ("a file"); any other parameter must be in every form, or the
            # message loses data for some counts only.
            by_form = {form: _template_fields(text, f"{language}: {key}.{form}") - {"n"} for form, text in value.items()}
            if len(set(by_form.values())) != 1:
                shown = {form: sorted(names) for form, names in by_form.items()}
                raise I18nError(f"{language}: {key} plural forms use different parameters: {shown}")
            out[key] = dict(value)
        elif isinstance(value, dict) and value:
            _flatten(value, f"{key}.", out, language)
        else:
            raise I18nError(f"{language}: {key} must be a string, a plural mapping or a section")


def parse_catalog(language: str, text: str) -> dict[str, Entry]:
    """Parse and validate one language file into {dotted key: str | {plural category: str}}."""
    if language not in REQUIRED_PLURALS:
        raise I18nError(f"unsupported language {language!r}")
    try:
        data = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise I18nError(f"{language}: invalid YAML: {exc}") from None
    if not isinstance(data, dict) or not data:
        raise I18nError(f"{language}: catalog must be a non-empty mapping")
    out: dict[str, Entry] = {}
    _flatten(data, "", out, language)
    for key, entry in out.items():
        placeholders(entry, f"{language}: {key}")
    return out


def read_catalog(package: str, language: str) -> dict[str, Entry]:
    """The `<language>.yaml` that lies in `package`; the admin pages keep their own catalogs the same way."""
    path = resources.files(package).joinpath(f"{language}.yaml")
    try:
        return parse_catalog(language, path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise I18nError(f"{language}: cannot read catalog: {exc}") from None


@lru_cache(maxsize=None)
def catalog(language: str) -> Mapping[str, Entry]:
    return read_catalog(__package__, language)


def check_parity(catalogs: Mapping[str, Mapping[str, Entry]]) -> None:
    """Every language must carry the same keys, the same plural-or-plain shape and the same placeholders."""
    reference_language = next(iter(catalogs))
    reference = catalogs[reference_language]
    problems = []
    for language, current in catalogs.items():
        if language == reference_language:
            continue
        missing, extra = sorted(set(reference) - set(current)), sorted(set(current) - set(reference))
        if missing:
            problems.append(f"{language} lacks keys present in {reference_language}: {missing}")
        if extra:
            problems.append(f"{language} has keys absent in {reference_language}: {extra}")
        for key in sorted(set(reference) & set(current)):
            if isinstance(reference[key], dict) != isinstance(current[key], dict):
                problems.append(f"{key}: plural/plain shape differs between {reference_language} and {language}")
            elif placeholders(reference[key]) != placeholders(current[key]):
                problems.append(f"{key}: placeholders {sorted(placeholders(current[key]))} in {language} "
                                f"differ from {sorted(placeholders(reference[key]))} in {reference_language}")
    if problems:
        raise I18nError("catalog parity broken:\n" + "\n".join(problems))


def validate_catalogs() -> None:
    check_parity({language: catalog(language) for language in LANGUAGES})


def t(language: str | None, key: str, **params: object) -> str:
    """Render message `key` in the member's language. Plural keys take an integer `n`."""
    lang = normalize_language(language)
    return format_message(catalog(lang), lang, key, params)


def format_message(entries: Mapping[str, Entry], lang: str, key: str, params: Mapping[str, object]) -> str:
    """Render `key` of one catalog. A value goes in as it is: braces inside it are never a placeholder."""
    entry = entries.get(key)
    if entry is None:
        raise I18nError(f"unknown message key {key!r} for language {lang!r}")
    if isinstance(entry, dict):
        entry = entry[plural_category(lang, params.get("n"))]  # type: ignore[arg-type]
    try:
        return entry.format(**params)
    except KeyError as exc:
        raise I18nError(f"{lang}: {key} needs parameter {exc.args[0]!r}") from None
