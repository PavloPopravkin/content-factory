"""T1.1: the Shabbat window module, proven by shared vectors (PLAN 7.1, changelog M02/H10/H11).

tests/vectors/shabbat.json is the contract other engines run in their own CI: 52 Fridays x Chicago and Kyiv, plus
probes at +-1 minute around every window edge and error cases. The file names its own platform baseline (`platform`),
so it does not depend on the places file of any installation.
Regenerate after a deliberate change: CF_REGEN_VECTORS=1 pytest tests/test_shabbat_vectors.py -k current
The file must change only in a reviewed diff; test_vectors_agree_with_independent_sunset keeps it honest.
"""
from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfoNotFoundError

import pytest

from content_factory import shabbat
from content_factory.shabbat import (CHICAGO, KYIV, Code, Location, ShabbatError, check, main, union_windows,
                                     window_for)

VECTORS = Path(__file__).parent / "vectors" / "shabbat.json"
FIRST_FRIDAY = date(2026, 10, 23)  # 52 Fridays to 2027-10-15: EU DST ends 10-25, US 11-01, US starts 03-14, EU 03-28
WEEKS = 52
TENANTS = {"wwg": ["chicago", "kyiv"], "yourhelp": ["kyiv"]}  # PLAN 1.2
PLATFORM = ["kyiv"]  # the baseline of the vectors, not of an installation
PLACES = {loc.name: loc for loc in (CHICAGO, KYIV)}
# Constants of PLAN 7.1, written here on purpose and not imported: the test must not agree with a wrong module.
PRE, POST, LEAD = 30, 70, {"photo": 15, "video": 60}


def z(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text: str) -> datetime:
    return datetime.fromisoformat(text)


def reference_verdict(at: datetime, start: datetime, end: datetime, media: str | None) -> tuple[bool, str]:
    """The rule of 7.1 on one merged window, deliberately written apart from check()."""
    if start <= at < end:
        return False, "in_window"
    if media and start - timedelta(minutes=LEAD[media]) <= at < start:
        return False, "send_deadline"
    return True, "ok"


ERROR_CASES = [
    {"case": "naive time", "at": "2026-11-06T12:00:00", "locations": [], "code": "error_naive_time"},
    {"case": "unknown tz", "at": "2026-11-06T12:00:00Z", "code": "error_bad_tz",
     "locations": [{"name": "x", "lat": 10, "lon": 10, "tz": "Mars/Olympus_Mons"}]},
    {"case": "empty tz", "at": "2026-11-06T12:00:00Z", "code": "error_bad_tz",
     "locations": [{"name": "x", "lat": 10, "lon": 10, "tz": ""}]},
    {"case": "tz from another continent", "at": "2026-11-06T12:00:00Z", "code": "error_bad_tz",
     "locations": [{"name": "chicago", "lat": 41.88, "lon": -87.63, "tz": "Europe/Kyiv"}]},
    {"case": "latitude out of range", "at": "2026-11-06T12:00:00Z", "code": "error_bad_location",
     "locations": [{"name": "x", "lat": 91, "lon": 10, "tz": "Europe/Kyiv"}]},
    {"case": "longitude is a string", "at": "2026-11-06T12:00:00Z", "code": "error_bad_location",
     "locations": [{"name": "x", "lat": 10, "lon": "10", "tz": "Europe/Kyiv"}]},
    {"case": "location without lon", "at": "2026-11-06T12:00:00Z", "code": "error_bad_location",
     "locations": [{"name": "x", "lat": 10, "tz": "Europe/Kyiv"}]},
    {"case": "unknown media", "at": "2026-11-06T12:00:00Z", "media": "audio", "locations": [],
     "code": "error_bad_input"},
    {"case": "negative margin", "at": "2026-11-06T12:00:00Z", "margin_before_min": -5, "locations": [],
     "code": "error_bad_input"},
    {"case": "fractional margin", "at": "2026-11-06T12:00:00Z", "margin_after_min": 30.5, "locations": [],
     "code": "error_bad_input"},
    {"case": "polar night, no sunset", "at": "2026-12-18T12:00:00Z", "code": "error_no_sunset",
     "locations": [{"name": "pole-station", "lat": 89.9, "lon": 0, "tz": "UTC"}]},
]


