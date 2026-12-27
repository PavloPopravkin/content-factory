"""Texts of the admin pages: one YAML per language, parsed and checked by the same code as the bot catalogs.

A text is plain text, never markup: Jinja escapes it together with the values put into it. A page takes the language
from its context (`lang`, the tenant's `languages.ops`), so nothing here remembers a language between requests.

Stored codes are shown through `word`, texts composed by the core (planner, shabbat, storage) through `phrase`. What
neither of them knows is shown as it is: an unknown code or a new technical text must not break a page.
"""
from collections.abc import Mapping
from datetime import date, datetime, timezone
from functools import lru_cache
import re
from string import Formatter

from ...bot.i18n import (DEFAULT_LANGUAGE, LANGUAGES, Entry, check_parity, format_message, normalize_language,
                         read_catalog)

# Sections whose English texts are composed by the core; `phrase` finds them by section.
PHRASES = ("http", "approval_error", "plan_rule", "shabbat_reason")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


@lru_cache(maxsize=None)
def catalog(language: str) -> Mapping[str, Entry]:
    return read_catalog(__package__, language)


def validate_catalogs() -> None:
    check_parity({language: catalog(language) for language in LANGUAGES})
    for section in PHRASES:
        _patterns(section)  # a text that cannot be a pattern stops the start, not the first refused request


def t(language: str | None, key: str, /, **params: object) -> str:
    """Text `key` in `language`. Plural keys take an integer `n`. An unknown key or a missing parameter raises."""
    lang = normalize_language(language)
    return format_message(catalog(lang), lang, key, params)


def word(language: str | None, group: str, code: object) -> str:
    """The catalog word for a stored code (`code.<group>.<code>`), or the code itself when there is none."""
    entry = catalog(normalize_language(language)).get(f"code.{group}.{code}")
    return entry if isinstance(entry, str) else str(code)


@lru_cache(maxsize=None)
def _patterns(section: str) -> tuple[tuple[str, re.Pattern[str]], ...]:
    """The English texts of a section as patterns, in catalog order: a narrower text must stand above a wider one."""
    found = []
    for key, entry in catalog(DEFAULT_LANGUAGE).items():
        if key.startswith(f"{section}.") and isinstance(entry, str):
            pattern = "".join(re.escape(literal) + (f"(?P<{field}>.+)" if field else "")
                              for literal, field, _, _ in Formatter().parse(entry))
            found.append((key, re.compile(pattern, re.DOTALL)))
    return tuple(found)


def find_phrase(language: str | None, section: str, text: str) -> str | None:
    """`text` composed by the core in English, said in `language`; None when the section has no such text."""
    for key, pattern in _patterns(section):
        if match := pattern.fullmatch(text):
            params = match.groupdict()
            if "kind" in params:
                params["kind"] = word(language, "kind", params["kind"])
            return t(language, key, **params)
    return None


def phrase(language: str | None, section: str, text: str) -> str:
    return find_phrase(language, section, text) or text


def reason(language: str | None, raw: object) -> str:
    """A guard reason: `code`, or `code:detail` where the detail is a field path, a method, a code or a rule text.
    An English page shows the stored reason itself, the way docs/guard-contract.md lists it."""
    text = str(raw)
    if normalize_language(language) == DEFAULT_LANGUAGE:
        return text
    known = catalog(normalize_language(language))
    if f"code.reason.{text}" in known:
        return word(language, "reason", text)
    code, colon, detail = text.partition(":")
    if not colon or f"code.reason.{code}" not in known:
        return text
    if code == "policy":
        detail = phrase(language, "plan_rule", detail)
    elif code == "shabbat_error":
        detail = word(language, "shabbat", detail)
    elif code == "step_disabled":
        detail = word(language, "step", detail)
    elif code == "channel_owner":
        detail = word(language, "owner", detail)
    return t(language, "common.reason_detail", reason=word(language, "reason", code), detail=detail)


def shabbat_reason(language: str | None, text: str) -> str:
    """A Shabbat verdict's reason. Anything but the three known texts is a technical error, shown with its detail."""
    return find_phrase(language, "shabbat_reason", text) or t(language, "common.shabbat_error", detail=text)


def weekday(language: str | None, day: date) -> str:
    return t(language, f"date.weekday.{WEEKDAYS[day.weekday()]}")


def month(language: str | None, day: date) -> str:
    return t(language, f"date.month.{MONTHS[day.month - 1]}")


def day_text(language: str | None, day: date) -> str:
    """A calendar date in digits, for "Week of ..."."""
    return t(language, "date.day", year=f"{day.year:04d}", month=f"{day:%m}", day=f"{day:%d}")


def local_text(language: str | None, at: datetime) -> str:
    """Weekday, day, month and time of a moment that is already in the zone of the reader."""
    return t(language, "date.local", weekday=weekday(language, at), day=at.day, month=month(language, at),
             time=f"{at:%H:%M}")


def utc_text(language: str | None, at: datetime, *, seconds: bool = False) -> str:
    at = at.astimezone(timezone.utc)
    return t(language, "date.utc", year=f"{at:%Y}", month=f"{at:%m}", day=f"{at:%d}",
             time=f"{at:%H:%M:%S}" if seconds else f"{at:%H:%M}")
