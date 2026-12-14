"""A guard that speaks docs/guard-contract.md, for tests of the policy API. Every key here is invented."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
import hashlib
import json
from pathlib import Path
import secrets
from typing import Any

from fastapi.testclient import TestClient
import httpx

from content_factory.admission import link_post
from content_factory.api.policy import create_app, sign_request, sign_response
from content_factory.models import Asset, Result, Slot, State
from content_factory.storage import Store

SECRET = "k" * 40                       # CF_POLICY_HMAC_SECRET, the platform key
ORG, ORG_KEY = "org-1", "o" * 40        # Postiz organisation id and its Organization.apiKey
OTHER_ORG, OTHER_KEY = "org-2", "q" * 40
KEYS = {"POSTIZ_KEY": ORG_KEY, "OTHER_POSTIZ_KEY": OTHER_KEY}
POST = "post-1"
PHOTO = b"approved-photo-bytes"
PHOTO_SHA = hashlib.sha256(PHOTO).hexdigest()
WED = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)  # Wednesday noon UTC: far from any Shabbat window
LEASE_S = 60


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def rows(store, sql, *params):
    return [dict(r) for r in store.db.execute(sql, params)]


def js_date(at: datetime) -> str:
    """What `Date.toISOString()` gives in the fork."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


@dataclass
class World:
    store: Store
    tenant: Any
    slot: Slot
    asset: Asset
    clock: Clock                 # the decision clock
    wire: Clock                  # the transport clock
    tmp_path: Path
    tenants: list = field(default_factory=list)

    @cached_property
    def client(self) -> TestClient:
        return self.app_client()

    def app_client(self, **options) -> TestClient:
        settings = dict(db_path=self.store.path, tenants=self.tenants or [self.tenant], secret=SECRET, clock=self.clock,
                        transport_clock=self.wire, keys=KEYS, lease_seconds=LEASE_S)
        return TestClient(create_app(**{**settings, **options}))

    # --- transport -----------------------------------------------------------------------------------------------
    def call(self, path: str, body: Any = None, *, raw: bytes | None = None, key_id: str = ORG, key: str = ORG_KEY,
             nonce: str | None = None, timestamp: int | None = None, drop: tuple[str, ...] = (),
             sign_path: str | None = None, client: TestClient | None = None) -> httpx.Response:
        content = raw if raw is not None else json.dumps(body).encode()
        nonce = nonce or secrets.token_hex(16)
        stamp = int(self.wire().timestamp()) if timestamp is None else timestamp
        headers = {"X-CF-Key-Id": key_id, "X-CF-Timestamp": str(stamp), "X-CF-Nonce": nonce,
                   "X-CF-Signature": sign_request(key, timestamp=stamp, nonce=nonce, method="POST",
                                                  path=sign_path or path, body=content)}
        for name in drop:
            del headers[name]
        response = (client or self.client).post(path, content=content, headers=headers)
        response.nonce, response.key = nonce, key
        return response

    def signed(self, response: httpx.Response) -> httpx.Response:
        """Every answer to an authentic call carries a valid signature by the caller's key over its nonce."""
        expected = sign_response(response.key, nonce=response.nonce, status=response.status_code, body=response.content)
        assert response.headers["X-CF-Response-Signature"] == expected
        return response

    # --- phase: reserve ------------------------------------------------------------------------------------------
    def reserve_body(self, *, method: str = "post", text: Any = "Hello", media: list | None = None,
                     settings: Any = None, publish_date: Any = None, integration_id: str | None = "integ-1",
                     facts: dict | None = None, no_post: bool = False, org: str | None = ORG, flags=(),
                     payload: Any = None, provider: str = "instagram") -> dict:
        media = [{"type": "image", "path": "/uploads/p.jpg"}] if media is None else media
        settings = {"__type": "instagram", "post_type": "post"} if settings is None else settings
        date = publish_date if isinstance(publish_date, str) else js_date(publish_date or self.slot.at)
        post = {"id": POST, "organizationId": ORG, "publishDate": date, "intervalInDays": None, "state": "QUEUE",
                "creationMethod": "API", "deletedAt": None, **(facts or {})}
        if payload is None:
            if method in ("post", "postPending"):
                payload = {"internalId": "c-1", "posts": [{"id": "v-1", "message": text, "settings": settings,
                                                           "media": media}]}
            elif method == "finalizePost":
                payload = {"pendingDigest": "0" * 64}
            else:
                payload = {"argsDigest": "0" * 64}
        return {"phase": "reserve", "org": org,
                "integration": {"id": integration_id, "providerIdentifier": provider, "internalId": "c-1"},
                "post": None if no_post else post, "method": method, "payload": payload,
                "temporal": {"workflowId": f"post_{POST}", "runId": "run-1", "activityId": "1", "attempt": 1},
                "guard_flags": list(flags)}

    def reserve(self, *, key_id: str = ORG, key: str = ORG_KEY, **changes) -> httpx.Response:
        response = self.signed(self.call("/policy/admit", self.reserve_body(**changes), key_id=key_id, key=key))
        assert response.json()["allow"] is (response.status_code == 200)
        assert response.json()["verdict"] == ("allow" if response.status_code == 200 else "deny")
        return response

    def reserved(self, **changes) -> str:
        response = self.reserve(**changes)
        assert response.status_code == 200, response.text
        return response.json()["attempt_id"]

    def reasons(self, **changes) -> list[str]:
        response = self.reserve(**changes)
        assert response.status_code == 403, response.text
        return response.json()["reasons"]

    # --- phase: step ---------------------------------------------------------------------------------------------
    def step(self, attempt_id: str, seq: int, *, prev: str | None = None, method: str = "POST",
             host: str = "graph.facebook.com", path: str = "/v21.0/1/media", key_id: str = ORG,
             key: str = ORG_KEY) -> httpx.Response:
        body = {"phase": "step", "attempt_id": attempt_id, "seq": seq,
                "request": {"method": method, "host": host, "path": path}, "prev_outcome": prev}
        response = self.signed(self.call("/policy/admit", body, key_id=key_id, key=key))
        assert response.json()["allow"] is (response.status_code == 200)
        return response

    def step_reasons(self, attempt_id: str, seq: int, **kwargs) -> list[str]:
        response = self.step(attempt_id, seq, **kwargs)
        assert response.status_code == 403, response.text
        return response.json()["reasons"]

    # --- report --------------------------------------------------------------------------------------------------
    def report_body(self, attempt_id: str, steps: list[dict], *, result: str = "ok", error_class: str | None = None,
                    release: dict | None = None, releases: list | None = None,
                    continuation: str | None = None) -> dict:
        full = [{"method": "POST", "host": "graph.facebook.com", "path": "/v21.0/1/media", **s} for s in steps]
        return {"attempt_id": attempt_id, "steps": full, "result": result,
                "error_class": error_class if result == "error" else None,
                "error_message": "boom" if result == "error" else None,
                "release": release, "releases": releases if releases is not None else ([release] if release else []),
                "continuation": continuation}

    def report(self, attempt_id: str, steps: list[dict], *, key_id: str = ORG, key: str = ORG_KEY,
               **kwargs) -> httpx.Response:
        return self.signed(self.call("/policy/report", self.report_body(attempt_id, steps, **kwargs),
                                     key_id=key_id, key=key))

    # --- the journal ---------------------------------------------------------------------------------------------
    def attempts(self) -> list[tuple[str, str]]:
        return [(r["step"], r["state"]) for r in rows(
            self.store, "SELECT step,state FROM guard_attempt ORDER BY created_at,rowid")]

    def events(self) -> list[dict]:
        return [{**r, "reasons": json.loads(r["reasons"])} for r in rows(self.store, "SELECT * FROM guard_event ORDER BY ts,rowid")]