def build_vectors() -> dict:
    weeks, probes = [], []
    for week in range(WEEKS):
        friday = FIRST_FRIDAY + timedelta(weeks=week)
        windows = {name: window_for(loc, friday) for name, loc in PLACES.items()}
        weeks.append({"friday": friday.isoformat(),
                      "windows": {name: [z(w.start), z(w.end)] for name, w in windows.items()}})
        for tenant, names in TENANTS.items():
            members = sorted((windows[n] for n in {*names, *PLATFORM}), key=lambda w: w.start)
            reach = members[0].end
            for member in members[1:]:
                assert member.start <= reach, f"{friday} {tenant}: windows leave a gap, union is not one interval"
                reach = max(reach, member.end)
            start, end = members[0].start, reach
            minute = timedelta(minutes=1)
            for media, offsets in ((None, (-minute, timedelta(0), (end - start) / 2 // minute * minute,
                                           end - start - minute, end - start)),
                                   ("photo", (-LEAD["photo"] * minute - minute, -LEAD["photo"] * minute)),
                                   ("video", (-LEAD["video"] * minute - minute, -LEAD["video"] * minute))):
                for offset in offsets:
                    at = start + offset
                    allowed, code = reference_verdict(at, start, end, media)
                    probes.append([tenant, z(at), media, allowed, code])
    return {
        "about": "Shabbat window vectors, PLAN 7.1. Half-open windows [start, end). Regenerate: see "
                 "tests/test_shabbat_vectors.py. A probe is [tenant, at, media, allowed, code]; the tenant "
                 "locations come from `tenants` plus `platform` (always added).",
        "constants": {"pre_min": PRE, "post_min": POST, "lead_min": LEAD},
        "locations": [{"name": loc.name, "lat": loc.lat, "lon": loc.lon, "tz": loc.tz, "pad_min": loc.pad_min}
                      for loc in PLACES.values()],
        "tenants": TENANTS,
        "platform": PLATFORM,
        "weeks": weeks,
        "probes": probes,
        "errors": ERROR_CASES,
    }


def render(doc: dict) -> str:
    parts = []
    for key, value in doc.items():
        if isinstance(value, list):
            body = ",\n".join("  " + json.dumps(item, ensure_ascii=False) for item in value)
            parts.append(f' "{key}": [\n{body}\n ]')
        else:
            parts.append(f' "{key}": ' + json.dumps(value, ensure_ascii=False, indent=1).replace("\n", "\n "))
    return "{\n" + ",\n".join(parts) + "\n}\n"


@pytest.fixture(scope="module")
def vectors() -> dict:
    return json.loads(VECTORS.read_text())


def test_vectors_file_is_current():
    fresh = render(build_vectors())
    if os.environ.get("CF_REGEN_VECTORS") == "1":
        VECTORS.write_text(fresh)
    assert VECTORS.exists(), "run once with CF_REGEN_VECTORS=1"
    assert VECTORS.read_text() == fresh, "shabbat.py no longer produces tests/vectors/shabbat.json; review, then CF_REGEN_VECTORS=1"


