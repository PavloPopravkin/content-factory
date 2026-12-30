from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import shabbat
from .config import SunsetShabbat, Tenant, WeeklyBlackout
from .models import Asset, Kind, Slot
from .solar import sunset

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _weekly_minute(value: str) -> int:
    day, hm = value.split()
    h, m = map(int, hm.split(":"))
    return DAYS.index(day) * 1440 + h * 60 + m


def blackout_violations(at: datetime, tenant: Tenant) -> list[str]:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("admission requires an aware datetime")
    local = at.astimezone(ZoneInfo(tenant.timezone))
    utc = at.astimezone(timezone.utc)
    for rule in tenant.schedule.blackout:
        if isinstance(rule, WeeklyBlackout):
            minute = local.weekday() * 1440 + local.hour * 60 + local.minute
            start, end = _weekly_minute(rule.from_), _weekly_minute(rule.to)
            if (start <= minute < end if start < end else minute >= start or minute < end):
                return ["blackout: weekly"]
        elif isinstance(rule, SunsetShabbat):
            # Include adjacent weeks for margins that cross a civil date boundary.
            friday = local.date() - timedelta(days=(local.weekday() - 4) % 7)
            for offset in (-7, 0, 7):
                day = friday + timedelta(days=offset)
                start = sunset(day, rule.lat, rule.lon)
                end = sunset(day + timedelta(days=1), rule.lat, rule.lon)
                # Fail closed where a sunset is undefined (polar night/day).
                if start is None or end is None:
                    return ["blackout: sunset unavailable at configured coordinates"]
                if (start - timedelta(minutes=rule.margin_before_min) <= utc
                        < end + timedelta(minutes=rule.margin_after_min)):
                    return ["blackout: sunset_shabbat"]
    return []


def shabbat_violations(at: datetime, tenant: Tenant, step: str, media: Sequence[Asset]) -> list[str]:
    """The platform Shabbat window for one request that publishes, as stable codes (`Verdict.reasons`); [] = allowed.

    This is not a tenant rule: no tenant config narrows it, and an unreadable window denies. The send lead covers a
    transfer that may end after the window opens, so it applies to the reservation of `send` AND to every step of it
    (a later album item uploads again). `finalize` publishes what an earlier send uploaded: only the window holds it.
    Every gate before a publishing request asks this one function: the scheduler's send, read and mirror gates and
    the Postiz guard. The caller takes `at` from its clock as the LAST step of its gate, after every database read,
    hash and history load: a slow read must not carry an allow across the opening of the window."""
    lead = None if step != "send" or not media else "video" if any(a.kind == "video" for a in media) else "photo"
    return shabbat.check(at, tenant.shabbat_locations, lead).reasons


def admit(slot: Slot, tenant: Tenant, existing: list[Slot], *,
          channel_attempts: list[tuple[str, str, datetime]] | None = None) -> list[str]:
    """Return [] on admission, otherwise stable human-readable policy violations.

    channel_attempts, when given, is (slot_id, channel_id, attempted_at) per real delivery (Store.channel_attempts).
    Sending passes it so channel caps and gaps use actual delivery times. Planning leaves it None and
    counts every other slot against each channel it targets."""
    if slot.tenant_slug != tenant.slug:
        return ["tenant mismatch"]
    violations = []
    if slot.missed:
        violations.append("slot missed")
    if slot.cancelled:
        violations.append("slot cancelled")
    local = slot.at.astimezone(ZoneInfo(tenant.timezone))
    others = [s for s in existing if s.tenant_slug == tenant.slug and s.id != slot.id and not s.cancelled]
    daily = sum(s.kind == slot.kind and s.at.astimezone(ZoneInfo(tenant.timezone)).date() == local.date()
                for s in others)
    if daily >= tenant.schedule.daily_caps[slot.kind]:
        violations.append(f"daily cap: {slot.kind}")
    used = ([(channel, s.at) for s in others for channel in s.channel_ids] if channel_attempts is None else
            [(channel, at) for slot_id, channel, at in channel_attempts if slot_id != slot.id])
    gap_times = [s.at for s in others]
    if channel_attempts is not None:
        gap_times.extend(at for _, at in used)
    # Gaps are elapsed time, not wall-clock subtraction across DST folds.
    if any(
        abs((at.astimezone(timezone.utc) - slot.at.astimezone(timezone.utc)).total_seconds())
        < tenant.schedule.min_gap_minutes * 60 for at in gap_times
    ):
        violations.append("minimum gap between posts")
    minute = local.hour * 60 + local.minute
    start, end = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in tenant.schedule.hours)
    if not (start <= minute < end if start < end else minute >= start or minute < end):
        violations.append("outside working hours")
    violations.extend(blackout_violations(slot.at, tenant))
    for channel_id in slot.channel_ids:
        cap = tenant.schedule.per_channel_caps.get(channel_id)
        if cap is not None and sum(channel == channel_id and at.astimezone(ZoneInfo(tenant.timezone)).date()
                                   == local.date() for channel, at in used) >= cap:
            violations.append(f"daily cap: channel {channel_id}")
        try:
            channel = tenant.channel(channel_id)
            several = len(slot.for_channel(channel_id).media_ids) > 1
            capability = "carousel" if slot.kind == Kind.POST and several else slot.kind.value
            if capability not in channel.capabilities:
                violations.append(f"channel {channel_id} lacks capability {capability}")
        except ValueError:
            violations.append(f"unknown channel {channel_id}")
    if ((tenant.approval.mode == "manual" or slot.kind in tenant.approval.require_for_kinds)
            and slot.approved_version != slot.version):
        violations.append("approval required for current version")
    return violations
