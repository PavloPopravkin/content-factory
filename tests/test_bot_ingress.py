"""Durable intake: journal before ACK, dedupe, albums, late notes, restart (PLAN 5 "Вход надёжный", H14, T2.7; BOT-1)."""
from datetime import timedelta
import json

import pytest

import botkit
from botkit import BOT, MULTI, SINGLE, VIEWER, World, build_gateway, message, nonce_of, tap
from content_factory.bot.ingress import asset_id, parse_update
from content_factory.bot.telegram_io import DownloadRejected, FakeTelegramIO
from content_factory.models import Asset
from content_factory.storage import Store

world = botkit.world


def batch_ids(world: World) -> dict[int, str | None]:
    return dict(world.rows("SELECT update_id,batch_id FROM ingress_update"))


def assets(world: World) -> list[tuple]:
    return world.rows("SELECT id,tenant_slug,json_extract(data,'$.kind') FROM asset ORDER BY id")


# --- before the ACK --------------------------------------------------------------------------------------------

def test_update_is_journaled_before_processing_and_processed_later(world, monkeypatch):
    update = message(1, SINGLE, photo="p1", group="G")
    monkeypatch.setattr(world.gw, "process_pending", lambda: (_ for _ in ()).throw(RuntimeError("bug in sessions")))
    assert world.post(update).status == 200                  # the answer does not depend on the later work
    [(raw, processed)] = world.rows("SELECT r.body,u.processed_at FROM ingress_raw r JOIN ingress_update u USING(bot_id,update_id)")
    assert processed is None and parse_update(json.loads(raw)).media_group_id == "G"
    assert world.rows("SELECT raw_ref FROM ingress_update") == [(f"ingress_raw:{BOT}:1",)]
    monkeypatch.undo()
    world.gw.pump()                                          # recovery: the stored update is picked up
    assert world.rows("SELECT processed_at IS NOT NULL, batch_id IS NOT NULL FROM ingress_update") == [(1, 1)]


def test_a_repeated_webhook_creates_no_second_row_asset_batch_or_reply(world):
    world.io.files[(BOT, "p1")] = b"jpeg"
    update = message(1, SINGLE, photo="p1")
    assert [world.post(update).detail for _ in range(3)] == ["stored", "duplicate", "duplicate"]
    world.clock.advance(seconds=11)
    world.gw.pump()
    again = world.post(update)                               # Telegram retries after the work is done, too
    world.gw.pump()
    assert again.detail == "duplicate"
    assert world.rows("SELECT COUNT(*) FROM ingress_update")[0][0] == 1
    assert len(assets(world)) == 1 and world.rows("SELECT COUNT(*) FROM bot_batch")[0][0] == 1
    assert len(world.io.sent) == 1 and sum(c[0] == "download" for c in world.io.calls) == 1


# --- batches ---------------------------------------------------------------------------------------------------

def test_album_parts_are_one_batch_even_when_they_arrive_late_or_out_of_order(world):
    world.post(message(5, SINGLE, photo="a2", group="G"))
    world.post(message(4, SINGLE, photo="a1", group="G", caption="вечір"))
    world.clock.advance(seconds=3)
    world.post(message(6, SINGLE, photo="a3", group="G"))
    assert len(set(batch_ids(world).values())) == 1
    assert world.rows("SELECT media_group_id,kind FROM ingress_update ORDER BY update_id") == [("G", "media")] * 3
    assert world.gw.sessions.counts(next(iter(batch_ids(world).values()))) == {"media": 3, "text": 0, "voice": 0}


def test_late_note_and_voice_join_the_open_batch_and_a_long_silence_starts_a_new_one(world):
    world.post(message(1, SINGLE, photo="p1"))
    world.clock.advance(minutes=20)
    world.post(message(2, SINGLE, text="це вечірнє служіння, третій день табору"))
    world.clock.advance(minutes=40)                          # 40 min after the note: inside its 45 minutes
    world.post(message(3, SINGLE, voice="v1"))
    first = batch_ids(world)
    assert len(set(first.values())) == 1
    assert world.gw.sessions.counts(first[1]) == {"media": 1, "text": 1, "voice": 1}
    world.clock.advance(minutes=46)
    world.post(message(4, SINGLE, text="а це вже інше"))
    assert batch_ids(world)[4] != first[1]
    assert [r[0] for r in world.rows("SELECT state FROM bot_batch ORDER BY rowid")] == ["ready", "collecting"]