def test_vector_shape_and_coverage(vectors):
    assert len(vectors["weeks"]) == 52
    assert {loc["name"] for loc in vectors["locations"]} == {"chicago", "kyiv"}
    assert vectors["platform"] == ["kyiv"]
    # M02: DST of the US and the EU in different weeks, date boundaries.
    fridays = [FIRST_FRIDAY + timedelta(weeks=i) for i in range(WEEKS)]
    for zone, changes in (("America/Chicago", 2), ("Europe/Kyiv", 2)):
        loc = Location("probe", 41.88 if zone.startswith("America") else 50.45,
                       -87.63 if zone.startswith("America") else 30.52, zone)
        offsets = [datetime(f.year, f.month, f.day, 12, tzinfo=loc.zone).utcoffset() for f in fridays]
        assert sum(a != b for a, b in zip(offsets, offsets[1:])) == changes, zone
    mismatch = {(datetime(f.year, f.month, f.day, 12, tzinfo=CHICAGO.zone).utcoffset(),
                 datetime(f.year, f.month, f.day, 12, tzinfo=KYIV.zone).utcoffset()) for f in fridays}
    assert len(mismatch) >= 3, "the range must hold weeks where US and EU clocks disagree in both directions"
    chicago_ends = [parse(w["windows"]["chicago"][1]) for w in vectors["weeks"]]
    assert any(end.date() > parse(w["friday"] + "T00:00:00Z").date() + timedelta(days=1)
               for end, w in zip(chicago_ends, vectors["weeks"])), "a Chicago summer window must end past UTC midnight"


def named_places(vectors: dict, names: list[str]) -> list[dict]:
    by_name = {loc["name"]: loc for loc in vectors["locations"]}
    return [{k: by_name[name][k] for k in ("name", "lat", "lon", "tz")} for name in names]


@pytest.fixture
def vectors_baseline(vectors, places_file):
    """An installation whose places file holds the baseline of the vectors."""
    places_file.write_doc({"schema": 1, "places": named_places(vectors, vectors["platform"])})


def test_probes_through_check(vectors, vectors_baseline):
    """What another engine does: feed each probe to check() and compare."""
    wrong = []
    for tenant, at, media, allowed, code in vectors["probes"]:
        verdict = check(parse(at), named_places(vectors, vectors["tenants"][tenant]), media)
        if (verdict.allowed, verdict.code.value) != (allowed, code):
            wrong.append((tenant, at, media, (allowed, code), (verdict.allowed, verdict.code.value)))
    assert len(vectors["probes"]) >= 900
    assert not wrong, wrong[:5]


def test_error_vectors_deny_with_their_own_code(vectors, vectors_baseline):
    assert {c["code"] for c in vectors["errors"]} >= {
        "error_naive_time", "error_bad_tz", "error_bad_location", "error_bad_input", "error_no_sunset"}
    for case in vectors["errors"]:
        verdict = check(parse(case["at"]), case["locations"], case.get("media"),
                        margin_before_min=case.get("margin_before_min", 0),
                        margin_after_min=case.get("margin_after_min", 0))
        assert (verdict.allowed, verdict.code.value) == (False, case["code"]), case["case"]
        assert verdict.is_error and verdict.window is None


# An independent formulation (mean solar time + equation of centre, the "sunrise equation"), not the NOAA series.
def oracle_sunset(day: date, lat: float, lon: float) -> datetime:
    n = (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
         - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).days + 0.0008
    jstar = n - lon / 360.0
    m = math.radians((357.5291 + 0.98560028 * jstar) % 360)
    c = 1.9148 * math.sin(m) + 0.02 * math.sin(2 * m) + 0.0003 * math.sin(3 * m)
    lam = math.radians((math.degrees(m) + c + 180 + 102.9372) % 360)
    jtransit = 2451545.0 + jstar + 0.0053 * math.sin(m) - 0.0069 * math.sin(2 * lam)
    decl = math.asin(math.sin(lam) * math.sin(math.radians(23.44)))
    cos_w = ((math.sin(math.radians(-0.833)) - math.sin(math.radians(lat)) * math.sin(decl))
             / (math.cos(math.radians(lat)) * math.cos(decl)))
    jset = jtransit + math.degrees(math.acos(cos_w)) / 360.0
    return datetime(2000, 1, 1, 12, tzinfo=timezone.utc) + timedelta(days=jset - 2451545.0)