def build_world(store, tenant, tmp_path, *, now=WED, channel_type="ig", kind="post", settings=None, delivery=True,
                media=True, media_kind="photo", linked=True) -> World:
    tenant.postiz_org_id, tenant.postiz_api_key_ref = ORG, "POSTIZ_KEY"
    channel = tenant.channels[0]
    channel.type, channel.publisher, channel.external_id = channel_type, "postiz", "integ-1"
    channel.secret_ref, channel.settings = "POSTIZ_KEY", settings or {}
    store.register(tenant)
    photo = tmp_path / "p.jpg"
    photo.write_bytes(PHOTO)
    asset = Asset(tenant_slug=tenant.slug, source=str(photo), kind=media_kind)
    if media:
        store.add_asset(asset)
    slot = Slot(tenant_slug=tenant.slug, at=now - timedelta(minutes=5), kind=kind, channel_ids=[channel.id],
                caption="Hello", media_ids=[asset.id] if media else [])
    store.add_slot(slot)
    if linked:
        link_post(store, tenant.slug, slot.id, channel.id, POST, ["/uploads/p.jpg"] if media else [])
    if delivery:
        started = store.begin_delivery(slot, channel.id, at=now)
        store.checkpoint(started, Result(state=State.SUBMITTING, external_ids={"post_id": POST, "stage": "promoting"}))
    return World(store, tenant, slot, asset, Clock(now), Clock(now), tmp_path)


def second_tenant(store, tenant, slug="other", org=OTHER_ORG):
    other = tenant.model_copy(deep=True)
    other.slug, other.postiz_org_id, other.postiz_api_key_ref = slug, org, "OTHER_POSTIZ_KEY"
    other.channels[0].id, other.channels[0].external_id, other.channels[0].secret_ref = (
        f"{slug}-feed", "integ-2", "OTHER_POSTIZ_KEY")
    store.register(other)
    return other
