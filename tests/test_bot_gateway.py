"""Webhook gateway: secret, sessions, tenant choice per batch, silence in the Shabbat window (PLAN T2.1; BOT-1, BOT-2, BOT-5)."""
from contextlib import asynccontextmanager
from datetime import timedelta
import sqlite3

import httpx
import pytest

from botkit import BOT, MULTI, SECRET, SINGLE, VIEWER, World, make_world, message, nonce_of, tap, world  # noqa: F401
from content_factory import shabbat
from content_factory.bot.gateway import SECRET_HEADER, Gateway, build_router
from content_factory.bot.sessions import SILENCE
from content_factory.bot.telegram_io import FakeTelegramIO, HttpTelegramIO, Rejected
from content_factory.bot.texts import text
from content_factory.curator import BOT_BATCH_MEDIA_LIMIT
from content_factory.models import BotBinding, BotMode


def sent_to(world: World, chat: int) -> list[str]:
    return [m["text"] for m in world.io.sent if m["chat_id"] == chat]


def batches(world: World) -> list[dict]:
    return world.dicts("SELECT * FROM bot_batch ORDER BY rowid")


# --- the secret ------------------------------------------------------------------------------------------------

def test_webhook_rejects_missing_or_wrong_secret_and_stores_nothing(world):
    update = message(1, SINGLE, photo="p1")
    world.store.bind_bot(BotBinding(bot_id="7002", token_ref="TG_TOKEN_7002", mode=BotMode.STEWARD, tenant_slugs=["demo"]))
    results = [world.post(update, secret=None), world.post(update, secret="wrong-secret-0123456789"),
               world.post(update, secret=SECRET.upper()), world.post(update, bot="9999"), world.post(update, bot="7002")]
    assert [r.status for r in results] == [403] * 5
    assert world.rows("SELECT COUNT(*) FROM ingress_update")[0][0] == 0
    assert world.rows("SELECT COUNT(*) FROM ingress_raw")[0][0] == 0
    assert world.post(update).status == 200 and world.rows("SELECT COUNT(*) FROM ingress_update")[0][0] == 1


def test_gateway_refuses_to_start_on_a_missing_or_weak_secret_or_unloaded_tenant(world):
    def make(secrets, tenants=None):
        return Gateway(world.store, tenants or world.tenants, FakeTelegramIO(), secrets=secrets,
                       media_dir=world.media_dir, clock=world.clock)

    with pytest.raises(ValueError, match="16-256"):
        make(lambda ref: "short")
    with pytest.raises(ValueError, match="cannot read webhook secret") as excinfo:
        make(lambda ref: {}[ref])
    assert SECRET not in str(excinfo.value)
    with pytest.raises(ValueError, match="not loaded"):
        make(lambda ref: SECRET, {"demo": world.tenants["demo"]})