def test_vectors_agree_with_independent_sunset(vectors):
    """The two sunset formulas differ by up to ~2.3 min (late January); 3 min + the 1 min rounding is the bound.
    A wrong date label, UTC rollover, sign or margin would be off by 10 minutes or more."""
    by_name = {loc["name"]: loc for loc in vectors["locations"]}
    slack = timedelta(minutes=3, seconds=30)
    for week in vectors["weeks"]:
        friday = date.fromisoformat(week["friday"])
        for name, (start, end) in week["windows"].items():
            loc = by_name[name]
            pad = timedelta(minutes=loc["pad_min"])
            want_start = oracle_sunset(friday, loc["lat"], loc["lon"]) - timedelta(minutes=PRE) - pad
            want_end = oracle_sunset(friday + timedelta(days=1), loc["lat"], loc["lon"]) + timedelta(minutes=POST) + pad
            assert abs(parse(start) - want_start) <= slack, (week["friday"], name, "start")
            assert abs(parse(end) - want_end) <= slack, (week["friday"], name, "end")


def test_values_quoted_in_the_plan():
    """PLAN 7.1 and critique M02 quote these window edges: starts of 2026-11-06 (margin 30), end of 2026-11-07."""
    friday = date(2026, 11, 6)
    girona = Location("girona", 41.9794, 2.8214, "Europe/Madrid")
    cadiz = Location("cadiz", 36.5271, -6.2886, "Europe/Madrid")
    quoted = [(window_for(KYIV, friday).start, "2026-11-06T13:57:29Z"),
              (window_for(girona, friday).start, "2026-11-06T16:08:25Z"),
              (window_for(CHICAGO, friday).start, "2026-11-06T22:10:26Z"),
              (window_for(cadiz, friday).end, "2026-11-07T18:34:08Z")]
    for got, text in quoted:
        assert abs(got - parse(text)) <= timedelta(seconds=60), (got, text)


# The platform baseline that was in the code until 2026-12-27: the extremes of Spain.
FORMER_BASELINE = [Location("es-ne-cap-de-creus", 42.3188, 3.3156, "Europe/Madrid", pad_min=2),
                   Location("es-e-isla-del-aire", 39.7983, 4.2886, "Europe/Madrid", pad_min=2),
                   Location("es-nw-cabo-tourinan", 43.0489, -9.2986, "Europe/Madrid", pad_min=2),
                   Location("es-w-punta-orchilla", 27.7, -18.1617, "Atlantic/Canary", pad_min=2)]


def test_wwg_windows_are_the_same_with_the_places_file_as_with_the_former_baseline(vectors_baseline):
    """Kyiv opens and Chicago closes the WWG window in every week of the year, so the change moves no WWG post."""
    for week in range(WEEKS):
        friday = FIRST_FRIDAY + timedelta(weeks=week)
        inside = window_for(CHICAGO, friday).start
        now = check(inside, [CHICAGO, KYIV]).window
        (before,) = [w for w in union_windows(inside, [CHICAGO, KYIV, *FORMER_BASELINE]) if w.contains(inside)]
        assert (now.start, now.end) == (before.start, before.end), friday
        assert set(now.names) == {"chicago", "kyiv"}, friday


def test_a_yourhelp_post_of_a_saturday_evening_waits_for_kyiv_only(vectors_baseline):
    """2026-12-26, the day the former baseline held for three hours after Shabbat had ended in Kyiv."""
    verdicts = {at: check(parse(f"2026-12-26T{at}:00Z"), [KYIV]).code for at in ("15:08", "15:09", "19:00")}
    assert verdicts == {"15:08": Code.IN_WINDOW, "15:09": Code.OK, "19:00": Code.OK}