def test_album_then_late_note_voice_and_a_tenant_switch_during_the_upload(world):
    world.io.files.update({(BOT, "a1"): b"1", (BOT, "a2"): b"2", (BOT, "a3"): b"3"})
    world.post(message(20, MULTI, photo="a1", group="G"))                    # opens a batch, asks the question
    world.clock.advance(seconds=2)
    world.post(message(21, MULTI, photo="a2", group="G"))                    # buffered with no tenant yet
    assert world.rows("SELECT DISTINCT tenant_slug FROM ingress_update WHERE kind='media'") == [(None,)]
    world.clock.advance(seconds=1)
    world.post(tap(22, MULTI, "tc:" + nonce_of(world, "demo")))              # answered: demo, both rows get it
    assert world.rows("SELECT DISTINCT tenant_slug FROM ingress_update WHERE kind='media'") == [("demo",)]
    world.clock.advance(seconds=2)
    world.post(message(23, MULTI, text="/tenant"))                           # she switches while the album is still coming
    world.clock.advance(seconds=1)
    world.post(message(24, MULTI, photo="a3", group="G"))                    # last album part arrives AFTER the switch
    world.clock.advance(seconds=2)
    world.post(tap(25, MULTI, "tc:" + nonce_of(world, "other")))
    world.clock.advance(seconds=1)
    world.post(message(26, MULTI, text="тільки в канал"))                    # late note
    world.clock.advance(seconds=1)
    world.post(message(27, MULTI, voice="v1"))                               # late voice

    ids = batch_ids(world)
    album, later = ids[20], ids[26]
    assert album != later
    assert ids[21] == ids[24] == album                                       # the album stays whole, with its tenant
    assert ids[26] == ids[27] == later
    tenants = dict(world.rows("SELECT update_id,tenant_slug FROM ingress_update"))
    assert (tenants[20], tenants[21], tenants[24]) == ("demo",) * 3
    assert (tenants[26], tenants[27]) == ("other",) * 2
    assert tenants[22] is None and tenants[25] is None                       # taps are not content
    assert dict(world.rows("SELECT batch_id,tenant_slug FROM bot_batch")) == {album: "demo", later: "other"}

    world.clock.advance(seconds=11)
    report = world.gw.pump()
    assert report.assets == 3                                                # three photos, none for the voice
    assert {a[1] for a in assets(world)} == {"demo"} and len(assets(world)) == 3
    texts = [m["text"] for m in world.io.sent if "Принято" in m["text"] or "Прийнято" in m["text"] or "Записала" in m["text"]]
    assert any("Прийнято файлів: 3" in t for t in texts)                     # demo membership speaks Ukrainian
    assert any("Записала подпись. Голосовое записала." in t for t in texts)  # other membership speaks Russian
    world.clock.advance(minutes=2)
    world.gw.pump()
    assert dict(world.rows("SELECT batch_id,state FROM bot_batch")) == {album: "ready", later: "collecting"}
    count = len(world.io.sent)
    for update in (message(21, MULTI, photo="a2", group="G"), message(26, MULTI, text="тільки в канал")):
        assert world.post(update).detail == "duplicate"
    world.gw.pump()
    assert len(world.io.sent) == count and len(assets(world)) == 3


def test_a_late_album_part_reopens_a_ready_batch_unless_the_curator_took_it(world):
    world.post(message(1, SINGLE, photo="a1", group="G"))
    world.clock.advance(minutes=46)
    world.gw.pump()
    [(batch, state)] = world.rows("SELECT batch_id,state FROM bot_batch")
    assert state == "ready"
    world.post(message(2, SINGLE, photo="a2", group="G"))
    assert world.rows("SELECT state FROM bot_batch") == [("collecting",)] and batch_ids(world)[2] == batch
    world.clock.advance(minutes=2)
    world.gw.pump()
    world.store.db.execute("UPDATE bot_batch SET claimed_at=? WHERE batch_id=?", ("2026-11-04T11:00:00.000000Z", batch))
    world.store.db.commit()
    world.post(message(3, SINGLE, photo="a3", group="G"))
    assert batch_ids(world)[3] != batch                                     # claimed: a late part cannot join it