def test_route_checks_the_header_and_journals_before_answering(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    @asynccontextmanager
    async def lifespan(app):
        app.state.world = make_world(tmp_path)  # built on the event loop thread: sqlite is tied to it
        yield
        app.state.world.store.db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(build_router(lambda: app.state.world.gw))
    update = message(1, SINGLE, photo="p1")
    with TestClient(app) as client:
        assert client.post(f"/cf/tg/{BOT}", json=update).status_code == 403
        assert client.post(f"/cf/tg/{BOT}", json=update, headers={SECRET_HEADER: "nope" * 6}).status_code == 403
        ok = client.post(f"/cf/tg/{BOT}", json=update, headers={SECRET_HEADER: SECRET})
        assert (ok.status_code, ok.json()) == (200, {"ok": True, "detail": "stored"})
        again = client.post(f"/cf/tg/{BOT}", json=update, headers={SECRET_HEADER: SECRET})
        assert again.json()["detail"] == "duplicate"
        assert client.post(f"/cf/tg/{BOT}", content=b"{not json", headers={SECRET_HEADER: SECRET}).status_code == 400
        huge = client.post(f"/cf/tg/{BOT}", content=b"x" * ((1 << 20) + 1), headers={SECRET_HEADER: SECRET})
        assert huge.status_code == 413
        assert client.post("/cf/tg/9999", json=update, headers={SECRET_HEADER: SECRET}).status_code == 403
    check = sqlite3.connect(tmp_path / "factory.sqlite3")
    assert check.execute("SELECT COUNT(*) FROM ingress_update").fetchone()[0] == 1


def test_webhook_itself_never_calls_telegram(world):
    world.post(message(1, SINGLE, photo="p1"))
    world.post(message(2, MULTI, photo="p2"))
    world.post(tap(3, MULTI, "tc:whatever"))
    assert world.io.calls == []


def test_strangers_viewers_groups_and_unsupported_updates(world):
    assert world.post(message(1, 999, text="hi")).detail == "unknown_sender"
    group = message(2, SINGLE, text="hi")
    group["message"]["chat"]["type"] = "group"
    sticker = message(3, SINGLE)
    sticker["message"]["sticker"] = {"file_id": "s"}
    edited = {"update_id": 4, "edited_message": message(4, SINGLE, text="x")["message"]}
    assert [world.post(u).detail for u in (group, sticker, edited)] == ["ignored"] * 3
    assert world.rows("SELECT COUNT(*) FROM ingress_update")[0][0] == 0
    assert world.post(message(5, VIEWER, photo="v1")).detail == "stored"
    assert batches(world) == []  # a viewer never opens a batch
    world.clock.advance(seconds=1)
    world.gw.pump()
    assert sent_to(world, VIEWER) == ["You are not allowed to send materials."]


# --- sessions and the tenant choice ----------------------------------------------------------------------------

def test_person_with_one_tenant_is_not_asked(world):
    world.post(message(1, SINGLE, photo="p1", caption="вечірнє служіння"))
    [batch] = batches(world)
    assert (batch["state"], batch["tenant_slug"]) == ("collecting", "demo")
    world.io.files[(BOT, "p1")] = b"jpeg-bytes"
    world.gw.pump()
    assert world.io.sent == []  # still inside the 10 s quiet period: no ack yet, and no question ever
    world.clock.advance(seconds=11)
    world.gw.pump()
    [only] = world.io.sent
    assert only["chat_id"] == SINGLE and "Прийнято файлів: 1" in only["text"] and "45 хв" in only["text"]
    assert only["buttons"] == [] and world.rows("SELECT tenant_slug,json_extract(data,'$.kind') FROM asset") == [("demo", "photo")]
    world.gw.pump()
    assert len(world.io.sent) == 1  # acknowledged once


def test_finish_replaces_a_delayed_ack_and_a_late_album_part_starts_a_new_batch(world):
    world.io.files[(BOT, "p1")] = b"first photo"
    world.io.files[(BOT, "p2")] = b"second photo"
    world.post(message(1, SINGLE, photo="p1", group="album"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.clock.advance(seconds=11)
    world.io.failures.append(Rejected("slow down", code=429, retry_after=20))
    world.gw.pump()
    assert world.io.sent == [] and [r.state for r in world.gw.outbox.rows()] == ["queued"]

    done = message(2, SINGLE, text="готово")
    world.post(done)
    assert world.post(done).detail == "duplicate"
    world.post(message(3, SINGLE, text="ГОТОВО"))
    world.post(message(4, SINGLE, photo="p2", group="album"))
    world.gw.pump()
    assert world.gw.sessions.batch(batch.batch_id).state == "ready"
    assert world.gw.sessions.current(BOT, SINGLE).batch_id != batch.batch_id
    assert sent_to(world, SINGLE) == ["Збір матеріалів завершено. Готую пост."]
    world.clock.advance(seconds=31)
    world.gw.pump()
    assert len(sent_to(world, SINGLE)) == 2  # the second batch has its own receipt
    assert world.gw.outbox.rows()[0].state == "expired"


def test_finish_without_media_keeps_the_notes_for_a_later_photo(world):
    world.post(message(1, SINGLE, text="Збережена нотатка"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.clock.advance(minutes=44)
    world.post(message(2, SINGLE, text="готово"))
    world.gw.pump()
    assert text("uk", "batch_needs_media") in "\n".join(sent_to(world, SINGLE))
    assert world.gw.sessions.current(BOT, SINGLE).batch_id == batch.batch_id
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Збережена нотатка"

    world.clock.advance(minutes=2)
    world.io.files[(BOT, "new")] = b"photo"
    world.post(message(3, SINGLE, photo="new"))
    world.post(message(4, SINGLE, text="готово"))
    world.gw.pump()
    assert world.gw.sessions.batch(batch.batch_id).state == "ready"
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Збережена нотатка"
    assert sent_to(world, SINGLE)[-1] == text("uk", "batch_finished")


@pytest.mark.parametrize("group", [None, "same-album"])
def test_finish_fences_a_photo_with_earlier_webhook_arrival(world, group):
    world.gw.defer_processing = True
    for key in ("first", "second"):
        world.io.files[(BOT, key)] = b"photo"
    world.post(message(1, SINGLE, photo="first", **({"group": group} if group else {})))
    world.clock.advance(milliseconds=100)
    world.post(message(3, SINGLE, photo="second", **({"group": group} if group else {})))
    world.clock.advance(milliseconds=100)
    world.post(message(2, SINGLE, text="готово"))
    world.gw.pump()
    first, second = world.rows("SELECT batch_id FROM ingress_update WHERE kind='media' ORDER BY update_id")
    assert first[0] != second[0]
    assert world.gw.sessions.batch(first[0]).state == "ready"
    assert world.gw.sessions.current(BOT, SINGLE).batch_id == second[0]


def test_finish_fences_late_media_even_before_a_tenant_is_selected(world):
    world.io.files[(BOT, "first")] = b"photo"
    world.post(message(1, MULTI, photo="first", group="same"))
    first = world.gw.sessions.current(BOT, MULTI)
    world.post(message(2, MULTI, text="готово"))
    world.post(message(3, MULTI, photo="second", group="same"))
    second = world.gw.sessions.current(BOT, MULTI)
    world.post(tap(4, MULTI, "tc:" + nonce_of(world, "demo", first.batch_id)))
    world.gw.pump()
    assert first.batch_id != second.batch_id
    assert world.gw.sessions.batch(first.batch_id).state == "ready"
    assert world.gw.sessions.current(BOT, MULTI).batch_id == second.batch_id
    assert world.gw.sessions.batch(second.batch_id).tenant_slug is None


def test_oversized_collection_warns_once_and_can_start_over(world):
    for i in range(1, BOT_BATCH_MEDIA_LIMIT + 2):
        world.io.files[(BOT, str(i))] = b"photo"
        world.post(message(i, SINGLE, photo=str(i)))
    overfull = world.gw.sessions.current(BOT, SINGLE)
    world.clock.advance(seconds=11)
    world.gw.pump()
    world.post(message(BOT_BATCH_MEDIA_LIMIT + 2, SINGLE, text="готово"))
    world.gw.pump()
    assert world.gw.sessions.current(BOT, SINGLE) is None
    assert world.rows("SELECT count(asset_id) FROM ingress_update WHERE batch_id=?", overfull.batch_id) == [
        (BOT_BATCH_MEDIA_LIMIT + 1,)]
    replies = sent_to(world, SINGLE)
    assert sum(text("uk", "batch_media_limit", count=BOT_BATCH_MEDIA_LIMIT) in reply for reply in replies) == 1
    assert all(text("uk", "batch_finished") not in reply and "зберу пост" not in reply for reply in replies)

    world.post(message(BOT_BATCH_MEDIA_LIMIT + 3, SINGLE, photo="1"))
    assert world.gw.sessions.current(BOT, SINGLE).batch_id != overfull.batch_id


def test_tenant_choice_retries_after_header_only_rate_limit(world):
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, json={"ok": False, "error_code": 429}, headers={"Retry-After": "6"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        io = HttpTelegramIO(client, lambda _: "fake-token")
        world.gw.io = world.gw.outbox.io = io
        world.post(message(1, MULTI, photo="first"))
        world.gw.pump()
        assert [row.state for row in world.gw.outbox.rows()] == ["queued"]
        world.clock.advance(seconds=6)
        world.gw.pump()
        assert len(requests) == 1
        world.clock.advance(seconds=1)
        world.gw.pump()
        assert len(requests) == 2 and requests[0].content == requests[1].content
        assert [row.state for row in world.gw.outbox.rows()] == ["sent"]


def test_batch_reader_uses_known_fields_only(world):
    world.post(message(1, SINGLE, photo="p1"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    with world.store.db:
        world.store.db.execute("ALTER TABLE bot_batch ADD COLUMN extra_field TEXT")
    assert world.gw.sessions.batch(batch.batch_id) == batch


def test_person_with_several_tenants_chooses_once_per_batch(world):
    assert world.gw.sessions.state(BOT, MULTI) == "idle"
    world.post(message(1, MULTI, photo="p1"))
    assert world.gw.sessions.state(BOT, MULTI) == "choosing"
    world.clock.advance(seconds=2)
    world.post(message(2, MULTI, photo="p2"))
    [batch] = batches(world)
    assert (batch["state"], batch["tenant_slug"]) == ("choosing", None)
    assert world.rows("SELECT tenant_slug FROM ingress_update") == [(None,), (None,)]
    assert world.rows("SELECT COUNT(*) FROM bot_outbox WHERE kind='card'")[0][0] == 1  # two files, one question
    world.io.files.update({(BOT, "p1"): b"a", (BOT, "p2"): b"b"})
    world.clock.advance(seconds=20)
    world.gw.pump()
    [card] = world.io.sent
    assert card["text"] == "Для кого ці матеріали?"  # language of the first membership (demo, uk)
    assert [b[0][0] for b in card["buttons"]] == ["Demo Foundation", "Other Fund"]
    assert not any(c[0] == "download" for c in world.io.calls)  # nothing is fetched before a tenant is known

    world.clock.advance(seconds=5)
    world.post(tap(3, MULTI, "tc:" + nonce_of(world, "other")))
    [batch] = batches(world)
    assert (batch["state"], batch["tenant_slug"]) == ("collecting", "other")
    assert world.gw.sessions.state(BOT, MULTI) == "collecting"
    assert world.rows("SELECT tenant_slug FROM ingress_update WHERE kind='media'") == [("other",), ("other",)]
    world.clock.advance(seconds=1)
    report = world.gw.pump()
    assert report.assets == 2
    assert world.rows("SELECT DISTINCT tenant_slug FROM asset") == [("other",)]
    assert any("Хорошо, это для Other Fund" in t and "Принято файлов: 2" in t for t in sent_to(world, MULTI))  # her ru membership
    assert [a["text"] for a in world.io.answers] == [""]


def test_second_tap_stale_tap_and_a_strangers_tap_change_nothing(world):
    world.post(message(1, MULTI, photo="p1"))
    demo, other = nonce_of(world, "demo"), nonce_of(world, "other")
    world.clock.advance(seconds=1)
    world.post(tap(2, SINGLE, "tc:" + demo))          # somebody else's button
    assert batches(world)[0]["state"] == "choosing"
    world.post(tap(3, MULTI, "tc:" + demo))
    assert batches(world)[0]["tenant_slug"] == "demo"
    before = world.rows("SELECT COUNT(*) FROM bot_outbox WHERE kind IN ('reply','card')")[0][0]
    world.post(tap(4, MULTI, "tc:" + other))          # the other button of the same card: already used up
    world.post(tap(5, MULTI, "tc:" + demo))           # the same button again
    world.post(tap(6, MULTI, "tc:nonexistentnonce"))
    assert batches(world)[0]["tenant_slug"] == "demo"
    assert world.rows("SELECT COUNT(*) FROM bot_outbox WHERE kind IN ('reply','card')")[0][0] == before


def test_expired_card_gets_a_fresh_one_while_the_files_still_wait(world):
    world.post(message(1, MULTI, photo="p1"))
    stale = nonce_of(world, "demo")
    world.clock.advance(minutes=40)
    world.post(message(2, MULTI, photo="p2"))          # extends the batch, not the card
    world.clock.advance(minutes=10)                    # card (45 min) is dead, batch (until minute 85) is alive
    world.post(tap(3, MULTI, "tc:" + stale))
    assert batches(world)[0]["state"] == "choosing"
    assert world.rows("SELECT COUNT(*) FROM bot_outbox WHERE kind='card'")[0][0] == 2
    world.post(tap(4, MULTI, "tc:" + nonce_of(world, "demo")))
    assert batches(world)[0]["tenant_slug"] == "demo"


def test_the_choice_lasts_for_a_batch_not_forever(world):
    world.post(message(1, MULTI, photo="p1"))
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))
    first = batches(world)[0]["batch_id"]
    world.clock.advance(minutes=44)
    world.post(message(3, MULTI, text="підпис"))       # inside the silence: same batch, no question
    assert [b["batch_id"] for b in batches(world)] == [first]
    world.clock.advance(minutes=44)
    world.post(message(4, MULTI, photo="p2"))          # 44 min after the last item: still the same batch
    assert len(batches(world)) == 1
    world.clock.advance(minutes=46)
    world.post(message(5, MULTI, photo="p3"))          # silence ended: new batch, new question
    states = [(b["state"], b["tenant_slug"]) for b in batches(world)]
    assert states == [("ready", "demo"), ("choosing", None)]
    assert world.rows("SELECT COUNT(*) FROM bot_outbox WHERE kind='card'")[0][0] == 2


def test_tenant_command_asks_again_and_a_single_tenant_person_is_told_there_is_one(world):
    world.post(message(1, MULTI, photo="p1"))
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))
    world.clock.advance(seconds=5)
    world.post(message(3, MULTI, text="/tenant"))
    old, new = batches(world)
    assert (old["state"], new["state"]) == ("collecting", "choosing")
    assert world.rows("SELECT expires_at<=? FROM bot_batch WHERE batch_id=?",
                      (world.clock.now + timedelta(seconds=61)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), old["batch_id"]) == [(1,)]
    world.post(message(4, SINGLE, text="/tenant@factory_bot"))
    world.post(message(5, SINGLE, text="/start"))
    world.clock.advance(seconds=1)
    world.gw.pump()
    assert sent_to(world, SINGLE) == ["У вас лише один проєкт: Demo Foundation.\n\n"
                                      "Надсилайте фото, відео, голосові й текст. Змінити проєкт: /tenant"]


def test_registered_card_handlers_get_their_prefix_and_unknown_prefixes_are_only_answered(world):
    seen = []
    world.gw.register_callback("ap", seen.append)
    with pytest.raises(ValueError):
        world.gw.register_callback("tc", seen.append)
    with pytest.raises(ValueError):
        world.gw.register_callback("ap", seen.append)
    world.post(tap(1, MULTI, "ap:card7:ok"))
    world.post(tap(2, MULTI, "zz:1"))
    [ctx] = seen
    assert (ctx.data, ctx.tg_user_id, ctx.bot_id, sorted(m.tenant_slug for m in ctx.members)) == \
        ("card7:ok", MULTI, BOT, ["demo", "other"])
    world.gw.pump()
    assert len(world.io.answers) == 2


# --- Shabbat: the bot is silent --------------------------------------------------------------------------------

def test_window_ingress_is_stored_and_bot_stays_silent(world):
    window = world.window()
    world.clock.now = window.start + timedelta(minutes=5)
    updates = [message(1, MULTI, photo="a1", group="G1"), message(2, MULTI, photo="a2", group="G1"),
               message(3, MULTI, voice="v1"), message(4, MULTI, text="тільки в канал"),
               message(5, SINGLE, photo="s1", caption="Шабат шалом")]
    for update in updates:
        world.clock.advance(seconds=1)
        assert world.post(update).detail == "stored"
    world.post(tap(6, MULTI, "tc:" + nonce_of(world, "demo")))  # the person's decision is recorded locally
    assert world.rows("SELECT COUNT(*) FROM ingress_update")[0][0] == 6
    assert world.rows("SELECT COUNT(*) FROM ingress_raw")[0][0] == 6
    assert world.rows("SELECT COUNT(*) FROM ingress_update WHERE processed_at IS NOT NULL")[0][0] == 6
    for hours in (0, 1, 10, 20):
        world.clock.now = window.start + timedelta(hours=hours, minutes=10)
        report = world.gw.pump()
        assert report.windowed == [BOT] and report.assets == 0
    assert world.io.calls == []                                    # no sendMessage, no answerCallbackQuery, no getFile
    assert not world.media_dir.exists()
    states = {r[0] for r in world.rows("SELECT state FROM bot_outbox")}
    assert states <= {"held", "expired"} and "held" in states
    assert world.rows("SELECT COUNT(*) FROM asset")[0][0] == 0


def test_replies_held_then_sent_once_after_exit(world):
    window = world.window()
    world.io.files.update({(BOT, "s1"): b"jpeg", (BOT, "a1"): b"j1", (BOT, "a2"): b"j2"})
    world.clock.now = window.start + timedelta(minutes=5)
    world.post(message(1, SINGLE, photo="s1"))
    world.clock.advance(minutes=1)
    world.post(message(2, SINGLE, text="підпис"))
    world.clock.advance(minutes=1)
    world.post(message(3, MULTI, photo="a1", group="G"))
    world.post(message(4, MULTI, photo="a2", group="G"))
    world.post(tap(5, MULTI, "tc:" + nonce_of(world, "other")))
    world.clock.now = window.end - timedelta(minutes=1)
    world.gw.pump()
    assert world.io.calls == []

    world.clock.now = window.end + timedelta(minutes=1)
    report = world.gw.pump()
    assert report.windowed == [] and report.assets == 3
    ivanka = sent_to(world, SINGLE)
    assert len(ivanka) == 1                                         # one summary, not one reply per message
    assert "Прийнято файлів: 1" in ivanka[0] and "Записала підпис." in ivanka[0]
    assert sent_to(world, MULTI) == ["Хорошо, это для Other Fund. Принято файлов: 2. Жду ещё, соберу пост после 45 мин тишины."]
    assert world.io.answers == []                                   # the spinner answer of a tap in the window expired
    world.gw.pump()
    world.clock.advance(minutes=5)
    world.gw.pump()
    assert len(sent_to(world, SINGLE)) == 1 and len(sent_to(world, MULTI)) == 1
    assert [r[0] for r in world.rows("SELECT state FROM bot_outbox WHERE kind='callback_answer'")] == ["expired"]


def test_a_card_asked_in_the_window_is_sent_after_it_with_a_fresh_deadline(world):
    window = world.window()
    world.clock.now = window.start + timedelta(minutes=30)
    world.post(message(1, MULTI, photo="p1"))
    expires = world.rows("SELECT expires_at FROM bot_batch")[0][0]
    assert expires == (window.end + SILENCE).strftime("%Y-%m-%dT%H:%M:%S.%fZ")  # the quiet starts when the window ends
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.pump()
    [card] = world.io.sent
    assert card["buttons"] and batches(world)[0]["state"] == "choosing"  # not abandoned during the window
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))           # and still answerable
    assert batches(world)[0]["tenant_slug"] == "demo"


def test_summary_held_across_window(world):
    window = world.window()
    world.clock.now = window.start + timedelta(minutes=10)
    for n, line in enumerate(("Готово. Попереду 3:", "Скасовано: завтра 12:00 сторіс.")):
        world.gw.outbox.enqueue(bot_id=BOT, chat_id=SINGLE, kind="summary", text=line, dedupe_key=f"s{n}")
    world.gw.pump()
    world.clock.now = window.end - timedelta(minutes=1)
    world.gw.pump()
    assert world.io.calls == []
    assert [r.state for r in world.gw.outbox.rows()] == ["held", "held"]
    assert world.gw.outbox.rows()[0].not_before == window.end
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.pump()
    assert sent_to(world, SINGLE) == ["Готово. Попереду 3:\n\nСкасовано: завтра 12:00 сторіс."]  # one message, in order
    assert {r.tg_message_id for r in world.gw.outbox.rows()} == {world.io.sent[0]["message_id"]}


def test_four_time_points_around_the_window(world):
    window = world.window()
    steps = [(window.start - timedelta(minutes=1), ["m0"]),                      # open: leaves at once
             (window.start + timedelta(minutes=1), ["m0"]),                      # W.start + 1: held
             (window.end - timedelta(minutes=1), ["m0"]),                        # W.end - 1: still held
             (window.end + timedelta(minutes=1), ["m0", "m1\n\nm2\n\nm3"])]    # W.end + 1: once, in arrival order
    for n, (at, said) in enumerate(steps):
        world.clock.now = at
        world.gw.outbox.enqueue(bot_id=BOT, chat_id=SINGLE, kind="reply", text=f"m{n}", dedupe_key=f"k{n}")
        world.gw.outbox.flush()
        assert sent_to(world, SINGLE) == said, n


def test_a_window_that_cannot_be_computed_is_a_closed_window(world, monkeypatch):
    world.gw.outbox.enqueue(bot_id=BOT, chat_id=SINGLE, kind="reply", text="hello", dedupe_key="k")

    def broken(*args, **kwargs):
        raise RuntimeError("vault closed")
    monkeypatch.setattr(shabbat, "check", broken)
    assert world.post(message(1, SINGLE, photo="p1")).detail == "stored"   # still passive: stored and answered 2xx
    report = world.gw.pump()
    assert report.windowed == [BOT] and world.io.calls == []
    monkeypatch.setattr(shabbat, "check", lambda *a, **k: shabbat.Verdict(False, shabbat.Code.ERR_BAD_TZ, "bad tz"))
    world.gw.pump()
    assert world.io.calls == []
    monkeypatch.undo()
    world.gw.pump()
    assert sent_to(world, SINGLE)[0] == "hello"                              # nothing was lost while it was closed


def test_outside_the_window_the_ordinary_flow_is_untouched(world):
    window = world.window()
    world.clock.now = window.start - timedelta(hours=3)
    world.post(message(1, SINGLE, photo="s1"))
    world.io.files[(BOT, "s1")] = b"x"
    world.clock.advance(seconds=11)
    assert world.gw.pump().windowed == []
    assert len(world.io.sent) == 1


def test_a_closed_pump_still_closes_nothing(world):
    window = world.window()
    world.clock.now = window.start - timedelta(minutes=50)
    world.post(message(1, SINGLE, photo="s1"))             # silence would end 5 minutes after the window opened
    world.clock.now = window.start + timedelta(minutes=10)
    world.gw.pump()
    assert batches(world)[0]["state"] == "collecting"       # not handed to the curator inside the window
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.pump()
    assert batches(world)[0]["state"] == "ready"


def test_a_message_that_was_mid_send_at_a_crash_is_unknown_not_resent(world):
    world.gw.outbox.enqueue(bot_id=BOT, chat_id=SINGLE, kind="reply", text="x", dedupe_key="k")
    world.store.db.execute("UPDATE bot_outbox SET state='sending'")
    world.store.db.commit()
    world.gw.start()
    world.gw.pump()
    assert world.io.calls == [] and [r.state for r in world.gw.outbox.rows()] == ["unknown"]
