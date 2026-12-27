"""Shabbat window: the one implementation every engine of the platform imports (PLAN 7.1, T1.1).

Rules, all enforced here and not in tenant config:

* The window of one location opens `PRE_MIN` before sunset of its LOCAL Friday and closes
  `POST_MIN` after sunset of its LOCAL Saturday. A tenant may widen both margins, never narrow them.
* The platform window is the UNION of the windows of the tenant locations and the platform `baseline()`: the places
  file of the installation, read again on every check. No tenant can switch the platform baseline off, and an
  installation whose file is missing or broken is closed (`error_no_baseline`).
* Window edges are whole UTC minutes, rounded outwards (start down, end up), so every runtime that
  imports this module (and every vector in tests/vectors/shabbat.json) sees the same instant.
* `send_deadline` = next window start minus a lead (`LEAD_MIN`: 15 min photo, 60 min video). An upload
  accepted by a provider before the deadline can still finish later: that residual risk is in
  docs/shabbat.md and DEBT, it is not hidden here.
* Fail closed. `check()` never raises and never allows on a problem: a naive time, a bad tz, a bad
  coordinate, a polar day without sunset, or any bug gives a deny with its own `error_*` code, which a
  caller can tell apart from a real Shabbat deny (`in_window`, `send_deadline`).

Half-open intervals: `start` is the first denied instant, `end` is the first allowed instant again.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .solar import sunset

PRE_MIN = 30    # window opens this long before Friday sunset
POST_MIN = 70   # and closes this long after Saturday sunset (40 tzeit + 30 reserve)
LEAD_MIN = {"photo": 15, "video": 60}  # send_deadline lead; media=None is an instant action with lead 0
TZ_LON_TOLERANCE_DEG = 60  # a tz whose UTC offset is further from the longitude than this is a config error
# A margin or pad above this is a config error. `union_windows` looks only at the last and the next Friday of a
# location, which is exact while margin + pad stays under ~6 days; a wider request would be silently cut back.
MAX_MARGIN_MIN = 2 * 24 * 60
PLACES_ENV = "CF_PLATFORM_PLACES"  # another path of the places file; it can move the file, never switch it off
PLACES_FILE = "/etc/content-factory/platform/places.json"
PLACES_BYTES = 64 * 1024  # hundreds of places; the file is read on every check


class Code(StrEnum):
    OK = "ok"
    IN_WINDOW = "in_window"
    SEND_DEADLINE = "send_deadline"
    ERR_NAIVE_TIME = "error_naive_time"
    ERR_BAD_TZ = "error_bad_tz"
    ERR_BAD_LOCATION = "error_bad_location"
    ERR_BAD_INPUT = "error_bad_input"
    ERR_NO_SUNSET = "error_no_sunset"
    ERR_NO_BASELINE = "error_no_baseline"
    ERR_INTERNAL = "error_internal"


class ShabbatError(Exception):
    def __init__(self, code: Code, message: str):
        super().__init__(message)
        self.code = code


def _int_min(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ShabbatError(Code.ERR_BAD_INPUT, f"{name} must be a non-negative integer, got {value!r}")
    return value


def _margin(name: str, value: Any) -> int:
    if _int_min(name, value) > MAX_MARGIN_MIN:
        raise ShabbatError(Code.ERR_BAD_INPUT, f"{name} must not exceed {MAX_MARGIN_MIN} minutes, got {value!r}")
    return value


def _number(name: str, value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ShabbatError(Code.ERR_BAD_LOCATION, f"{name} must be a number in [{low}, {high}], got {value!r}")
    return value


@dataclass(frozen=True)
class Location:
    """A place whose Shabbat counts. `pad_min` widens that place's window on both sides (platform presets only)."""
    name: str
    lat: float
    lon: float
    tz: str
    pad_min: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ShabbatError(Code.ERR_BAD_LOCATION, f"location name must be a non-empty string, got {self.name!r}")
        _number("lat", self.lat, -90, 90)
        _number("lon", self.lon, -180, 180)
        _margin("pad_min", self.pad_min)
        zone = self.zone
        # The tz picks the local Friday. A tz on another continent silently picks the wrong day. The plain (not
        # circular) difference is deliberate: across the date line (Apia UTC+13 at longitude -171.75) the civil date
        # and the solar date that sunset() takes differ by one day, the window would land on Saturday evening.
        offsets = {zone.utcoffset(datetime(2026, month, 15)) for month in (1, 7)}
        if all(abs(off.total_seconds() / 240 - self.lon) > TZ_LON_TOLERANCE_DEG for off in offsets):
            raise ShabbatError(Code.ERR_BAD_TZ, f"tz {self.tz} does not fit longitude {self.lon} of {self.name}")

    @property
    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ShabbatError(Code.ERR_BAD_TZ, f"unknown tz {self.tz!r} for {self.name}") from exc


