"""Local stand for the admin pages: a throwaway database filled with invented data, and the app on 127.0.0.1.

    PYTHONPATH=src .venv/bin/python scripts/admin_devstand.py --db .cf/devstand.sqlite3 --port 8765
    PYTHONPATH=src .venv/bin/python scripts/admin_devstand.py --db .cf/devstand.sqlite3 --seed-only

Sign in the way Postiz does: POST /cf/sso with an HS256 token signed by the secret printed at start. Users:
u-admin-a (admin), u-approver-a (approver), u-viewer-a (viewer) in org-a; u-root is a platform administrator.
Everything here is fixture data: no network, no Postiz, no Telegram. Never point it at a real database (--fresh deletes it).
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from content_factory.admin.app import create_app  # noqa: E402
from content_factory.admin.auth import AuthSettings, link_postiz_user  # noqa: E402
from content_factory.bot.dbutil import stamp  # noqa: E402
from content_factory.config import load_tenant  # noqa: E402
from content_factory.models import (Asset, AssetOrigin, BotBinding, BotMode, Kind, Member, Result, Role, Slot,  # noqa: E402
                                    State, new_id)
from content_factory.storage import Store, Via, utc_text  # noqa: E402

SECRET = "dev-secret-0123456789-0123456789-0123456789"
DEMO = ROOT / "examples/tenants/demo"
os.environ.setdefault("CF_PLATFORM_PLACES", str(ROOT / "examples/platform/places.json"))  # a stand needs no installation
TZ = ZoneInfo("Europe/Kyiv")


def at(now: datetime, day: int, hour: int, minute: int = 0) -> datetime:
    """`day` counts from this week's Monday, the time is Kyiv local."""
    monday = (now.astimezone(TZ) - timedelta(days=now.astimezone(TZ).weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return (monday + timedelta(days=day, hours=hour, minutes=minute)).astimezone(timezone.utc)


def tenant_config(slug: str, name: str, org: str, key: str):
    config = load_tenant(DEMO)
    config.slug, config.name = slug, name
    config.postiz_org_id, config.postiz_api_key_ref = org, key
    config.schedule.blackout = []
    config.approval.mode = "manual"
    config.schedule.per_channel_caps = {}
    config.channels[0].id = f"{slug}-tg"
    ig = config.channels[0].model_copy(update={"id": f"{slug}-ig", "type": "ig", "publisher": "postiz", "external_id": "ig-1001",
                                                "secret_ref": key, "capabilities": ["post", "carousel", "reel", "story"]})
    fb = config.channels[0].model_copy(update={"id": f"{slug}-fb", "type": "fb_page", "publisher": "postiz", "external_id": "fb-2002",
                                                "secret_ref": key, "capabilities": ["post", "carousel", "reel"],
                                                "active_publisher": "legacy_autopost"})
    config.channels = [config.channels[0], ig, fb]
    config.schedule.per_channel_caps = {f"{slug}-ig": 2}
    return config


def seed(path: Path, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with Store(path) as store:
        store.migrate()
        demo = tenant_config("demo", "Sunrise Camp Foundation", "org-a", "POSTIZ_KEY_A")
        other = tenant_config("other", "Other Org", "org-b", "POSTIZ_KEY_B")
        store.register(demo)
        store.register(other)
        people = {"demo": [("Anna Kovalenko", "admin", 1001, "u-admin-a"), ("Marko Petrenko", "approver", 1002, "u-approver-a"),
                           ("Olena Shevchuk", "contributor", 1003, None), ("Ivan Bondar", "viewer", 1004, "u-viewer-a")],
                  "other": [("Other Admin", "admin", 2001, "u-admin-b"), ("Other Approver", "approver", 2002, "u-approver-b")]}
        for slug, rows in people.items():
            for display, role, tg, postiz in rows:
                member = Member(tenant_slug=slug, tg_user_id=tg, role=Role(role), display_name=display, language="uk")
                store.add_member(member)
                if postiz:
                    link_postiz_user(store, slug, member.id, postiz)
                if role == "approver":
                    store.add_approver(slug, f"tg:{tg}", at=now - timedelta(days=30))
        store.add_approver("demo", "tg:9999", at=now - timedelta(days=60))  # an approver without a member row

        photos, videos = [], []
        for i in range(1, 15):
            kind = "video" if i % 4 == 0 else "photo"
            asset = Asset(tenant_slug="demo", source=f"https://media.example.test/camp/{kind}-{i:02d}", kind=kind,
                          sha256=(f"{i:02d}" * 32) if i % 3 else None, size=(4_800_000 if kind == "photo" else 86_000_000) + i * 10_001,
                          width=3024 if kind == "photo" else 1080, height=4032 if kind == "photo" else 1920,
                          duration=None if kind == "photo" else 12.5 + i,
                          origin=[AssetOrigin.BOT, AssetOrigin.IMPORT, AssetOrigin.ARCHIVE][i % 3],
                          captured_at=now - timedelta(days=40 - i * 2),
                          meta={"tags": ["camp", "lake"] if i % 2 else ["kids", "games"], **({"derivatives": ["ig_4x5", "tg_doc"]} if i % 5 == 0 else {})})
            store.add_asset(asset)
            (videos if kind == "video" else photos).append(asset)
        for i in range(1, 4):
            store.add_asset(Asset(tenant_slug="demo", source=f"https://media.example.test/history/{i}", kind="photo", origin=AssetOrigin.HISTORY,
                                  captured_at=now - timedelta(days=120 + i),
                                  meta={"post": {"platform": "fb", "external_id": f"hist-{i}", "permalink": f"https://example.test/fb/{i}"}}))
        store.add_asset(Asset(tenant_slug="other", source="https://media.example.test/other/secret-photo", kind="photo", origin=AssetOrigin.BOT))

        feed, ig, fb = "demo-tg", "demo-ig", "demo-fb"
        captions = {
            "past": "Last Sunday at the lake: forty kids, one very large inflatable duck.",
            "failed": "Registration for the winter retreat opens today. Link in the channel.",
            "unknown": "Volunteers needed for Saturday evening set-up. Reply here if you can help.",
            "awaiting": "New week, new schedule: workshops start at ten, lunch at one. Bring a hat.",
            "approved": "Thank you to everyone who brought blankets and tea to the shelter on Tuesday.",
            "stale": "Photo day from the camp kitchen: today's recipe is a big pot of borscht.",
            "friday": "Shabbat shalom from all of us at the camp. See you after the evening.",
            "cancelled": "Cancelled idea: a second post about the same duck.",
            "next1": "Next week: the youth choir opens its season on Wednesday at seven.",
            "next2": "Small reminder: bring your own cup, we are trying to cut plastic at camp.",
        }
        plan = [
            ("past", 0, 10, Kind.POST, [feed, ig], [photos[0]]), ("failed", 1, 9, Kind.POST, [feed, fb], [photos[1]]),
            ("unknown", 2, 8, Kind.REEL, [ig], [videos[0]]), ("awaiting", 3, 12, Kind.POST, [feed, ig], [photos[2], photos[3]]),
            ("approved", 3, 17, Kind.POST, [feed], [photos[4]]), ("stale", 4, 9, Kind.POST, [ig], [photos[5]]),
            ("friday", 4, 18, Kind.STORY, [feed], [photos[6]]), ("cancelled", 5, 13, Kind.POST, [feed], []),
            ("next1", 7 + 2, 11, Kind.POST, [feed, ig, fb], [photos[7], photos[8]]), ("next2", 7 + 3, 12, Kind.POST, [feed], [photos[9]]),
        ]
        slots: dict[str, Slot] = {}
        for key, day, hour, kind, channels, media in plan:
            slot = Slot(tenant_slug="demo", at=at(now, day, hour), kind=kind, channel_ids=channels, caption=captions[key],
                        media_ids=[m.id for m in media])
            store.add_slot(slot)
            slots[key] = slot
        other_slot = Slot(tenant_slug="other", at=at(now, 3, 12), kind=Kind.POST, channel_ids=["other-tg"],
                          caption="Other tenant's private caption", media_ids=[])
        store.add_slot(other_slot)

        # Approvals: one live, one that went stale after the media changed, one imported from legacy history.
        store.approve("demo", slots["approved"].id, actor="tg:1002", via=Via.CLI, at=now - timedelta(hours=20))
        store.approve("demo", slots["stale"].id, actor="tg:1002", via=Via.CLI, at=now - timedelta(days=1))
        store.approve("demo", slots["next1"].id, actor="tg:1002", via=Via.CLI, at=now - timedelta(hours=3))
        store.db.execute("UPDATE slot SET caption=? WHERE tenant_slug='demo' AND id=?", ("Photo day from the camp kitchen: today we cook a very big pot of borscht.", slots["stale"].id))
        store.db.execute("INSERT INTO approval VALUES(?,?,?,?,?,?,?,?,?)",
                         (new_id(), "demo", slots["past"].id, 1, "ab" * 32, "tg:1002", "import", None, utc_text(now - timedelta(days=9))))
        store.db.commit()

        store.cancel("demo", slots["cancelled"].id)

        # Deliveries: published, failed, unknown.
        for key, state, error in (("past", State.PUBLISHED, None), ("failed", State.FAILED, "Meta rejected the image: aspect ratio 9:16 is not allowed for feed posts"),
                                  ("unknown", State.UNKNOWN, "Upload accepted by Postiz, the answer never arrived (timeout after 90 s)")):
            slot = slots[key]
            for channel in slot.channel_ids:
                delivery = store.begin_delivery(slot, channel, at=slot.at + timedelta(minutes=1))
                store.checkpoint(delivery, Result(state=state, error=error, external_ids={"postiz": f"pz-{key}-{channel}"}))
        slot = slots["unknown"]
        store.db.execute("""INSERT INTO attempt(tenant_slug,slot_id,channel_id,attempt_id,postiz_post_id,step,state,created_at,updated_at)
            VALUES('demo',?,?,?,?,?,?,?,?)""", (slot.id, slot.channel_ids[0], "att-1", "pz-unknown-demo-ig", "send", "unknown",
                                                utc_text(slot.at), utc_text(slot.at)))
        for key in ("awaiting", "approved", "next1"):
            s = slots[key]
            store.db.execute("INSERT INTO postiz_post VALUES(?,?,?,?,?)", (f"pz-{key}", "demo", s.id, s.channel_ids[0], utc_text(now)))
        for n, (key, verdict, reasons) in enumerate((("awaiting", "deny", ["not approved"]), ("stale", "deny", ["content changed after approval", "hash mismatch"]),
                                                      ("approved", "allow", []), ("friday", "deny", ["shabbat window"]))):
            s = slots[key]
            store.db.execute("""INSERT INTO guard_event(id,ts,tenant_slug,postiz_org_id,postiz_post_id,slot_id,path,step,attempt_id,verdict,reasons)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (new_id(), utc_text(now - timedelta(hours=n * 5 + 1)), "demo", "org-a", f"pz-{key}", s.id,
                                                    ["ui", "api", "mcp", "agent"][n], "send", f"g-{n}", verdict, json.dumps(reasons)))
        store.db.commit()

        # Inbox: bot, batches, updates, a curator job.
        store.bind_bot(BotBinding(bot_id="main-bot", token_ref="TG_BOT_MAIN", mode=BotMode.WEBHOOK, tenant_slugs=["demo", "other"],
                                  secret_token_ref="TG_BOT_MAIN_SECRET"))
        store.bind_bot(BotBinding(bot_id="youth-bot", token_ref="TG_BOT_YOUTH", mode=BotMode.STEWARD, tenant_slugs=["demo"]))
        olena = store.member_by_tg("demo", 1003)
        for n, (state, kinds) in enumerate((("collecting", ["media", "media", "text"]), ("ready", ["media", "media", "media", "voice"]),
                                            ("abandoned", ["text"]))):
            batch_id = f"batch-{n + 1}-{new_id()[:8]}"
            opened = now - timedelta(hours=n * 7 + 1)
            store.db.execute("""INSERT INTO bot_batch(batch_id,bot_id,tg_user_id,tenant_slug,member_id,state,opened_at,last_at,expires_at,closed_at,claimed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (batch_id, "main-bot", 1003, "demo", olena.id, state, stamp(opened), stamp(opened + timedelta(minutes=4)),
                                                   stamp(opened + timedelta(hours=1)), None if state == "collecting" else stamp(opened + timedelta(minutes=9)),
                                                   stamp(opened + timedelta(minutes=10)) if state == "ready" else None))
            for i, kind in enumerate(kinds):
                update_id = 1000 * (n + 1) + i
                store.db.execute("""INSERT INTO ingress_update(bot_id,update_id,tenant_slug,tg_user_id,message_id,media_group_id,kind,raw_ref,batch_id,ts,processed_at,media_error)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (("main-bot"), update_id, "demo", 1003, update_id, None, kind, f"ingress_raw:main-bot:{update_id}",
                                                         batch_id, stamp(opened + timedelta(minutes=i)), stamp(opened + timedelta(minutes=i, seconds=2)),
                                                         "file is too big for the hosted Bot API" if (n == 1 and kind == "voice") else None))
            if state == "ready":
                store.db.execute("""INSERT INTO curator_job(id,tenant_slug,batch_key,input,input_hash,state,failures,enqueued_at)
                    VALUES(?,?,?,?,?,?,?,?)""", (new_id(), "demo", batch_id, "{}", "0" * 64, "queued", 0, stamp(opened + timedelta(minutes=11))))
        store.db.execute("""INSERT INTO bot_outbox(id,bot_id,chat_id,dedupe_key,kind,text,state,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)""", (new_id(), "main-bot", 1003, "d1", "reply", "Got 3 photos", "sent", stamp(now), stamp(now)))
        store.db.commit()
        store.event("demo", "curator_started", slot_id=slots["awaiting"].id, details={"note": "fixture"})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=ROOT / ".cf/devstand.sqlite3")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fresh", action="store_true", help="delete the database first (only this fixture file)")
    parser.add_argument("--seed-only", action="store_true")
    args = parser.parse_args()
    if args.fresh and args.db.exists():
        for suffix in ("", "-wal", "-shm", ".lock"):
            Path(str(args.db) + suffix).unlink(missing_ok=True)
    if not args.db.exists():
        seed(args.db, datetime.now(timezone.utc))
        print(f"seeded {args.db}")
    if args.seed_only:
        return
    import uvicorn
    settings = AuthSettings(jwt_secret=SECRET.encode(), cookie_secure=False, platform_admins=frozenset({"u-root"}))
    print(f"http://127.0.0.1:{args.port}/cf/  secret={SECRET}")
    uvicorn.run(create_app(args.db, settings), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
