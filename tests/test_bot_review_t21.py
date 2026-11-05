"""Regression tests of the cross-family review of T2.1 (Codex, 2026-11-05): each test is a case the first version got wrong.

Stale outbox copies, the Shabbat gate on a real download, rights taken away during a batch, a question asked just
before the window, a rate-limited download, a late first pump, a card tapped through another bot, a text longer
than one message."""
from datetime import timedelta
import json

import httpx
import pytest

from botkit import BOT, MULTI, SECRET, SINGLE, build_gateway, message, nonce_of, tap, world  # noqa: F401
from content_factory.bot.dbutil import stamp
from content_factory.bot.outbox import WAITING, FlushReport
from content_factory.bot.sessions import SILENCE
from content_factory.bot.telegram_io import Button, FakeTelegramIO, HttpTelegramIO, Rejected
from content_factory.models import BotBinding, BotMode

API = "https://api.telegram.org"
TOKEN = "123456:SECRET-TOKEN"


def put(world, text, *, key=None, chat=SINGLE, kind="reply", **extra):
    return world.gw.outbox.enqueue(bot_id=BOT, chat_id=chat, kind=kind, text=text, dedupe_key=key or text, **extra)


def states(world):
    return [r.state for r in world.gw.outbox.rows()]


def batches(world):
    return world.dicts("SELECT * FROM bot_batch ORDER BY rowid")


def downloads(world):
    return sum(c[0] == "download" for c in world.io.calls)


def files_on_disk(world):
    return [p for p in world.media_dir.rglob("*") if p.is_file()]


# --- 1. an old copy of an outbox row must not undo what another process did ------------------------------------

def test_a_stale_copy_of_a_sent_row_is_neither_held_nor_expired_nor_sent_again(world):
    window = world.window()
    world.clock.now = window.start - timedelta(minutes=5)
    put(world, "once")
    [stale] = world.gw.outbox.rows()                       # what a second process read before the first one sent it
    world.gw.outbox.flush()
    assert states(world) == ["sent"]
    world.clock.now = window.start + timedelta(minutes=1)
    world.gw.outbox._deliver([stale], FlushReport(), lambda: world.io.send_message(BOT, SINGLE, "duplicate"))
    world.gw.outbox._mark([stale.id], "expired", world.clock.now, only_from=WAITING)
    assert states(world) == ["sent"]                       # the gate said "closed", but the row had already left
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.outbox.flush()
    assert [m["text"] for m in world.io.sent] == ["once"]


def test_a_stale_copy_of_an_unknown_row_is_not_put_back_in_the_queue(world):
    window = world.window()
    world.clock.now = window.start - timedelta(minutes=5)
    put(world, "lost")
    [stale] = world.gw.outbox.rows()
    world.io.failures.append(ConnectionError("reset"))
    world.gw.outbox.flush()
    assert states(world) == ["unknown"]
    world.clock.now = window.start + timedelta(minutes=1)
    world.gw.outbox._deliver([stale], FlushReport(), lambda: None)
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.outbox.flush()
    assert states(world) == ["unknown"] and len(world.io.calls) == 1   # never sent a second time


# --- 2. the Shabbat gate is asked before the file request, not only before getFile ------------------------------

def http_gateway(client, world):
    return build_gateway(world.store, world.tenants, HttpTelegramIO(client, lambda bot_id: TOKEN), world.clock, world.media_dir)


def accept_messages(respx_mock):
    respx_mock.post(f"{API}/bot{TOKEN}/sendMessage").respond(json={"ok": True, "result": {"message_id": 5}})


