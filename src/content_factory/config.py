from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re

from pydantic import Field, field_validator, model_validator
import yaml

from .models import ActivePublisher, ApprovalMode, Kind, Model, SECRET_REF, TenantKind


class Languages(Model):
    content: list[str] = Field(min_length=1)
    ops: str
    contributors: list[str] = Field(min_length=1)


class Brand(Model):
    logo: str
    font: str
    subtitle_style: str


class WeeklyBlackout(Model):
    type: Literal["weekly"]
    from_: str = Field(alias="from")
    to: str

    @field_validator("from_", "to")
    @classmethod
    def valid_boundary(cls, value: str) -> str:
        if not re.fullmatch(r"(mon|tue|wed|thu|fri|sat|sun) ([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("expected weekday HH:MM, e.g. fri 15:00")
        return value

    @model_validator(mode="after")
    def nonempty(self) -> "WeeklyBlackout":
        if self.from_ == self.to:
            raise ValueError("weekly blackout boundaries must differ")
        return self


class SunsetShabbat(Model):
    type: Literal["sunset_shabbat"]
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    margin_before_min: int = Field(ge=0)
    margin_after_min: int = Field(ge=0)


Blackout = Annotated[WeeklyBlackout | SunsetShabbat, Field(discriminator="type")]


class ShabbatLocation(Model):
    """A place whose Shabbat the tenant's content must not cross; the window is the union over all places."""
    name: str = Field(min_length=1)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    tz: str

    @field_validator("tz")
    @classmethod
    def valid_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {value}") from exc
        return value


class Schedule(Model):
    daily_caps: dict[Kind, int]
    min_gap_minutes: int = Field(ge=0)
    # Daily cap per channel id (tenant-local day); channels without an entry are limited only by daily_caps.
    per_channel_caps: dict[str, int] = Field(default_factory=dict)
    max_lateness_minutes: int = Field(default=180, ge=0)
    hours: tuple[str, str]
    blackout: list[Blackout] = Field(default_factory=list)

    @field_validator("daily_caps")
    @classmethod
    def valid_caps(cls, value: dict[Kind, int]) -> dict[Kind, int]:
        if set(value) != set(Kind) or any(v < 0 for v in value.values()):
            raise ValueError("daily_caps needs nonnegative post, reel and story limits")
        return value

    @field_validator("per_channel_caps")
    @classmethod
    def valid_channel_caps(cls, value: dict[str, int]) -> dict[str, int]:
        if any(v < 0 for v in value.values()):
            raise ValueError("per_channel_caps must be nonnegative")
        return value

    @field_validator("hours")
    @classmethod
    def valid_hours(cls, value: tuple[str, str]) -> tuple[str, str]:
        if any(not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d|24:00", x) for x in value):
            raise ValueError("hours must be [HH:MM, HH:MM], end may be 24:00")
        if value[0] == "24:00" or value[0] == value[1]:
            raise ValueError("hours must define a nonempty interval; use 00:00, 24:00 for all day")
        return value


class Approval(Model):
    mode: Literal["auto", "manual"]
    require_for_kinds: list[Kind] = Field(default_factory=list)


class Channel(Model):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    type: Literal["fb_page", "ig", "tg_channel", "yt", "tiktok", "linkedin", "gmb"]
    publisher: Literal["meta", "telegram", "postiz", "dry"]
    external_id: str = Field(min_length=1)
    secret_ref: str = Field(pattern=SECRET_REF)
    voice: str | None = None
    capabilities: list[Literal["post", "carousel", "reel", "story"]] = Field(min_length=1)
    # Who publishes this channel at first registration. Afterwards the database is authoritative and only
    # Store.set_active_publisher changes it, so re-reading this file can never undo a cutover. No default:
    # a legacy-owned channel registered as "factory" would be published twice.
    active_publisher: ActivePublisher
    # Provider-specific DTO values (YouTube/TikTok etc.) pass through to Postiz.
    settings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def compatible_publisher(self) -> "Channel":
        if self.publisher == "telegram" and self.type != "tg_channel":
            raise ValueError("telegram publisher requires tg_channel")
        if self.publisher == "meta" and self.type not in ("fb_page", "ig"):
            raise ValueError("meta publisher requires fb_page or ig")
        return self


class Tenant(Model):
    schema_version: Literal[1]
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1)
    kind: TenantKind
    timezone: str
    # Shabbat is a platform property: a tenant cannot run without at least one place to compute it from.
    shabbat_locations: list[ShabbatLocation]
    languages: Languages
    brand: Brand
    policy_file: str
    schedule: Schedule
    approval: Approval
    channels: list[Channel] = Field(min_length=1)
    facts_ref: str | None = Field(default=None, min_length=1)
    facts_version: str | None = Field(default=None, min_length=1)
    postiz_org_id: str | None = Field(default=None, min_length=1)
    postiz_api_key_ref: str | None = Field(default=None, pattern=SECRET_REF)

    @field_validator("shabbat_locations")
    @classmethod
    def locations_required(cls, value: list[ShabbatLocation]) -> list[ShabbatLocation]:
        if not value:
            raise ValueError("shabbat_locations needs at least one location: the Shabbat window cannot be computed without it")
        if len({loc.name.casefold() for loc in value}) != len(value):
            raise ValueError("shabbat_locations names must be unique")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {value}") from exc
        return value

    @model_validator(mode="after")
    def unique_channels(self) -> "Tenant":
        if len({c.id for c in self.channels}) != len(self.channels):
            raise ValueError("channel ids must be unique")
        return self

    @model_validator(mode="after")
    def caps_reference_channels(self) -> "Tenant":
        unknown = set(self.schedule.per_channel_caps) - {c.id for c in self.channels}
        if unknown:
            raise ValueError(f"per_channel_caps references unknown channels: {sorted(unknown)}")
        return self

    @model_validator(mode="after")
    def kind_rules(self) -> "Tenant":
        if (self.facts_ref is None) != (self.facts_version is None):
            raise ValueError("facts_ref and facts_version go together")
        if (self.postiz_org_id is None) != (self.postiz_api_key_ref is None):
            raise ValueError("postiz_org_id and postiz_api_key_ref go together")
        # One Postiz organisation per tenant (PLAN section 4 rule 3). The publisher reads only channel.secret_ref,
        # so it must be the tenant's own organisation key: any other secret could publish into another tenant's org.
        postiz = [c.id for c in self.channels if c.publisher == "postiz"]
        if postiz and self.postiz_org_id is None:
            raise ValueError(f"postiz channels {postiz} require postiz_org_id and postiz_api_key_ref")
        foreign = [c.id for c in self.channels if c.publisher == "postiz" and c.secret_ref != self.postiz_api_key_ref]
        if foreign:
            raise ValueError(f"postiz channels {foreign} must use secret_ref {self.postiz_api_key_ref} "
                             "(the tenant's organisation key)")
        if self.kind == TenantKind.COMMERCE:
            # A paying client's brand claims are published only after its owner approved every post.
            if self.approval_mode != ApprovalMode.REQUIRED:
                raise ValueError("commerce tenants require approval.mode=manual (approval for every post)")
            if self.facts_ref is None:
                raise ValueError("commerce tenants require facts_ref and facts_version")
        return self

    @property
    def approval_mode(self) -> ApprovalMode:
        """The plan's none | required | required_for, derived from `approval` so there is one source of truth."""
        if self.approval.mode == "manual":
            return ApprovalMode.REQUIRED
        return ApprovalMode.REQUIRED_FOR if self.approval.require_for_kinds else ApprovalMode.NONE

    def channel(self, channel_id: str) -> Channel:
        for channel in self.channels:
            if channel.id == channel_id:
                return channel
        raise ValueError(f"unknown channel {channel_id!r} for tenant {self.slug}")


def load_tenant(path: str | Path) -> Tenant:
    path = Path(path)
    if path.is_dir():
        path /= "tenant.yaml"
    try:
        tenant = Tenant.model_validate(yaml.safe_load(path.read_text()))
        directory = path.resolve().parent
        policy = (directory / tenant.policy_file).resolve()
        if not policy.is_relative_to(directory) or policy.suffix.lower() != ".md":
            raise ValueError("policy_file must be a markdown file inside the tenant directory")
        if not policy.is_file() or not policy.read_text().strip():
            raise ValueError(f"policy_file is missing or empty: {tenant.policy_file}")
        return tenant
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid tenant config {path}: {exc}") from exc