@dataclass(frozen=True)
class Window:
    start: datetime  # UTC, first denied instant
    end: datetime    # UTC, first allowed instant after the window
    names: tuple[str, ...]  # locations that make up this (possibly merged) window

    def contains(self, at: datetime) -> bool:
        return self.start <= at < self.end


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    code: Code
    reason: str
    window: Window | None = None          # window that contains `at`, or the next one when allowed
    send_deadline: datetime | None = None  # next window start minus lead (allowed verdicts only)
    resume_at: datetime | None = None      # first instant this action may run again (denied by Shabbat only)

    def __bool__(self) -> bool:
        # `if check(...):` must not read a deny as true: a plain dataclass instance is always truthy
        return self.allowed

    @property
    def is_error(self) -> bool:
        return self.code.value.startswith("error_")

    @property
    def reasons(self) -> list[str]:
        """Stable deny codes of docs/automation-inventory.md CF-5, empty when allowed. A computation error is told
        apart from a real Shabbat. The one mapping every gate of the platform uses."""
        if self.allowed:
            return []
        if self.is_error:
            return ["shabbat_unknown", f"shabbat_error:{self.code.value}"]
        return ["shabbat_deadline" if self.code == Code.SEND_DEADLINE else "shabbat_window"]

    def as_dict(self) -> dict[str, Any]:
        window = None if self.window is None else {
            "start": _iso(self.window.start), "end": _iso(self.window.end), "locations": list(self.window.names)}
        return {"allowed": self.allowed, "code": self.code.value, "reason": self.reason, "window": window,
                "send_deadline": _iso(self.send_deadline), "resume_at": _iso(self.resume_at)}


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _floor_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _ceil_minute(moment: datetime) -> datetime:
    floored = _floor_minute(moment)
    return floored if floored == moment else floored + timedelta(minutes=1)


def window_for(location: Location, friday: date, *, margin_before_min: int = 0, margin_after_min: int = 0) -> Window:
    """Window of one location for the Friday `friday` (a calendar date in that location). Margins only widen."""
    if isinstance(friday, datetime) or not isinstance(friday, date) or friday.weekday() != 4:
        raise ShabbatError(Code.ERR_BAD_INPUT, f"window_for needs a Friday date, got {friday!r}")
    before = max(PRE_MIN, _margin("margin_before_min", margin_before_min)) + location.pad_min
    after = max(POST_MIN, _margin("margin_after_min", margin_after_min)) + location.pad_min
    friday_sunset = sunset(friday, location.lat, location.lon)
    saturday_sunset = sunset(friday + timedelta(days=1), location.lat, location.lon)
    if friday_sunset is None or saturday_sunset is None:  # polar day or night: no sunset, no guess
        raise ShabbatError(Code.ERR_NO_SUNSET, f"no sunset at {location.name} around {friday}")
    return Window(_floor_minute(friday_sunset - timedelta(minutes=before)),
                  _ceil_minute(saturday_sunset + timedelta(minutes=after)), (location.name,))


