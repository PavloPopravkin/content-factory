"""Shared setup of the bot tests: a bot of two tenants, four people, a settable clock, a fake Telegram."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from content_factory import shabbat
from content_factory.bot.gateway import Gateway
from content_factory.bot.telegram_io import FakeTelegramIO
from content_factory.config import ShabbatLocation, load_tenant
from content_factory.models import BotBinding, BotMode, Member, Role
from content_factory.storage import Store

BOT = "7001"
SECRET = "s3cret-token-0123456789"
SINGLE, MULTI, VIEWER, OTHER_ONLY = 111, 222, 333, 444  # Telegram user ids (OTHER_ONLY: member of `other` only)

# Wednesday: far from Shabbat in Kyiv, Chicago and the Spain envelope.
MIDWEEK = datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc)
SATURDAY_NOON = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime = MIDWEEK) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class World:
    store: Store
    gw: Gateway
    io: FakeTelegramIO
    clock: Clock
    tenants: dict
    media_dir: Path
    path: Path

    def window(self) -> shabbat.Window:
        """The Shabbat window of the bot (its tenants and the platform baseline) that contains Saturday noon."""
        verdict = shabbat.check(SATURDAY_NOON, self.gw._locations[BOT])
        assert verdict.window is not None and verdict.window.contains(SATURDAY_NOON)
        return verdict.window

    def post(self, update: dict, *, secret: str | None = SECRET, bot: str = BOT):
        return self.gw.handle_webhook(bot, secret, json.dumps(update).encode())

    def rows(self, sql: str, *params) -> list[tuple]:
        return [tuple(r) for r in self.store.db.execute(sql, params).fetchall()]

    def dicts(self, sql: str, *params) -> list[dict]:
        return [dict(r) for r in self.store.db.execute(sql, params).fetchall()]


def build_gateway(store: Store, tenants: dict, io: FakeTelegramIO, clock: Clock, media_dir: Path) -> Gateway:
    return Gateway(store, tenants, io, secrets={"TG_SECRET_7001": SECRET, "TG_SECRET_7002": SECRET + "x"}.__getitem__,
                   media_dir=media_dir, clock=clock)


def make_world(tmp_path: Path) -> World:
    base = Path(__file__).parents[1] / "examples/tenants/demo/tenant.yaml"
    demo = load_tenant(base)
    other = load_tenant(base)
    other.slug, other.name = "other", "Other Fund"
    other.channels[0].id = "other-feed"
    other.shabbat_locations = [ShabbatLocation(name="Chicago", lat=41.8781, lon=-87.6298, tz="America/Chicago")]
    path = tmp_path / "factory.sqlite3"
    store = Store(path)
    store.db.execute("PRAGMA synchronous=OFF")  # these tests are about logic; fsync only makes them slow
    store.migrate()
    for tenant in (demo, other):
        store.register(tenant)
    for tenant, user, role, name, language in (
            ("demo", SINGLE, Role.CONTRIBUTOR, "Ivanka", "uk"), ("demo", MULTI, Role.CONTRIBUTOR, "Multi", "uk"),
            ("other", MULTI, Role.APPROVER, "Multi", "ru"), ("demo", VIEWER, Role.VIEWER, "Viewer", "en"),
            ("other", OTHER_ONLY, Role.CONTRIBUTOR, "Olek", "en")):
        store.add_member(Member(tenant_slug=tenant, tg_user_id=user, role=role, display_name=name, language=language))
    store.bind_bot(BotBinding(bot_id=BOT, token_ref="TG_TOKEN_7001", mode=BotMode.WEBHOOK,
                              tenant_slugs=["demo", "other"], secret_token_ref="TG_SECRET_7001"))
    io, clock = FakeTelegramIO(), Clock()
    tenants = {"demo": demo, "other": other}
    media_dir = tmp_path / "media"
    return World(store, build_gateway(store, tenants, io, clock, media_dir), io, clock, tenants, media_dir, path)


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    yield w
    w.store.db.close()


# --- Telegram updates ------------------------------------------------------------------------------------------

def message(update_id: int, user: int, **fields) -> dict:
    """A private-chat message. Fields: text, caption, photo (file_id), video (file_id), voice (file_id), group."""
    msg: dict = {"message_id": update_id + 5000, "from": {"id": user, "is_bot": False}, "chat": {"id": user, "type": "private"},
                 "date": 1}
    if "photo" in fields:
        msg["photo"] = [{"file_id": fields["photo"] + "-s", "file_size": 100, "width": 90, "height": 90},
                        {"file_id": fields["photo"], "file_size": 5000, "width": 1080, "height": 1350}]
    if "video" in fields:
        msg["video"] = {"file_id": fields["video"], "file_size": fields.get("size", 9000), "width": 1080, "height": 1920,
                        "duration": 12, "mime_type": "video/mp4"}
    if "voice" in fields:
        msg["voice"] = {"file_id": fields["voice"], "duration": 5, "file_size": 400}
    for key in ("text", "caption"):
        if key in fields:
            msg[key] = fields[key]
    if "group" in fields:
        msg["media_group_id"] = fields["group"]
    return {"update_id": update_id, "message": msg}


def tap(update_id: int, user: int, data: str) -> dict:
    return {"update_id": update_id, "callback_query": {
        "id": f"cbq-{update_id}", "from": {"id": user, "is_bot": False}, "data": data,
        "message": {"message_id": 1, "chat": {"id": user, "type": "private"}}}}


def nonce_of(world: World, tenant: str, batch_id: str | None = None) -> str:
    """The nonce of the button for `tenant` on the newest card."""
    sql = "SELECT nonce FROM bot_choice WHERE tenant_slug=?" + (" AND batch_id=?" if batch_id else "") + " ORDER BY rowid DESC"
    return world.rows(sql, *([tenant, batch_id] if batch_id else [tenant]))[0][0]