def test_a_viewer_gets_no_batch_and_a_stranger_leaves_no_trace(world):
    world.post(message(1, VIEWER, photo="v1"))
    world.post(message(2, 999, photo="x"))
    assert world.rows("SELECT COUNT(*) FROM bot_batch")[0][0] == 0
    assert world.rows("SELECT user FROM (SELECT tg_user_id AS user FROM ingress_update)") == [(VIEWER,)]


def test_a_broken_update_is_recorded_and_does_not_block_the_next_ones(world, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")
    original = world.gw.ingress.assign
    monkeypatch.setattr(world.gw.ingress, "assign", lambda row, *a, **k: explode() if row.update_id == 1 else original(row, *a, **k))
    world.post(message(1, SINGLE, photo="p1"))
    world.post(message(2, SINGLE, photo="p2"))
    rows = world.rows("SELECT update_id,processed_at IS NOT NULL,process_error,batch_id IS NOT NULL FROM ingress_update ORDER BY update_id")
    assert rows == [(1, 1, "RuntimeError: boom", 0), (2, 1, None, 1)]


# --- restart ---------------------------------------------------------------------------------------------------

def test_window_updates_survive_restart_and_replay_after_exit(world, monkeypatch):
    window = world.window()
    world.clock.now = window.start + timedelta(minutes=10)
    monkeypatch.setattr(world.gw, "process_pending", lambda: 0)             # the process dies before it does the second phase
    for update in (message(1, SINGLE, photo="s1"), message(2, SINGLE, text="підпис"),
                   message(3, MULTI, photo="a1", group="G"), message(4, MULTI, photo="a2", group="G"), message(5, MULTI, voice="v1")):
        world.clock.advance(seconds=1)
        assert world.post(update).detail == "stored"
    assert world.rows("SELECT COUNT(*) FROM ingress_update WHERE processed_at IS NULL")[0][0] == 5
    world.store.db.close()                                                  # the process is gone

    store = Store(world.path)                                               # a new process, same database file
    io = FakeTelegramIO(files={(BOT, "s1"): b"1", (BOT, "a1"): b"2", (BOT, "a2"): b"3"})
    gw = build_gateway(store, world.tenants, io, world.clock, world.media_dir)
    gw.start()
    inside = gw.pump()
    assert inside.processed == 5 and inside.windowed == [BOT]
    assert io.calls == []                                                   # replayed inside the window: still silent
    assert store.db.execute("SELECT COUNT(*) FROM asset").fetchone()[0] == 0
    assert dict(store.db.execute("SELECT update_id,batch_id IS NOT NULL FROM ingress_update").fetchall()) == {1: 1, 2: 1, 3: 1, 4: 1, 5: 1}

    world.clock.now = window.end + timedelta(minutes=1)                     # after the window: catch up, once
    after = gw.pump()
    assert after.assets == 1                                                # Ivanka's photo; the other two wait for a tenant
    by_chat = {m["chat_id"]: m for m in io.sent}                            # one summary for her, one question for the other
    assert len(io.sent) == 2 and set(by_chat) == {SINGLE, MULTI}
    assert "Прийнято файлів: 1" in by_chat[SINGLE]["text"] and "Записала підпис." in by_chat[SINGLE]["text"]
    assert by_chat[MULTI]["buttons"]
    nonce = store.db.execute("SELECT nonce FROM bot_choice WHERE tenant_slug='other'").fetchone()[0]
    gw.ingest(BOT, json.dumps(tap(6, MULTI, "tc:" + nonce)).encode())
    assert gw.pump().assets == 2
    assert store.db.execute("SELECT COUNT(*) FROM asset").fetchone()[0] == 3
    first_round = len(io.sent)
    gw.pump()
    gw.start()
    gw.pump()
    assert len(io.sent) == first_round and store.db.execute("SELECT COUNT(*) FROM asset").fetchone()[0] == 3
    store.db.close()


def test_a_window_that_opens_between_two_downloads_stops_the_second(world):
    window = world.window()
    world.clock.now = window.start - timedelta(hours=1)
    for n in (1, 2, 3):
        world.io.files[(BOT, f"p{n}")] = b"x"
        world.post(message(n, SINGLE, photo=f"p{n}"))
    world.clock.now = window.start - timedelta(seconds=30)
    world.io.observe = lambda call: setattr(world.clock, "now", window.start + timedelta(minutes=1)) if call == "download" else None
    report = world.gw.pump()
    assert report.assets == 1 and len(assets(world)) == 1                  # the window opened after the first file
    world.io.observe = None
    world.gw.pump()
    assert sum(c[0] == "download" for c in world.io.calls) == 1            # and nothing more is fetched inside it
    world.clock.now = window.end + timedelta(minutes=1)
    assert world.gw.pump().assets == 2 and len(assets(world)) == 3         # after it the rest follows, no file twice


def test_a_restart_in_the_middle_of_a_download_makes_no_second_asset(world):
    """The process died after it saved the Asset and before it linked the update: the next run only links."""
    world.io.files[(BOT, "p1")] = b"jpeg"
    world.post(message(1, SINGLE, photo="p1"))
    path = world.media_dir / "demo" / f"{BOT}-1.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"jpeg")
    world.store.add_asset(Asset(id=asset_id(BOT, 1), tenant_slug="demo", source=str(path), kind="photo", width=1080, height=1350))
    report = world.gw.pump()
    assert report.assets == 0 and len(assets(world)) == 1
    assert world.rows("SELECT asset_id FROM ingress_update") == [(asset_id(BOT, 1),)]
    assert not any(c[0] == "download" for c in world.io.calls)


# --- files -----------------------------------------------------------------------------------------------------

def test_asset_carries_the_file_and_its_telegram_metadata(world):
    world.io.files[(BOT, "clip")] = b"mp4-bytes"
    world.post(message(1, SINGLE, video="clip"))
    world.gw.pump()
    [row] = world.rows("SELECT data FROM asset")
    asset = Asset.model_validate_json(row[0])
    assert (asset.kind, asset.width, asset.height, asset.duration, asset.size) == ("video", 1080, 1920, 12.0, 9)
    assert asset.source.endswith(f"demo/{BOT}-1.mp4") and asset.sha256 and asset.tenant_slug == "demo"
    assert asset.id == asset_id(BOT, 1)
    assert asset.origin == "bot"  # PLAN 4: the library tells a bot upload from an import, an archive or a history row


def test_a_file_over_the_bot_api_limit_is_refused_once_and_the_person_is_told(world):
    world.post(message(1, SINGLE, video="big", size=25 * 1024 * 1024))
    world.gw.pump()
    world.gw.pump()
    assert not any(c[0] == "download" for c in world.io.calls) and assets(world) == []
    assert world.rows("SELECT media_error FROM ingress_update") == [("too_large",)]
    [told] = [m["text"] for m in world.io.sent]
    assert "20 МБ" in told


@pytest.mark.parametrize("error", [ConnectionError("reset"), DownloadRejected("download: HTTP 404", code=404)])
def test_a_failed_download_is_retried_later_and_not_in_a_loop(world, error):
    world.io.files[(BOT, "p1")] = b"jpeg"
    world.io.failures.append(error)
    world.post(message(1, SINGLE, photo="p1"))
    world.gw.pump()
    world.gw.pump()
    assert sum(c[0] == "download" for c in world.io.calls) == 1 and assets(world) == []
    world.clock.advance(seconds=61)
    world.gw.pump()
    assert sum(c[0] == "download" for c in world.io.calls) == 2 and len(assets(world)) == 1


def test_parse_reads_the_biggest_photo_and_ignores_what_the_factory_cannot_use():
    update = message(1, SINGLE, photo="big", group=777, caption="підпис")
    parsed = parse_update(update)
    assert (parsed.file.file_id, parsed.file.width, parsed.media_group_id, parsed.text) == ("big", 1080, "777", "підпис")
    document = message(2, SINGLE, caption="x")
    document["message"]["document"] = {"file_id": "d", "mime_type": "application/pdf"}
    assert parse_update(document).file is None and parse_update(document).kind.value == "text"
    document["message"]["document"] = {"file_id": "d", "mime_type": "video/quicktime"}
    assert parse_update(document).file.kind == "video"
    bot = message(3, SINGLE, text="x")
    bot["message"]["from"]["is_bot"] = True
    assert parse_update(bot) is None and parse_update({"update_id": True, "message": {}}) is None and parse_update([]) is None
    assert parse_update(message(4, SINGLE)) is None                          # no text, no file
