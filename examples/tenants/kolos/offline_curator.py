#!/usr/bin/env python3
"""Offline curator of the `kolos` example tenant: no login, no key, no network, no model.

It runs through the SAME runner, bwrap jail and contract v2 as a real curator (`claude -p`), so a clean install can
prove the whole chain without anybody's account. It reads the staged batch exactly as a real curator does
(`$CF_INPUT_DIR/input.json`) and prints ONE contract-v2 object on stdout:

* kind `post` with the first photo of the batch that no planned slot holds yet;
* channel `cft-telegram` (else the first channel that takes posts);
* the first free working day after today: inside the tenant's hours, outside the Shabbat windows of
  `input.json` with a margin, clear of planned slots (min gap, daily and per-channel caps); Friday and Saturday
  are skipped, because the tenant's own blackout rules are not shown to a curator;
* the caption is a claim placeholder and nothing typed: a tenant with a claim catalogue accepts prose of ASCII
  letters only (curator/compose.py), so Ukrainian words reach the post through the rendering of the claim `hours`
  in claims.yaml, never through this script;
* `visual`, when the tenant has visual rules: `unsure` for every rule, because this curator never looks at pixels.

Same `input.json`, same output: no clock, no randomness, no environment but `CF_INPUT_DIR`.
An empty `slots` list means "this batch cannot make an admissible slot". Exit code 2 with a reason on stderr means
the tenant is not set up for this curator (no `hours` claim in the catalogue, unreadable input).

Standard library only: it is staged into the jail by `input_files` and run by the jail's own python.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CLAIM_REF = "hours"
PREFERRED_CHANNEL = "cft-telegram"
CAPTION = "\U0001F956 {{claim:%s}}" % CLAIM_REF  # baguette + the placeholder; the factory writes the words
PREFERRED_MINUTE = 10 * 60  # 10:00 local, clamped into the tenant's hours
SEARCH_DAYS = 14
SHABBAT_MARGIN = timedelta(hours=1)
SKIPPED_WEEKDAYS = (4, 5)  # Friday, Saturday (datetime.weekday())


class Misconfigured(Exception):
    """The tenant is not set up for this curator: a loud failure, not an empty answer."""


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _minute(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def _working_minute(hours: list[str]) -> int:
    start, end = _minute(hours[0]), _minute(hours[1])
    if start < end:
        return min(max(PREFERRED_MINUTE, start), end - 1)
    return start  # a window across midnight always contains its opening minute


def _channel(doc: dict) -> str | None:
    takes_posts = [c["id"] for c in doc["tenant"]["channels"] if "post" in c["capabilities"]]
    return PREFERRED_CHANNEL if PREFERRED_CHANNEL in takes_posts else (takes_posts[0] if takes_posts else None)


def _photo(doc: dict) -> str | None:
    held = {m for slot in doc["planned"] for m in slot["media"]}
    return next((a["id"] for a in doc["assets"] if a["kind"] == "photo" and a["id"] not in held), None)


def _free(at: datetime, doc: dict, channel_id: str, zone: ZoneInfo) -> bool:
    for window in doc["blocked"]:
        if _time(window["start"]) - SHABBAT_MARGIN <= at < _time(window["end"]) + SHABBAT_MARGIN:
            return False
    schedule = doc["tenant"]["schedule"]
    gap = timedelta(minutes=schedule["min_gap_minutes"])
    day = at.astimezone(zone).date()
    same_day = [s for s in doc["planned"] if _time(s["at"]).astimezone(zone).date() == day]
    if any(abs(_time(s["at"]) - at) < gap for s in doc["planned"]):
        return False
    if sum(s["kind"] == "post" for s in same_day) >= schedule["daily_caps"].get("post", 0):
        return False
    cap = schedule["per_channel_caps"].get(channel_id)
    return cap is None or sum(channel_id in s["channels"] for s in same_day) < cap


def _day(doc: dict, channel_id: str) -> datetime | None:
    tenant = doc["tenant"]
    try:
        zone = ZoneInfo(tenant["timezone"])
    except ZoneInfoNotFoundError as exc:
        raise Misconfigured(f"time zone {tenant['timezone']!r} is unknown in this jail (tzdata missing?)") from exc
    minute = _working_minute(tenant["schedule"]["hours"])
    now = _time(doc["now"])
    today = now.astimezone(zone).date()
    for number in range(1, SEARCH_DAYS + 1):
        day = today + timedelta(days=number)
        if day.weekday() in SKIPPED_WEEKDAYS:
            continue
        at = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=zone)
        if _free(at, doc, channel_id, zone):
            return at
    return None


def propose(doc: dict) -> list[dict]:
    if doc.get("version") != 2:
        raise Misconfigured(f"input.json version {doc.get('version')!r}, this curator reads version 2")
    facts = doc.get("facts")
    if not facts or CLAIM_REF not in {c["ref"] for c in facts["claims"]}:
        raise Misconfigured(f"the claim catalogue of this tenant has no active `{CLAIM_REF}` claim")
    if doc["blocked"] is None:  # the runner could not compute the Shabbat windows: plan nothing
        return []
    channel_id, photo = _channel(doc), _photo(doc)
    if channel_id is None or photo is None:
        return []
    at = _day(doc, channel_id)
    if at is None:
        return []
    slot = {"kind": "post", "at": at.isoformat(), "channels": [channel_id], "caption": CAPTION,
            "claims": [CLAIM_REF], "media": [photo],
            "rationale": "Offline curator: first photo of the batch, first free working day, caption from the claim."}
    if facts["visual_rules"]:
        slot["visual"] = {photo: {rule: "unsure" for rule in sorted(facts["visual_rules"])}}
    return [slot]


def main() -> int:
    try:
        path = Path(os.environ.get("CF_INPUT_DIR", "input")) / "input.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        slots = propose(doc)
    except (OSError, ValueError, KeyError, TypeError, Misconfigured) as exc:
        print(f"offline curator: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(json.dumps({"version": 2, "slots": slots}, ensure_ascii=False, sort_keys=True)
                            .encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
