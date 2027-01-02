from datetime import timedelta
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path

import httpx
import pytest

import botkit
from botkit import BOT, MULTI, SECRET, SINGLE, build_gateway, message, nonce_of, tap
from content_factory.bot.gateway import Gateway
from content_factory.bot.ingress import asset_id
from content_factory.bot.sessions import BatchState
from content_factory.bot.telegram_io import HttpTelegramIO, Rejected
from content_factory.bot.voice import InvalidAudio, LocalSpeech
from content_factory.library.catalog import available_assets
from content_factory.media.qa import DeadlineExceeded, Lease, ProviderError, Transcript, _MAX_ANSWER
from content_factory.models import Asset
from content_factory.storage import Store

world = botkit.world
FINISHED = "Збір матеріалів завершено. Готую пост."
UNREADABLE = "Не вдалося розшифрувати голосове. Продовжую без нього."
NOT_DOWNLOADED = "Не вдалося завантажити голосове. Надішліть його ще раз."


@pytest.mark.parametrize("retry_after", [1, 20])  # final refusal before or after the usual acknowledgement
def test_telegram_refusal_of_voice_is_reported_once(world, retry_after):
    world.gw.transcriber = object()  # no file ever reaches transcription
    update = message(1, SINGLE, voice="gone")
    world.post(update)
    world.io.failures.append(Rejected("slow down", code=429, retry_after=retry_after))
    world.gw.pump()
    assert not world.io.sent
    assert world.rows("SELECT media_error FROM ingress_update") == [(None,)]

    world.gw = build_gateway(world.store, world.tenants, world.io, world.clock, world.media_dir)
    world.gw.transcriber = object()
    world.gw.pump()
    assert len(world.io.calls) == 1
    world.clock.advance(seconds=retry_after + 1)
    world.gw.pump()  # Telegram now refuses the file permanently
    assert world.post(update).detail == "duplicate"
    world.clock.advance(minutes=1)
    world.gw.pump()
    assert world.rows("SELECT media_error FROM ingress_update") == [("voice_download_failed",)]
    replies = [m["text"] for m in world.io.sent]
    assert replies == [NOT_DOWNLOADED]


def test_restart_without_transcriber_does_not_acknowledge_a_rejected_voice(world):
    world.gw.transcriber = object()
    world.post(message(1, SINGLE, voice="gone"))
    world.gw.pump()
    world.gw = build_gateway(world.store, world.tenants, world.io, world.clock, world.media_dir)
    world.clock.advance(seconds=11)
    world.gw.pump()
    assert [m["text"] for m in world.io.sent] == [NOT_DOWNLOADED]


def test_saved_voice_does_not_confirm_a_later_rejected_one(world):
    world.gw.transcriber = object()
    world.post(message(1, SINGLE, voice="saved"))
    audio = world.media_dir / "demo" / f"{BOT}-1.ogg"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"voice bytes")
    world.store.add_asset(Asset(id=asset_id(BOT, 1), tenant_slug="demo", source=str(audio), kind="voice"))
    world.gw.pump()
    world.clock.advance(seconds=11)
    world.gw.pump()
    world.post(message(2, SINGLE, voice="gone"))
    world.clock.advance(seconds=11)
    world.io.failures.append(Rejected("slow down", code=429, retry_after=20))
    world.gw.pump()
    world.clock.advance(minutes=1)
    world.gw.pump()
    assert [m["text"] for m in world.io.sent] == ["Голосове записала.", NOT_DOWNLOADED]


def test_voice_refusal_keeps_rate_limited_caption_ack(world):
    world.gw.transcriber = object()
    world.post(message(1, SINGLE, voice="gone"))
    world.post(message(2, SINGLE, text="Підпис"))
    world.clock.advance(seconds=11)
    world.io.failures.append(Rejected("slow down", code=429, retry_after=20))  # ack, not download
    world.gw.pump()
    world.clock.advance(minutes=1)
    world.gw.pump()
    assert [m["text"] for m in world.io.sent] == [NOT_DOWNLOADED, "Записала підпис."]