def test_a_window_that_opens_during_getfile_stops_the_file_request(world, client, respx_mock):
    accept_messages(respx_mock)
    gw, window = http_gateway(client, world), world.window()
    world.clock.now = window.start - timedelta(hours=1)
    gw.handle_webhook(BOT, SECRET, json.dumps(message(1, SINGLE, photo="p1")).encode())
    world.clock.now = window.start - timedelta(seconds=30)

    def get_file(request):
        if world.clock.now < window.start:
            world.clock.now = window.start + timedelta(minutes=1)   # the window opens while Telegram answers getFile
        return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/a.jpg", "file_size": 4}})

    respx_mock.post(f"{API}/bot{TOKEN}/getFile").mock(side_effect=get_file)
    file_route = respx_mock.get(f"{API}/file/bot{TOKEN}/photos/a.jpg").respond(content=b"jpeg")
    assert gw.pump().assets == 0 and not file_route.called
    assert world.rows("SELECT media_error,asset_id FROM ingress_update") == [(None, None)] and files_on_disk(world) == []
    world.clock.now = window.end + timedelta(minutes=1)
    assert gw.pump().assets == 1 and file_route.called


def test_a_window_that_opens_while_a_file_streams_cuts_it_and_keeps_nothing(world, client, respx_mock):
    accept_messages(respx_mock)
    gw, window = http_gateway(client, world), world.window()
    world.clock.now = window.start - timedelta(hours=1)
    gw.handle_webhook(BOT, SECRET, json.dumps(message(1, SINGLE, video="v1")).encode())
    world.clock.now = window.start - timedelta(seconds=30)
    megabyte = b"x" * (1 << 20)

    def stream():
        yield megabyte
        world.clock.now = window.start + timedelta(minutes=1)
        yield megabyte
        yield megabyte

    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "v/a.mp4", "file_size": 3 << 20}})
    respx_mock.get(f"{API}/file/bot{TOKEN}/v/a.mp4").mock(return_value=httpx.Response(200, content=stream()))
    assert gw.pump().assets == 0
    assert world.rows("SELECT media_error,asset_id FROM ingress_update") == [(None, None)] and files_on_disk(world) == []
    respx_mock.get(f"{API}/file/bot{TOKEN}/v/a.mp4").respond(content=megabyte)
    world.clock.now = window.end + timedelta(minutes=1)
    assert gw.pump().assets == 1


# --- 3. rights taken away while a batch is open ------------------------------------------------------------------

def test_a_lowered_role_ends_the_open_batch_and_a_late_album_part_does_not_join_it(world):
    world.post(message(1, MULTI, photo="a1", group="G"))
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))
    assert batches(world)[0]["tenant_slug"] == "demo"
    world.store.db.execute("UPDATE member SET role='viewer' WHERE tenant_slug='demo' AND tg_user_id=?", (MULTI,))
    world.store.db.commit()
    world.clock.advance(seconds=5)
    world.post(message(3, MULTI, photo="a2", group="G"))        # a late part of the album that went to demo
    world.post(message(4, MULTI, photo="p3"))
    tenants = dict(world.rows("SELECT update_id,tenant_slug FROM ingress_update WHERE kind='media'"))
    assert tenants == {1: "demo", 3: "other", 4: "other"}
    assert [b["state"] for b in batches(world)] == ["ready", "collecting"]


# --- 4. a question asked just before the window is still there after it -----------------------------------------

def test_a_question_asked_seconds_before_the_window_survives_it(world):
    window = world.window()
    world.clock.now = window.start - timedelta(seconds=1)
    world.post(message(1, MULTI, photo="p1"))
    assert batches(world)[0]["expires_at"] == stamp(window.end + SILENCE)   # the 45 minutes would run into the window
    world.clock.now = window.start + timedelta(minutes=10)
    world.gw.pump()
    assert world.io.calls == []                                             # held, nothing leaves
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.pump()
    [card] = world.io.sent
    assert card["buttons"] and batches(world)[0]["state"] == "choosing"
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))
    assert batches(world)[0]["tenant_slug"] == "demo"


# --- 5. Telegram's rate limit on a download is not a verdict on the file ----------------------------------------

def test_a_rate_limited_download_is_asked_again_after_retry_after(world):
    world.io.files[(BOT, "p1")] = b"jpeg"
    world.io.failures.append(Rejected("slow down", code=429, retry_after=5))
    world.post(message(1, SINGLE, photo="p1"))
    world.gw.pump()
    world.gw.pump()
    assert downloads(world) == 1 and world.rows("SELECT media_error FROM ingress_update") == [(None,)]
    world.clock.advance(seconds=7)
    assert world.gw.pump().assets == 1 and downloads(world) == 2