def test_union_candidate_fridays_match_brute_force():
    """check() picks the Fridays of each location by ITS tz; compare with every Friday of every place."""
    extra = [Location("auckland", -36.85, 174.76, "Pacific/Auckland"), Location("honolulu", 21.31, -157.86, "Pacific/Honolulu")]
    tenant = [CHICAGO, KYIV, *extra]
    windows = [window_for(p, date(2026, 10, 2) + timedelta(weeks=n)) for p in tenant for n in range(64)]
    rng = random.Random(20261105)
    instants = [datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(minutes=rng.randrange(0, 60 * 24 * 330))
                for _ in range(2500)]
    for w in windows:
        if datetime(2026, 11, 1, tzinfo=timezone.utc) < w.start < datetime(2027, 9, 15, tzinfo=timezone.utc):
            instants += [w.start + d for d in (-timedelta(minutes=1), timedelta(0))]
            instants += [w.end + d for d in (-timedelta(minutes=1), timedelta(0))]
    wrong = []
    for at in instants:
        expected = any(w.contains(at) for w in windows)
        got = check(at, tenant).code
        if (got == Code.IN_WINDOW) != expected or got.value.startswith("error"):
            wrong.append((at.isoformat(), expected, got.value))
    assert len(instants) > 3000 and not wrong, wrong[:5]


def test_windows_merge_and_name_their_locations():
    at = datetime(2026, 11, 6, 20, tzinfo=timezone.utc)
    (window,) = [w for w in union_windows(at, [CHICAGO, KYIV]) if w.contains(at)]
    assert window.start == parse("2026-11-06T13:57:00Z") and window.end == parse("2026-11-07T23:50:00Z")
    assert tuple(window.names) == ("kyiv", "chicago"), "in the order in which they open"


def test_platform_baseline_cannot_be_switched_off():
    at = parse("2026-11-06T17:00:00Z")  # Kyiv, the baseline here, is inside Shabbat; Chicago is not even close
    for locations in ([], None, [CHICAGO]):
        verdict = check(at, locations)
        assert (verdict.allowed, verdict.code) == (False, Code.IN_WINDOW), locations
    assert check(at, [CHICAGO]).resume_at == parse("2026-11-07T23:50:00Z")


def test_margins_only_widen():
    friday = date(2026, 11, 6)
    base = window_for(KYIV, friday)
    assert window_for(KYIV, friday, margin_before_min=0, margin_after_min=0) == base
    assert window_for(KYIV, friday, margin_before_min=10, margin_after_min=10) == base, "a narrower request is ignored"
    wide = window_for(KYIV, friday, margin_before_min=45, margin_after_min=100)
    assert base.start - wide.start == timedelta(minutes=15) and wide.end - base.end == timedelta(minutes=30)
    at = parse("2026-11-06T13:50:00Z")  # 7 min before the Kyiv window, inside it with a 45 min margin
    assert check(at, [KYIV]).code is Code.OK
    assert check(at, [KYIV], margin_before_min=45).code is Code.IN_WINDOW
    assert check(at, [KYIV], margin_before_min=10).code is Code.OK


@pytest.mark.parametrize("bad", [False, 0, 5, 3.5, "", "kyiv", b"", {}, {"name": "kyiv"}])
def test_locations_that_are_not_a_list_deny_with_a_location_error(bad):
    """A falsy non-list (a config that lost its places) must not read as 'no tenant places' and pass."""
    verdict = check(parse("2026-11-01T12:00:00Z"), bad)
    assert (verdict.allowed, verdict.code) == (False, Code.ERR_BAD_LOCATION)
    # review T1.1 #2: a lost tenant config must not fall back to the platform baseline alone
    assert not check(parse("2026-11-06T14:30:00Z"), bad, "video")


def test_verdict_truthiness_follows_allowed():
    """A caller who writes `if check(...):` must get False on every deny, errors included."""
    assert check(parse("2026-11-01T12:00:00Z"), [KYIV])
    assert not check(parse("2026-11-06T17:00:00Z"), [KYIV])
    assert not check(parse("2026-11-06T17:00:00"), [KYIV])