def test_voice_refusal_keeps_tenant_selection_in_delayed_reply(world):
    world.gw.transcriber = object()
    world.post(message(1, MULTI, voice="gone"))
    world.post(tap(2, MULTI, "tc:" + nonce_of(world, "demo")))
    world.io.failures.append(Rejected("slow down", code=429, retry_after=20))
    world.gw.pump()
    world.clock.advance(minutes=1)
    world.gw.pump()
    assert [m["text"] for m in world.io.sent] == [NOT_DOWNLOADED, f"Гаразд, це для {world.tenants['demo'].name}."]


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
            case "speech.invalid", "POST", "/v1/audio/transcriptions":
                assert "/botfixture-token/sendMessage" in calls
                message_bytes = f'Content-Type: {request.headers["content-type"]}\r\n\r\n'.encode() + request.content
                multipart = BytesParser(policy=policy.default).parsebytes(message_bytes)
                parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                         for p in multipart.iter_parts()}
                assert parts == {"response_format": b"json", "file": voice}
                if attachment == "audio" and calls.count("/v1/audio/transcriptions") == 1:
                    return httpx.Response(503)
                return httpx.Response(200, json={"text": f" {stub_transcript} "})
            case "telegram.invalid", "POST", "/botfixture-token/sendMessage":
                assert json.loads(request.content)["text"] == FINISHED
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 41}})
        pytest.fail(f"unexpected fake request {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(fake_http)) as client:
        io = HttpTelegramIO(client, lambda _: "fixture-token", base_url="http://telegram.invalid")
        speech = LocalSpeech(client, "http://speech.invalid:8178")
        world.gw = Gateway(world.store, world.tenants, io, secrets=lambda _: SECRET,
                           media_dir=world.media_dir, clock=world.clock, transcriber=speech)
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
        assert calls.count("/v1/audio/transcriptions") == (2 if attachment == "audio" else 1)


def test_undecodable_voice_is_rejected_without_retry(world):
    calls = []

    def reject_audio(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(400, json={"error": {"message": "no sound in the file"}})

    with httpx.Client(transport=httpx.MockTransport(reject_audio)) as client:
        world.gw.transcriber = LocalSpeech(client, "http://speech.invalid")
        world.io.files[(BOT, "broken")] = b"invalid audio"
        world.post(message(1, SINGLE, voice="broken", caption="Інструкція"))
        batch = world.gw.sessions.current(BOT, SINGLE)
        report = world.gw.pump()
        assert report.assets == 0
        assert world.rows("SELECT media_error FROM ingress_update") == [("invalid_audio",)]
        assert not (world.media_dir / "demo" / f"{BOT}-1.ogg").exists()
        assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Інструкція"
        assert [m["text"] for m in world.io.sent] == [UNREADABLE]
        world.clock.advance(seconds=61)
        assert world.gw.pump().assets == 0
        assert calls == ["/v1/audio/transcriptions"]
        assert sum(UNREADABLE in m["text"] for m in world.io.sent) == 1


def speech_answer(world, answer):
    """What the client makes of one HTTP answer of the speech service."""
    lease = Lease(clock=world.clock, locations=(), deadline=world.clock() + timedelta(seconds=90))
    with httpx.Client(transport=httpx.MockTransport(lambda _: answer)) as client:
        return LocalSpeech(client, "http://speech.invalid").transcribe(Path(__file__).parent / "fixtures" / "voice.ogg", lease)


def test_a_transcript_names_the_engine_and_silence_is_empty(world):
    assert speech_answer(world, httpx.Response(200, json={"text": " Привіт "})) == Transcript("Привіт", "tinyasr")
    assert speech_answer(world, httpx.Response(200, json={"text": ""})) == Transcript("", "tinyasr")


@pytest.mark.parametrize("answer", [
    *(httpx.Response(code, json={"error": {"message": "no"}}) for code in (404, 411, 413, 500, 503)),
    httpx.Response(200, content=b"<html>"), httpx.Response(200, json={"error": {"message": "no"}}),
    httpx.Response(200, json={"text": None}), httpx.Response(400, content=b"x" * (_MAX_ANSWER + 1))])
def test_only_a_proper_400_blames_the_audio(world, answer):
    with pytest.raises(ProviderError) as caught:
        speech_answer(world, answer)
    assert not isinstance(caught.value, InvalidAudio)


def test_a_400_after_the_deadline_does_not_reject_the_audio(world):
    class Late(httpx.SyncByteStream):
        def __iter__(self):
            world.clock.advance(seconds=91)
            yield b"{}"

    with pytest.raises(DeadlineExceeded):
        speech_answer(world, httpx.Response(400, stream=Late()))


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
    audio = world.media_dir / "demo" / f"{BOT}-1.ogg"
    assert audio.read_bytes() == b"voice bytes"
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
    assert not audio.exists()
    assert Path(world.store.get_asset("demo", asset_id(BOT, 2)).source).read_bytes() == b"photo bytes"
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Інструкція"
    world.clock.advance(minutes=10)
    world.gw.pump()
    assert len(whisper.attempts) == 3
    assert [m["text"] for m in world.io.sent] == [FINISHED, UNREADABLE]


@pytest.mark.parametrize("saved", [None, "same_id", "other_id"])
def test_restart_after_last_attempt_only_removes_unclaimed_download(world, saved):
    world.gw.transcriber = object()
    world.post(message(1, SINGLE, voice="v1"))
    audio = world.media_dir / "demo" / f"{BOT}-1.ogg"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"voice bytes")
    with world.store.db:
        world.store.db.execute("UPDATE ingress_update SET voice_attempts=3 WHERE update_id=1")
    if saved:
        made = "other" if saved == "other_id" else asset_id(BOT, 1)
        world.store.add_asset(Asset(id=made, tenant_slug="demo", source=str(audio), kind="voice"))
    world.gw.pump()
    if saved == "same_id":  # crashed between add_asset and _link
        assert world.rows("SELECT asset_id,media_error FROM ingress_update") == [(asset_id(BOT, 1), None)]
        assert audio.read_bytes() == b"voice bytes"
        assert not world.io.sent
        return
    assert audio.exists() == (saved == "other_id")
    assert world.rows("SELECT media_error FROM ingress_update") == [("transcription_failed",)]
    assert [m["text"] for m in world.io.sent] == [UNREADABLE]


def test_voice_cannot_link_another_tenants_asset_on_duplicate_id(world):
    class Success:
        def transcribe(self, audio, lease):
            return Transcript("Done", "test")

    other = Asset(id=asset_id(BOT, 1), tenant_slug="other", source="https://media.test/other.ogg", kind="voice")
    world.store.add_asset(other)
    world.gw.transcriber = Success()
    world.io.files[(BOT, "v1")] = b"voice bytes"
    world.post(message(1, SINGLE, voice="v1"))
    world.gw.pump()
    world.clock.advance(seconds=11)
    world.gw.pump()
    assert world.rows("SELECT asset_id,media_error FROM ingress_update") == [(None, "asset_id_conflict")]
    assert world.store.assets("other") == [other]
    assert not (world.media_dir / "demo" / f"{BOT}-1.ogg").exists()
    assert [m["text"] for m in world.io.sent] == ["Не вдалося зберегти файл. Надішліть його ще раз."]


@pytest.mark.parametrize("linked", [False, True])
def test_late_transcription_failure_preserves_successful_asset(world, linked):
    class LateFailure:
        def transcribe(self, audio, lease):
            with Store(world.path) as other:
                other.add_asset(Asset(id=asset_id(BOT, 1), tenant_slug="demo", source=str(audio),
                                      kind="voice", transcript="Done"))
                if linked:
                    with other.db:
                        other.db.execute("UPDATE ingress_update SET asset_id=?", (asset_id(BOT, 1),))
            raise InvalidAudio("late rejection")

    world.gw.transcriber = LateFailure()
    world.io.files[(BOT, "v1")] = b"voice bytes"
    world.post(message(1, SINGLE, voice="v1"))
    world.gw.pump()
    assert world.rows("SELECT asset_id,media_error FROM ingress_update") == [(asset_id(BOT, 1), None)]
    assert Path(world.store.get_asset("demo", asset_id(BOT, 1)).source).read_bytes() == b"voice bytes"
    assert not world.io.sent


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