def test_a_refusal_that_is_not_a_rate_limit_is_still_final(world):
    world.post(message(1, SINGLE, photo="gone"))                 # no such file at Telegram: code 400
    world.gw.pump()
    world.clock.advance(minutes=5)
    world.gw.pump()
    assert downloads(world) == 1 and world.rows("SELECT media_error FROM ingress_update")[0][0].startswith("rejected")


# --- 6. a pump that runs late still tells the person what arrived -----------------------------------------------

def test_the_first_pump_after_the_silence_still_acknowledges(world):
    world.io.files[(BOT, "p1")] = b"jpeg"
    world.post(message(1, SINGLE, photo="p1"))
    world.clock.advance(minutes=46)                              # the service was down for longer than the silence
    world.gw.pump()
    [told] = [m["text"] for m in world.io.sent]
    assert "1" in told and batches(world)[0]["state"] == "ready" and batches(world)[0]["acked_media"] == 1
    world.gw.pump()
    assert len(world.io.sent) == 1                               # and only once


def test_a_batch_closed_by_the_next_item_before_any_pump_is_acknowledged_too(world):
    world.post(message(1, SINGLE, photo="p1"))
    world.clock.advance(minutes=46)
    world.post(message(2, SINGLE, photo="p2"))                   # closes the first batch, opens the second
    world.clock.advance(seconds=30)
    world.gw.pump()
    assert [(b["state"], b["acked_media"]) for b in batches(world)] == [("ready", 1), ("collecting", 1)]


# --- 7. a card belongs to the bot that asked ----------------------------------------------------------------------

def test_a_card_cannot_be_answered_through_another_bot(world):
    world.store.bind_bot(BotBinding(bot_id="7002", token_ref="TG_TOKEN_7002", mode=BotMode.WEBHOOK,
                                    tenant_slugs=["demo", "other"], secret_token_ref="TG_SECRET_7002"))
    second = build_gateway(world.store, world.tenants, FakeTelegramIO(), world.clock, world.media_dir)
    world.post(message(1, MULTI, photo="p1"))
    nonce = nonce_of(world, "demo")
    answer = second.handle_webhook("7002", SECRET + "x", json.dumps(tap(2, MULTI, "tc:" + nonce)).encode())
    assert answer.status == 200
    assert batches(world)[0]["state"] == "choosing" and batches(world)[0]["tenant_slug"] is None
    assert world.rows("SELECT COUNT(*) FROM bot_outbox WHERE dedupe_key LIKE 'chosen:%'")[0][0] == 0
    world.post(tap(3, MULTI, "tc:" + nonce))                     # through the bot that asked it works
    assert batches(world)[0]["tenant_slug"] == "demo"


# --- 8. nothing is cut from a text ---------------------------------------------------------------------------------

def squashed(text: str) -> str:
    return "".join(text.split())


def test_a_long_text_is_split_into_rows_and_arrives_whole(world):
    text = "\n".join(f"line {n} " + "x" * 70 for n in range(80)) + "\nIMPORTANT_END"
    assert len(text) > 4096 and put(world, text, kind="summary", key="s") is True
    assert put(world, text, kind="summary", key="s") is False   # the same key again changes nothing
    assert len(world.gw.outbox.rows()) == 2
    world.gw.outbox.flush()
    sent = [m["text"] for m in world.io.sent]
    assert all(len(part) <= 4096 for part in sent) and "IMPORTANT_END" in sent[-1]
    assert squashed("".join(sent)) == squashed(text) and states(world) == ["sent", "sent"]


def test_a_text_without_any_break_is_cut_in_pieces_not_lost(world):
    text = "y" * 5000 + "END"
    put(world, text, kind="alert")
    world.gw.outbox.flush()
    assert "".join(m["text"] for m in world.io.sent).replace("\n", "") == text


def test_a_card_that_does_not_fit_one_message_is_refused_at_the_door(world):
    with pytest.raises(ValueError, match="does not fit"):
        put(world, "z" * 5000, kind="card", buttons=[[Button("ok", "x:1")]])
    assert world.gw.outbox.rows() == []
