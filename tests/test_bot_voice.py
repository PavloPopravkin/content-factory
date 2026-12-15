from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from botkit import BOT, MULTI, SECRET, SINGLE, build_gateway, message, nonce_of, tap, world
from content_factory.bot.gateway import Gateway
from content_factory.bot.ingress import asset_id
from content_factory.bot.sessions import BatchState
from content_factory.bot.telegram_io import HttpTelegramIO
from content_factory.bot.voice import LocalWhisper
from content_factory.library.catalog import available_assets
from content_factory.media.qa import DeadlineExceeded, ProviderError

FINISHED = "Збір матеріалів завершено. Готую пост."
UNREADABLE = "Не вдалося розшифрувати голосове. Продовжую без нього."


@pytest.mark.parametrize("attachment", ["voice", "audio"])
def test_real_ogg_download_and_multipart_transcription(world, attachment):
    voice = (Path(__file__).parent / "fixtures" / "voice.ogg").read_bytes()
    assert voice.startswith(b"OggS")
    stub_transcript = "Тестова відповідь сервера."
    calls = []

    def fake_http(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        match request.url.host, request.method, request.url.path:
            case "telegram.invalid", "POST", "/botfixture-token/getFile":
                assert json.loads(request.content) == {"file_id": "v1"}
                return httpx.Response(200, json={"ok": True, "result": {
                    "file_path": "voice/demo.ogg", "file_size": len(voice)}})
            case "telegram.invalid", "GET", "/file/botfixture-token/voice/demo.ogg":
                return httpx.Response(200, content=voice)
            case "whisper.invalid", "POST", "/inference":
                assert "/botfixture-token/sendMessage" in calls
                message_bytes = f'Content-Type: {request.headers["content-type"]}\r\n\r\n'.encode() + request.content
                multipart = BytesParser(policy=policy.default).parsebytes(message_bytes)
                parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                         for p in multipart.iter_parts()}
                assert parts == {"language": b"auto", "response_format": b"json", "temperature": b"0", "file": voice}
                if attachment == "audio" and calls.count("/inference") == 1:
                    return httpx.Response(503)
                return httpx.Response(200, json={"text": f" {stub_transcript} "})
            case "telegram.invalid", "POST", "/botfixture-token/sendMessage":
                assert json.loads(request.content)["text"] == FINISHED
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 41}})
        pytest.fail(f"unexpected fake request {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(fake_http)) as client:
        io = HttpTelegramIO(client, lambda _: "fixture-token", base_url="http://telegram.invalid")
        whisper = LocalWhisper(client, "http://whisper.invalid:8178")
        world.gw = Gateway(world.store, world.tenants, io, secrets=lambda _: SECRET,
                           media_dir=world.media_dir, clock=world.clock, transcriber=whisper)
        update = message(1, SINGLE, voice="v1", caption="Підпис")
        update["message"][attachment] = update["message"].pop("voice")
        world.post(update)
        batch = world.gw.sessions.current(BOT, SINGLE)
        world.post(message(2, SINGLE, text=" Готово "))
        report = world.gw.pump()
        if attachment == "audio":
            assert report.assets == 0
            assert world.gw.ingress.batch_notes("demo", batch.batch_id) is None
            assert world.gw.pump().assets == 0
            world.clock.advance(seconds=61)
            report = world.gw.pump()
        assert report.assets == 1
        assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
        assert world.gw.ingress.batch_notes("demo", batch.batch_id) == f"Підпис\n\n{stub_transcript}"
        assert world.gw.ingress.batch_notes("other", batch.batch_id) == ""
        asset = world.store.get_asset("demo", asset_id(BOT, 1))
        assert asset.kind == "voice"
        assert asset.transcript == stub_transcript
        assert asset.sha256 == hashlib.sha256(voice).hexdigest()
        assert Path(asset.source).read_bytes() == voice
        assert available_assets(world.store, "demo") == []
        assert world.gw.pump().assets == 0
        assert calls.count("/botfixture-token/getFile") == 1
        assert calls.count("/file/botfixture-token/voice/demo.ogg") == 1
        assert calls.count("/botfixture-token/sendMessage") == 1
        assert calls.count("/inference") == (2 if attachment == "audio" else 1)


def test_undecodable_voice_is_rejected_without_retry(world):
    calls = []

    def reject_audio(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"error": "FFmpeg conversion failed."})

    with httpx.Client(transport=httpx.MockTransport(reject_audio)) as client:
        world.gw.transcriber = LocalWhisper(client, "http://whisper.invalid")
        world.io.files[(BOT, "broken")] = b"invalid audio"
        world.post(message(1, SINGLE, voice="broken", caption="Інструкція"))
        batch = world.gw.sessions.current(BOT, SINGLE)
        report = world.gw.pump()
        assert report.assets == 0
        assert world.rows("SELECT media_error FROM ingress_update") == [("invalid_audio",)]
        assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Інструкція"
        assert [m["text"] for m in world.io.sent] == [UNREADABLE]
        world.clock.advance(seconds=61)
        assert world.gw.pump().assets == 0
        assert calls == ["/inference"]
        assert sum(UNREADABLE in m["text"] for m in world.io.sent) == 1


