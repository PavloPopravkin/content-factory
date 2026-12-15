from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import (AwareDatetime, BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, field_validator,
                      model_serializer, model_validator)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Kind(StrEnum):
    POST = "post"
    REEL = "reel"
    STORY = "story"


class State(StrEnum):
    SUBMITTING = "submitting"
    ACCEPTED = "accepted"
    PUBLISHED = "published"
    FAILED = "failed"
    UNKNOWN = "unknown"
    DEFERRED = "deferred"


class TenantKind(StrEnum):
    MINISTRY = "ministry"
    CHARITY = "charity"
    COMMERCE = "commerce"


class ApprovalMode(StrEnum):
    NONE = "none"
    REQUIRED = "required"
    REQUIRED_FOR = "required_for"


class Role(StrEnum):
    CONTRIBUTOR = "contributor"
    APPROVER = "approver"
    ADMIN = "admin"
    VIEWER = "viewer"


class BotMode(StrEnum):
    STEWARD = "steward"
    WEBHOOK = "webhook"


class ActivePublisher(StrEnum):
    """Exactly one of these owns a channel at any time; the factory sends only when it is FACTORY."""
    FACTORY = "factory"
    LEGACY_YOURHELP = "legacy_yourhelp"
    LEGACY_AUTOPOST = "legacy_autopost"


class AssetOrigin(StrEnum):
    """Where a library asset came from (PLAN-PLATFORM 4, `Asset.source`). `Asset.source` itself stays the path or URL."""
    BOT = "bot"
    IMPORT = "import"
    ARCHIVE = "archive"
    HISTORY = "history"


class IngressKind(StrEnum):
    MEDIA = "media"
    TEXT = "text"
    VOICE = "voice"
    CALLBACK = "callback"


class AttemptStep(StrEnum):
    SEND = "send"
    COMMENT = "comment"
    FINALIZE = "finalize"


class AttemptState(StrEnum):
    RESERVED = "reserved"
    SENT = "sent"
    UNKNOWN = "unknown"
    DENIED = "denied"
    DONE = "done"


# Secrets are referenced by environment/vault name; the database and YAML never hold the value.
SECRET_REF = r"^[A-Z_][A-Z0-9_]*$"


def new_id() -> str:
    return str(uuid4())


class Asset(Model):
    id: str = Field(default_factory=new_id)
    tenant_slug: str
    source: str
    kind: str = Field(pattern=r"^(photo|video|voice)$")
    sha256: str | None = None
    size: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    duration: float | None = Field(default=None, gt=0)
    # Library fields (PLAN-PLATFORM 4). None = added before the library existed (CLI `slot add`).
    origin: AssetOrigin | None = None
    captured_at: AwareDatetime | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    transcript: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.transcript is None:
            data.pop("transcript", None)
        return data


class Slot(Model):
    id: str = Field(default_factory=new_id)
    tenant_slug: str
    at: AwareDatetime
    kind: Kind
    channel_ids: list[str] = Field(min_length=1)
    caption: str = ""
    media_ids: list[str] = Field(default_factory=list)
    version: int = Field(default=1, ge=1)
    approved_version: int | None = Field(default=None, ge=1)
    cancelled: bool = False
    approved_hash: str | None = None
    missed: bool = False

    @model_validator(mode="after")
    def unique_references(self) -> "Slot":
        if self.approved_version is not None and self.approved_version > self.version:
            raise ValueError("approved_version cannot exceed version")
        if len(set(self.channel_ids)) != len(self.channel_ids):
            raise ValueError("channel_ids must be unique")
        if len(set(self.media_ids)) != len(self.media_ids):
            raise ValueError("media_ids must be unique")
        return self


# Factory delivery keys start with a tenant slug, which cannot contain '!'.
IMPORTED_DELIVERY_PREFIX = "!legacy:"


def is_imported_delivery_key(key: str) -> bool:
    return key.startswith(IMPORTED_DELIVERY_PREFIX)


def imported_delivery_key(tenant_slug: str, slot_id: str, channel_id: str) -> str:
    """The one key format the legacy importer writes; scripts/shadow_yh_verify.py checks deliveries against it."""
    return f"{IMPORTED_DELIVERY_PREFIX}{tenant_slug}:{slot_id}:{channel_id}"


class Delivery(Model):
    id: str = Field(default_factory=new_id)
    tenant_slug: str
    slot_id: str
    channel_id: str
    delivery_key: str
    state: State = State.SUBMITTING
    attempts: int = 1
    external_ids: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: AwareDatetime | None = None
    next_attempt_at: AwareDatetime | None = None


class Part(Model):
    id: str = Field(default_factory=new_id)
    tenant_slug: str
    delivery_id: str
    kind: str
    external_id: str
    url: str | None = None


class Result(Model):
    state: State
    external_ids: dict[str, Any] = Field(default_factory=dict)
    parts: list[Part] = Field(default_factory=list)
    error: str | None = None


class Member(Model):
    id: str = Field(default_factory=new_id)
    tenant_slug: str
    tg_user_id: int = Field(gt=0)
    role: Role
    display_name: str = Field(min_length=1)
    language: str = Field(pattern=r"^[a-z]{2,3}$")

    @field_validator("display_name")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("display_name must not be blank")
        return value


class BotBinding(Model):
    """A bot is a platform resource; tenancy is the set of tenants it serves (table bot_binding_tenant)."""
    bot_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    token_ref: str = Field(pattern=SECRET_REF)
    mode: BotMode
    tenant_slugs: list[str] = Field(min_length=1)
    secret_token_ref: str | None = Field(default=None, pattern=SECRET_REF)

    @model_validator(mode="after")
    def consistent(self) -> "BotBinding":
        if len(set(self.tenant_slugs)) != len(self.tenant_slugs):
            raise ValueError("tenant_slugs must be unique")
        if self.mode == BotMode.WEBHOOK and self.secret_token_ref is None:
            raise ValueError("webhook bot requires secret_token_ref")
        if self.mode == BotMode.STEWARD and self.secret_token_ref is not None:
            raise ValueError("steward bot receives no webhook of ours and must not carry secret_token_ref")
        if self.secret_token_ref == self.token_ref:
            raise ValueError("secret_token_ref must differ from token_ref")
        return self


class IngressUpdate(Model):
    """Raw Telegram update persisted before ACK. The tenant is unknown until the batch tenant is chosen."""
    bot_id: str
    update_id: int
    tenant_slug: str | None = None
    tg_user_id: int
    message_id: int | None = None
    media_group_id: str | None = None
    kind: IngressKind
    raw_ref: str = Field(min_length=1)
    batch_id: str | None = None
    ts: AwareDatetime


class Attempt(Model):
    """One-shot reservation of a Postiz mutation; see migrations/003_platform.sql for the invariants."""
    tenant_slug: str
    slot_id: str
    channel_id: str
    attempt_id: str = Field(default_factory=new_id, min_length=1)
    postiz_post_id: str = Field(min_length=1)
    step: AttemptStep
    state: AttemptState = AttemptState.RESERVED
    created_at: AwareDatetime
    updated_at: AwareDatetime