def test_huge_margin_is_an_error_not_a_silent_cut():
    """union_windows sees the last and the next Friday only, so a margin of a week would be cut back to ~6 days
    and `margin_after_min` would quietly under-apply: the module refuses it and denies."""
    at = parse("2026-11-13T10:00:00Z")  # a week after the Kyiv window of 2026-11-06 closed
    for kwargs in ({"margin_after_min": 8 * 24 * 60}, {"margin_before_min": 8 * 24 * 60}):
        verdict = check(at, [KYIV], **kwargs)
        assert (verdict.allowed, verdict.code) == (False, Code.ERR_BAD_INPUT), kwargs
    edge = shabbat.MAX_MARGIN_MIN
    assert check(at, [KYIV], margin_after_min=edge).code is not Code.ERR_BAD_INPUT
    assert check(at, [KYIV], margin_after_min=edge + 1).code is Code.ERR_BAD_INPUT
    with pytest.raises(ShabbatError) as caught:
        Location("x", 1, 1, "UTC", pad_min=edge + 1)
    assert caught.value.code is Code.ERR_BAD_INPUT
    # the widest allowed request still holds: margin + pad stay under the six days the candidate Fridays cover
    wide = Location("wide", KYIV.lat, KYIV.lon, KYIV.tz, pad_min=edge)
    assert check(parse("2026-11-09T12:00:00Z"), [wide], margin_after_min=edge).code is Code.IN_WINDOW


def test_lead_widens_but_never_narrows():
    start = window_for(KYIV, date(2026, 11, 6)).start
    at = start - timedelta(minutes=75)
    assert check(at, [KYIV], "video").code is Code.OK
    assert check(at, [KYIV], "video", lead_min=90).code is Code.SEND_DEADLINE
    assert check(start - timedelta(minutes=30), [KYIV], "video", lead_min=5).code is Code.SEND_DEADLINE
    assert check(start - timedelta(minutes=30), [KYIV], None, lead_min=45).code is Code.SEND_DEADLINE
    ok = check(at, [KYIV], "photo")
    assert ok.allowed and ok.send_deadline == start - timedelta(minutes=15)


def test_wwg_reel_of_the_plan_is_denied():
    """PLAN 10 p.4: Fri 2026-11-06 10:00 Chicago (16:00Z) video. Denied by Kyiv, as a tenant place and as the baseline."""
    at = parse("2026-11-06T16:00:00Z")
    for places in ([CHICAGO, KYIV], [CHICAGO]):
        assert check(at, places, "video").code is Code.IN_WINDOW
        assert check(at, places, None).code is Code.IN_WINDOW


def test_locations_may_be_mappings_or_objects():
    at = parse("2026-11-06T14:30:00Z")
    as_dict = {"name": "kyiv", "lat": KYIV.lat, "lon": KYIV.lon, "tz": KYIV.tz}
    as_object = SimpleNamespace(**as_dict)
    for item in (KYIV, as_dict, as_object):
        assert check(at, [item]).code is Code.IN_WINDOW


@pytest.mark.parametrize("bad", [
    dict(name="", lat=1, lon=1, tz="UTC"), dict(name="x", lat=float("nan"), lon=1, tz="UTC"),
    dict(name="x", lat=True, lon=1, tz="UTC"), dict(name="x", lat=1, lon=181, tz="UTC"),
    dict(name="x", lat=1, lon=1, tz="../etc/passwd"), dict(name="x", lat=1, lon=1, tz=None),
    dict(name="x", lat=1, lon=1, tz="UTC", pad_min=-1)])
def test_location_refuses_nonsense(bad):
    with pytest.raises(ShabbatError):
        Location(**bad)


def test_window_for_wants_a_friday():
    for not_friday in (date(2026, 11, 5), date(2026, 11, 7), datetime(2026, 11, 6, 12)):
        with pytest.raises(ShabbatError) as caught:
            window_for(KYIV, not_friday)
        assert caught.value.code is Code.ERR_BAD_INPUT