def union_windows(at: datetime, locations: Iterable[Location], *, margin_before_min: int = 0,
                  margin_after_min: int = 0) -> list[Window]:
    """Merged windows around `at`: the last and the next Friday of EACH location, counted in its own tz.

    The last Friday (today if it is Friday) holds the window that may contain `at`; the next one gives the upcoming
    start. A window ends on Saturday evening, so no older Friday can matter."""
    raw: list[Window] = []
    for location in locations:
        local = at.astimezone(location.zone).date()
        friday = local - timedelta(days=(local.weekday() - 4) % 7)
        for week in (0, 1):
            raw.append(window_for(location, friday + timedelta(weeks=week),
                                  margin_before_min=margin_before_min, margin_after_min=margin_after_min))
    raw.sort(key=lambda w: (w.start, w.end))
    merged: list[Window] = []
    for window in raw:
        if merged and window.start <= merged[-1].end:
            last = merged[-1]
            names = last.names + tuple(n for n in window.names if n not in last.names)
            merged[-1] = Window(last.start, max(last.end, window.end), names)
        else:
            merged.append(window)
    return merged


# Tenant locations by name (the --preset option). They are not the platform baseline: that one is never in the code.
CHICAGO = Location("chicago", 41.8781, -87.6298, "America/Chicago")
KYIV = Location("kyiv", 50.4501, 30.5234, "Europe/Kyiv")
PRESETS = {"chicago": CHICAGO, "kyiv": KYIV}


def baseline() -> tuple[Location, ...]:
    """The places whose Shabbat holds the whole installation, from its places file (docs/shabbat.md).

    Read on every call, without a cache: a replaced file counts from the next check, with no restart. Every fault
    raises `ShabbatError` with `ERR_NO_BASELINE`. There is no default place and no way to say "off"."""
    path = Path(os.environ.get(PLACES_ENV) or PLACES_FILE)
    try:
        # Without O_NONBLOCK a pipe in place of the file would hold the check until somebody writes to it.
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("not a regular file")
            data = file.read(PLACES_BYTES + 1)
        if len(data) > PLACES_BYTES:
            raise ValueError(f"over {PLACES_BYTES} bytes")
        return _read_places(json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys))
    except Exception as exc:  # fail closed: whatever is wrong with the file, the installation has no baseline
        raise ShabbatError(Code.ERR_NO_BASELINE, f"no platform baseline in {path}: {type(exc).__name__}: {exc}") from exc


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):  # json keeps the last one: a second "places" would silently replace the first
        raise ValueError("a key is given twice")
    return doc


def _read_places(doc: Any) -> tuple[Location, ...]:
    # Exact keys: a field this reader does not know ("active": false) may mean something, so it is refused, not skipped.
    if not isinstance(doc, dict) or set(doc) != {"schema", "places"}:
        raise ValueError("expected an object with exactly the keys schema and places")
    if type(doc["schema"]) is not int or doc["schema"] != 1:
        raise ValueError(f"unknown schema {doc['schema']!r}, expected 1")
    if not isinstance(doc["places"], list) or not doc["places"]:
        raise ValueError("places must be a list of at least one place")
    for place in doc["places"]:
        if not isinstance(place, dict) or set(place) != {"name", "lat", "lon", "tz"}:
            raise ValueError(f"a place needs exactly the keys name, lat, lon and tz, got {place!r}")
    places = tuple(Location(**place) for place in doc["places"])
    if len({place.name for place in places}) != len(places):
        raise ValueError("place names must be unique")
    "".join(place.name for place in places).encode()  # a lone surrogate cannot be shown or hashed
    return places


def fingerprint(places: Iterable[Location]) -> str:
    """sha256 of a list of places: the same places in another order or file layout give the same value."""
    rows = sorted([place.name, float(place.lat), float(place.lon), place.tz, place.pad_min] for place in places)
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _coerce(item: Any) -> Location:
    if isinstance(item, Location):
        return item
    try:
        get = item.__getitem__ if isinstance(item, Mapping) else lambda key: getattr(item, key)
        return Location(get("name"), get("lat"), get("lon"), get("tz"))
    except (KeyError, AttributeError, TypeError) as exc:
        raise ShabbatError(Code.ERR_BAD_LOCATION, f"cannot read a location from {item!r}") from exc


def _deny(code: Code, reason: str) -> Verdict:
    return Verdict(False, code, reason)