@pytest.mark.parametrize("error", [ProviderError, DeadlineExceeded])
def test_transcription_stops_after_three_attempts_across_restarts(world, error):
    class BrokenTranscriber:
        def __init__(self):
            self.attempts = []

        def transcribe(self, audio, lease):
            self.attempts.append(world.clock())
            raise error("test failure")

    whisper = BrokenTranscriber()
    world.gw.transcriber = whisper
    world.io.files[(BOT, "v1")] = b"voice bytes"
    world.io.files[(BOT, "p1")] = b"photo bytes"
    world.post(message(1, SINGLE, voice="v1", caption="Інструкція"))
    world.post(message(2, SINGLE, photo="p1"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(3, SINGLE, text="готово"))
    started = world.clock()

    world.gw.pump()
    assert len(whisper.attempts) == 1
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) is None
    photo = world.rows("SELECT data FROM asset WHERE id=?", asset_id(BOT, 2))[0][0]
    assert "transcript" not in json.loads(photo)

    for delay, count in [(60, 2), (120, 3)]:
        world.gw = build_gateway(world.store, world.tenants, world.io, world.clock, world.media_dir)
        world.gw.transcriber = whisper
        world.gw.start()
        world.clock.advance(seconds=delay - 1)
        world.gw.pump()
        assert len(whisper.attempts) == count - 1
        world.clock.advance(seconds=1)
        world.gw.pump()
        assert len(whisper.attempts) == count

    assert [(at - started).total_seconds() for at in whisper.attempts] == [0, 60, 180]
    assert world.rows(
        "SELECT voice_attempts, media_error, asset_id, voice_retry_at FROM ingress_update WHERE update_id=1"
    ) == [(3, "transcription_failed", None, None)]
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Інструкція"
    world.clock.advance(minutes=10)
    world.gw.pump()
    assert len(whisper.attempts) == 3
    assert [m["text"] for m in world.io.sent] == [FINISHED, UNREADABLE]


def test_done_with_no_batch_and_during_shabbat(world):
    world.post(message(1, SINGLE, text="готово"))
    assert world.gw.sessions.current(BOT, SINGLE) is None
    window = world.window()
    world.clock.now = window.start
    world.post(message(2, SINGLE, text="Матеріали до поста"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(3, SINGLE, text="ГОТОВО"))
    world.clock.advance(seconds=1)
    world.post(message(4, SINGLE, text="Іще одна деталь"))
    assert world.gw.pump().windowed == [BOT]
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.COLLECTING
    world.clock.now = window.end
    world.gw.pump()
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Матеріали до поста\n\nІще одна деталь"
    assert [m["text"] for m in world.io.sent] == [FINISHED]


def test_done_before_tenant_selection_closes_after_choice(world):
    world.io.files[(BOT, "p1")] = b"photo bytes"
    world.post(message(1, MULTI, photo="p1", caption="Перший матеріал"))
    batch = world.gw.sessions.current(BOT, MULTI)
    world.post(message(2, MULTI, text="готово"))
    world.gw.pump()
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.CHOOSING
    world.post(tap(3, MULTI, "tc:" + nonce_of(world, "demo")))
    world.gw.pump()
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Перший матеріал"
    replies = [m["text"] for m in world.io.sent]
    assert sum(FINISHED in reply for reply in replies) == 1
    assert all("Прийнято файлів" not in reply for reply in replies)