def test_a_bug_or_missing_tzdata_denies_never_allows(monkeypatch):
    at = parse("2026-11-01T12:00:00Z")  # a plain Sunday: allowed when everything works
    assert check(at, [KYIV]).allowed
    monkeypatch.setattr(shabbat, "sunset", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    verdict = check(at, [KYIV])
    assert (verdict.allowed, verdict.code) == (False, Code.ERR_INTERNAL) and "boom" in verdict.reason
    monkeypatch.setattr(shabbat, "sunset", lambda *a: None)
    assert check(at, [KYIV]).code is Code.ERR_NO_SUNSET
    monkeypatch.undo()
    monkeypatch.setattr(shabbat, "ZoneInfo", lambda key: (_ for _ in ()).throw(ZoneInfoNotFoundError(key)))
    kyiv = {"name": "kyiv", "lat": KYIV.lat, "lon": KYIV.lon, "tz": KYIV.tz}
    assert check(at, [kyiv]).code is Code.ERR_BAD_TZ, "the package without tzdata must deny"
    assert check(at, []).code is Code.ERR_NO_BASELINE, "and so must its platform baseline"
    monkeypatch.undo()
    assert check(at, [KYIV]).allowed


def test_cli_exit_codes(capsys):
    cases = [("2026-11-01T12:00:00Z", 0, "ok"), ("2026-11-06T17:00:00Z", 3, "in_window"),
             ("2026-11-06T13:30:00Z", 4, "send_deadline"), ("2026-11-06T12:00:00", 9, "error_naive_time"),
             ("not a time", 9, "error_bad_input")]
    for at, exit_code, code in cases:
        assert main(["--at", at, "--media", "video", "--preset", "chicago"]) == exit_code, at
        assert json.loads(capsys.readouterr().out)["code"] == code


def test_cli_process_never_exits_zero_on_trouble():
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    def run(*args: str) -> int:
        return subprocess.run([sys.executable, "-m", "content_factory.shabbat", *args], env=env,
                              capture_output=True).returncode
    assert run("--at", "2026-11-01T12:00:00Z") == 0
    assert run("--at", "2026-11-06T17:00:00Z") == 3
    assert run("--at", "garbage") == 9
    assert run("--media", "audio") == 2, "argparse error is not an allow"
    assert run("--no-such-flag") == 2


def test_cli_empty_at_is_an_error_not_now(capsys):
    """review T1.1 #4: `--at "$AT"` with AT unset must not silently check the current time."""
    assert main(["--at", ""]) == 9
    assert json.loads(capsys.readouterr().out)["code"] == "error_bad_input"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    done = subprocess.run([sys.executable, "-m", "content_factory.shabbat", "--at", ""], env=env, capture_output=True)
    assert done.returncode == 9 and b'"allowed": false' in done.stdout


def test_date_line_locations_are_refused_on_purpose():
    """Apia is UTC+13 at longitude -171.75: its civil Friday is the solar Thursday sunset() would compute. Without
    the tz/longitude check the 'Friday' window would sit on Saturday evening (checked by hand)."""
    apia = {"name": "apia", "lat": -13.83, "lon": -171.75, "tz": "Pacific/Apia"}
    verdict = check(parse("2026-11-01T12:00:00Z"), [apia])
    assert (verdict.allowed, verdict.code) == (False, Code.ERR_BAD_TZ)


def test_cli_without_tzdata_cannot_allow():
    """H11: a runtime that lost its tz database (closed volume, bare Python) fails at import, which is a deny."""
    code = ("import sys, zoneinfo, runpy; sys.modules['tzdata'] = None; zoneinfo.reset_tzpath(to=[]); "
            "runpy.run_module('content_factory.shabbat', run_name='__main__')")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    done = subprocess.run([sys.executable, "-c", code, "--at", "2026-11-01T12:00:00Z"], env=env, capture_output=True)
    assert done.returncode != 0 and b"error_bad_tz" not in done.stdout and b'"allowed": true' not in done.stdout
    assert b"ShabbatError" in done.stderr