def check(at: datetime, locations: Iterable[Any] | None = (), media: str | None = None, *,
          margin_before_min: int = 0, margin_after_min: int = 0, lead_min: int = 0) -> Verdict:
    """May an action that touches the outside world happen at `at`? Never raises, errors deny.

    `locations`: tenant places (Location, or mapping/object with name, lat, lon, tz); the places of `baseline()`
    are always added. `media`: "photo", "video" or None (no upload, lead 0). The margin and lead arguments
    can only widen the hard minimums.
    """
    try:
        return _check(at, locations, media, margin_before_min, margin_after_min, lead_min)
    except ShabbatError as exc:
        return _deny(exc.code, str(exc))
    except Exception as exc:  # fail closed: a bug must never read as "not Shabbat"
        return _deny(Code.ERR_INTERNAL, f"{type(exc).__name__}: {exc}")


def _check(at: Any, locations: Iterable[Any] | None, media: str | None, margin_before_min: int,
           margin_after_min: int, lead_min: int) -> Verdict:
    if not isinstance(at, datetime):
        raise ShabbatError(Code.ERR_BAD_INPUT, f"at must be a datetime, got {at!r}")
    if at.tzinfo is None or at.utcoffset() is None:
        raise ShabbatError(Code.ERR_NAIVE_TIME, "at must be timezone-aware")
    if media is not None and media not in LEAD_MIN:
        raise ShabbatError(Code.ERR_BAD_INPUT, f"media must be one of {sorted(LEAD_MIN)} or None, got {media!r}")
    lead = timedelta(minutes=max(LEAD_MIN.get(media, 0), _int_min("lead_min", lead_min)))
    if locations is not None and (isinstance(locations, (str, bytes, Mapping)) or not isinstance(locations, Iterable)):
        raise ShabbatError(Code.ERR_BAD_LOCATION, f"locations must be a list of places or None, got {locations!r}")
    places = tuple(dict.fromkeys([*(_coerce(item) for item in locations or ()), *baseline()]))

    windows = union_windows(at, places, margin_before_min=margin_before_min, margin_after_min=margin_after_min)
    current = next((w for w in windows if w.contains(at)), None)
    if current is not None:
        return Verdict(False, Code.IN_WINDOW, f"inside Shabbat window of {', '.join(current.names)}",
                       window=current, resume_at=current.end)
    upcoming = min((w for w in windows if w.start > at), key=lambda w: w.start)
    deadline = upcoming.start - lead
    if at >= deadline:
        return Verdict(False, Code.SEND_DEADLINE, f"send deadline {_iso(deadline)} passed, lead {lead}",
                       window=upcoming, resume_at=upcoming.end)
    return Verdict(True, Code.OK, "outside Shabbat windows and before the send deadline",
                   window=upcoming, send_deadline=deadline)


# Shell callers (legacy engines): ONLY exit code 0 allows. Everything else, including a crash (1),
# a bad command line (2) or a missing package, is a deny.
EXIT_CODES = {Code.OK: 0, Code.IN_WINDOW: 3, Code.SEND_DEADLINE: 4}
EXIT_ERROR = 9


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m content_factory.shabbat",
                                     description="Exit 0 = allowed, 3 = Shabbat, 4 = send deadline, 9 = error (deny).")
    parser.add_argument("--at", help="ISO-8601 time with offset; default is now")
    parser.add_argument("--media", choices=sorted(LEAD_MIN))
    parser.add_argument("--preset", action="append", default=[], choices=sorted(PRESETS),
                        help="tenant location on top of the platform baseline; repeatable")
    args = parser.parse_args(argv)
    try:
        at = datetime.now(timezone.utc) if args.at is None else datetime.fromisoformat(args.at)  # --at '' is an error
        verdict = check(at, [PRESETS[name] for name in args.preset], args.media)
    except ValueError as exc:
        verdict = _deny(Code.ERR_BAD_INPUT, f"cannot read --at: {exc}")
    print(json.dumps(verdict.as_dict(), ensure_ascii=False))
    return EXIT_CODES.get(verdict.code, EXIT_ERROR)


if __name__ == "__main__":
    sys.exit(main())
