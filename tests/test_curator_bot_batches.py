import json
from functools import partial
import shutil
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
import yaml

from botkit import BOT, SINGLE, build_gateway, message, world
from content_factory import cli
from content_factory.bot.ingress import MEDIA_DOWNLOAD_UNAVAILABLE, MEDIA_NOT_FOUND_LIMIT, asset_id
from content_factory.bot.sessions import BatchState
from content_factory.bot.telegram_io import DownloadRejected
from content_factory.bot.texts import text
from content_factory.curator import BOT_BATCH_MEDIA_LIMIT
from content_factory.curator.batches import MAX_BOT_ATTEMPTS, enqueue_ready_batches
from content_factory.curator.runner import CuratorRunner, slot_id_for
from content_factory.media.qa import Transcript
from content_factory.scheduler import mirror_drafts
from postiz_fake import FakePostiz
from test_curator_runner import DEMO_DIR, jailed, needs_bwrap


TRANSCRIPT = "Волонтери зібрали теплі ковдри для притулку."


class StubWhisper:
    def transcribe(self, audio, lease):
        assert audio.read_bytes() == b"OggS voice fixture"
        return Transcript(TRANSCRIPT, "test")


def configure(tmp_path, world, monkeypatch, *, repeat=1, retry_repeat=None, reject_first=False):
    tenant_dir = tmp_path / "tenants" / "demo"
    tenant_dir.mkdir(parents=True)
    tenant = world.tenants["demo"]
    tenant.schedule.hours = ("14:00", "15:00")
    (tenant_dir / "tenant.yaml").write_text(json.dumps(tenant.model_dump(mode="json", by_alias=True)))
    shutil.copyfile(DEMO_DIR / "policy.md", tenant_dir / "policy.md")
    command, mounts = jailed(tmp_path, f"""
from pathlib import Path
doc = json.loads(Path("input/input.json").read_text())
assert "at most one slot" in sys.stdin.read()
assert not Path({str(world.path)!r}).exists()
assert doc["notes"] == {TRANSCRIPT!r}
assert doc["tenant"]["schedule"]["hours"] == ["14:00", "15:00"]
asset, = doc["assets"]
assert asset["kind"] == "photo"
assert (Path("input") / asset["file"]).read_bytes() == b"test photo"
proposal = dict(kind="post", at="2026-11-04T14:00:00+02:00", channels=["demo-feed"],
                caption=doc["notes"], claims=[], media=[asset["id"]], rationale="Source: voice transcript")
retry = ":attempt:" in doc["batch_key"]
if {reject_first!r} and not retry:
    proposal["at"] = "2026-11-03T14:00:00+02:00"
print(json.dumps(dict(version=2, slots=[proposal] * ({retry_repeat or repeat} if retry else {repeat}))))
""")
    (tenant_dir / "curator.yaml").write_text(yaml.safe_dump({
        "command": command, "sandbox": "bwrap", "sandbox_ro_paths": mounts, "max_attempts": 1,
        "timeout_s": 15, "heartbeat_s": 0.1, "lease_s": 3,
    }))
    monkeypatch.setattr(cli, "CuratorRunner", partial(CuratorRunner, clock=world.clock))

    def drain():
        return CliRunner().invoke(cli.app, ["--db", str(world.path), "--tenants-root", str(tenant_dir.parent),
                                            "curator", "drain", "--tenant", "demo"])
    return drain


def close_batch(world):
    world.io.files[(BOT, "p1")] = b"test photo"
    world.io.files[(BOT, "v1")] = b"OggS voice fixture"
    world.post(message(1, SINGLE, photo="p1"))
    world.post(message(2, SINGLE, voice="v1"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(3, SINGLE, text="Готово"))
    assert world.gw.pump().assets == 1
    assert world.gw.sessions.batch(batch.batch_id).state == BatchState.READY
    return batch.batch_id


@needs_bwrap
def test_closed_bot_batch_reaches_the_postiz_showcase(tmp_path, world, monkeypatch, client, respx_mock):
    drain = configure(tmp_path, world, monkeypatch)
    host_media = tmp_path / "host-media"
    monkeypatch.setenv("CF_CURATOR_BOT_MEDIA_DIR", str(host_media))
    batch_id = close_batch(world)
    waiting = drain()
    assert waiting.exit_code == 0, waiting.output
    assert "enqueued=0" in waiting.output
    assert world.gw.sessions.batch(batch_id).claimed_at is None

    world.gw.transcriber = StubWhisper()
    assert world.gw.pump().assets == 1
    world.media_dir.rename(host_media)
    result = drain()
    assert result.exit_code == 0, result.output
    assert "enqueued=1" in result.output
    assert world.gw.sessions.batch(batch_id).claimed_at is not None
    slot, = world.store.slots("demo")
    assert slot.id == slot_id_for("demo", f"bot:{batch_id}", 0)
    assert slot.media_ids == [asset_id(BOT, 1)]
    assert slot.caption == TRANSCRIPT
    assert slot.kind == "post" and slot.at.isoformat() == "2026-11-04T12:00:00+00:00"
    assert slot.approved_version is None and world.store.deliveries("demo") == []

    again = drain()
    assert again.exit_code == 0, again.output
    assert "enqueued=0" in again.output
    assert world.store.slots("demo") == [slot]
    assert world.rows("SELECT state FROM curator_job") == [("done",)]
    assert world.rows("SELECT count(*) FROM curator_run") == [(1,)]

    host_media.rename(world.media_dir)  # use the bot's view of the shared volume when mirroring
    tenant = world.tenants["demo"]
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    monkeypatch.setenv(channel.secret_ref, "fake-key")
    monkeypatch.setenv("CF_POSTIZ_URL", "https://postiz.test")
    fake = FakePostiz(respx_mock, {channel.external_id: "telegram"}, world.clock())
    report = mirror_drafts(world.store, tenant, client=client, clock=world.clock)
    assert report.synced == 1
    draft, = fake.posts.values()
    assert draft["state"] == "DRAFT" and draft["content"] == f"<p>{TRANSCRIPT}</p>"
    assert len(draft["image"]) == 1
    assert fake.workflows == [] and world.store.deliveries("demo") == []


@needs_bwrap
def test_drain_refuses_multiple_proposals_for_one_bot_batch(tmp_path, world, monkeypatch):
    drain = configure(tmp_path, world, monkeypatch, repeat=2)
    close_batch(world)
    world.gw.transcriber = StubWhisper()
    world.gw.pump()
    result = drain()
    assert result.exit_code == 1
    assert "a bot batch can propose at most one slot" in result.output
    assert world.store.slots("demo") == []


@needs_bwrap
@pytest.mark.parametrize("bad_proposal", ["failed", "rejected"])
def test_bot_batch_retries_with_a_new_job_and_keeps_its_original_slot_id(tmp_path, world, monkeypatch, bad_proposal):
    drain = configure(tmp_path, world, monkeypatch, repeat=2 if bad_proposal == "failed" else 1,
                      retry_repeat=1, reject_first=bad_proposal == "rejected")
    batch_id = close_batch(world)
    world.gw.transcriber = StubWhisper()
    world.gw.pump()
    first = drain()
    assert first.exit_code == 1, first.output
    assert world.store.slots("demo") == []
    assert world.rows("SELECT state FROM curator_job") == [("failed" if bad_proposal == "failed" else "done",)]
    second = drain()
    assert second.exit_code == 0, second.output
    assert "enqueued=1" in second.output
    assert world.rows("SELECT batch_key FROM curator_job ORDER BY batch_key") == [
        (f"bot:{batch_id}",), (f"bot:{batch_id}:attempt:2",)]
    slot, = world.store.slots("demo")
    assert slot.id == slot_id_for("demo", f"bot:{batch_id}", 0)
    assert slot.approved_version is None
    assert "enqueued=0" in drain().output and world.store.slots("demo") == [slot]


@needs_bwrap
def test_exhausted_bot_batch_is_visible_and_stops_retrying(tmp_path, world, monkeypatch):
    drain = configure(tmp_path, world, monkeypatch, repeat=2)
    batch_id = close_batch(world)
    world.gw.transcriber = StubWhisper()
    world.gw.pump()
    for _ in range(MAX_BOT_ATTEMPTS):
        result = drain()
        assert result.exit_code == 1 and "enqueued=1" in result.output
    assert f"bot batch {batch_id} failed" in result.output
    assert world.rows("SELECT curator_outcome FROM bot_batch WHERE batch_id=?", batch_id) == [("failed",)]
    assert world.rows("SELECT count(*) FROM event_log WHERE tenant_slug='demo' AND event='bot_batch_failed'") == [(1,)]
    assert "enqueued=0" in drain().output
    assert world.rows("SELECT count(*) FROM curator_job") == [(MAX_BOT_ATTEMPTS,)]
    assert world.store.slots("demo") == []


@needs_bwrap
@pytest.mark.parametrize("voice_only", [False, True])
def test_closed_bot_batch_without_visual_media_is_closed_with_a_reason(tmp_path, world, monkeypatch, voice_only):
    drain = configure(tmp_path, world, monkeypatch)
    if voice_only:
        world.io.files[(BOT, "v1")] = b"OggS voice fixture"
        world.gw.transcriber = StubWhisper()
        world.post(message(1, SINGLE, voice="v1"))
    else:
        world.post(message(1, SINGLE, text="Сьогодні роздали 40 наборів"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(2, SINGLE, text="Готово"))
    world.clock.advance(minutes=46)
    world.gw.pump()
    for _ in range(2):
        result = drain()
        assert result.exit_code == 0, result.output
        assert "enqueued=0" in result.output
    assert world.gw.sessions.batch(batch.batch_id).claimed_at is not None
    assert world.rows("SELECT curator_outcome FROM bot_batch WHERE batch_id=?", batch.batch_id) == [("skipped",)]
    assert world.rows("""SELECT json_extract(details,'$.reason') FROM event_log
                         WHERE tenant_slug='demo' AND event='bot_batch_skipped'""") == [("no usable photo or video",)]
    assert world.rows("SELECT count(*) FROM curator_job") == [(0,)]


@pytest.mark.parametrize("extra", [0, 1])
def test_curator_does_not_truncate_a_collection_above_its_media_limit(world, extra):
    enqueued = []

    def enqueue(_key, media, *, notes):
        enqueued.append((media, notes))
        return "queued"

    runner = SimpleNamespace(tenant=world.tenants["demo"], store=world.store, clock=world.clock, enqueue=enqueue)
    for i in range(1, BOT_BATCH_MEDIA_LIMIT + extra + 1):
        world.io.files[(BOT, str(i))] = b"photo"
        world.post(message(i, SINGLE, photo=str(i)))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(BOT_BATCH_MEDIA_LIMIT + extra + 1, SINGLE, text="Готово"))
    world.gw.pump()
    queued = enqueue_ready_batches(runner, on_error=pytest.fail)
    assert world.rows("SELECT count(asset_id) FROM ingress_update WHERE batch_id=?", batch.batch_id) == [
        (BOT_BATCH_MEDIA_LIMIT + extra,)]
    if extra:
        assert queued == enqueued == []
        assert world.rows("SELECT curator_outcome FROM bot_batch WHERE batch_id=?", batch.batch_id) == [("skipped",)]
    else:
        assert queued == ["queued"] and enqueued == [([asset_id(BOT, i) for i in range(1, BOT_BATCH_MEDIA_LIMIT + 1)], "")]


def test_persistent_missing_media_is_bounded_across_restarts_without_a_partial_draft(world, monkeypatch):
    world.io.files[(BOT, "good")] = b"photo"
    original_download = world.io.download
    missing_attempts = []

    def download(bot_id, file_id, dest, **kwargs):
        if file_id == "missing":
            missing_attempts.append(file_id)
            raise DownloadRejected("download: HTTP 404", code=404)
        return original_download(bot_id, file_id, dest, **kwargs)

    monkeypatch.setattr(world.io, "download", download)
    world.post(message(1, SINGLE, photo="good", caption="Важлива примітка"))
    world.post(message(2, SINGLE, photo="missing"))
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.gw.pump()
    for completed in range(1, MEDIA_NOT_FOUND_LIMIT):
        world.clock.advance(seconds=3)
        world.gw = build_gateway(world.store, world.tenants, world.io, world.clock, world.media_dir)
        world.gw.start()
        world.gw.pump()
        assert len(missing_attempts) == completed
        world.clock.advance(seconds=58)
        world.gw.pump()
        assert len(missing_attempts) == completed + 1

    world.post(message(3, SINGLE, text="Готово"))
    world.clock.advance(minutes=2)
    world.gw.pump()

    assert len(missing_attempts) == MEDIA_NOT_FOUND_LIMIT
    assert world.rows("SELECT asset_id,media_error FROM ingress_update WHERE batch_id=? ORDER BY update_id",
                      batch.batch_id) == [(asset_id(BOT, 1), None), (None, MEDIA_DOWNLOAD_UNAVAILABLE)]
    assert world.gw.ingress.batch_notes("demo", batch.batch_id) == "Важлива примітка"
    replies = "\n".join(m["text"] for m in world.io.sent)
    refused = text("uk", "media_refused", reason=text("uk", MEDIA_DOWNLOAD_UNAVAILABLE))
    assert replies.count(refused) == 1 and text("uk", "batch_media_failed") in replies
    assert text("uk", "batch_finished") not in replies
    runner = SimpleNamespace(tenant=world.tenants["demo"], store=world.store, clock=world.clock,
                             enqueue=lambda *args, **kwargs: pytest.fail("partial draft queued"))
    assert enqueue_ready_batches(runner, on_error=pytest.fail) == []
    assert world.rows("SELECT curator_outcome FROM bot_batch WHERE batch_id=?", batch.batch_id) == [("skipped",)]


@pytest.mark.parametrize("too_large", [False, True])
def test_terminal_media_refusal_notifies_the_author_and_prevents_partial_drafts(world, too_large):
    world.io.files[(BOT, "good")] = b"photo"
    world.post(message(1, SINGLE, photo="good"))
    bad = message(2, SINGLE, photo="bad")
    if too_large:
        bad["message"]["photo"][-1]["file_size"] = 25 * 1024 * 1024
    world.post(bad)
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.gw.pump()
    world.post(message(3, SINGLE, text="Готово"))
    world.gw.pump()

    replies = "\n".join(m["text"] for m in world.io.sent)
    reason = text("uk", "file_too_large", mb=20) if too_large else text("uk", MEDIA_DOWNLOAD_UNAVAILABLE)
    assert text("uk", "media_refused", reason=reason) in replies
    assert text("uk", "batch_media_failed") in replies and text("uk", "batch_finished") not in replies
    assert world.rows("SELECT count(asset_id) FROM ingress_update WHERE batch_id=?", batch.batch_id) == [(1,)]
    runner = SimpleNamespace(tenant=world.tenants["demo"], store=world.store, clock=world.clock,
                             enqueue=lambda *args, **kwargs: pytest.fail("partial draft queued"))
    assert enqueue_ready_batches(runner, on_error=pytest.fail) == []
    assert world.rows("SELECT curator_outcome FROM bot_batch WHERE batch_id=?", batch.batch_id) == [("skipped",)]

    world.post(message(4, SINGLE, photo="good"))
    assert world.gw.sessions.current(BOT, SINGLE).batch_id != batch.batch_id


@pytest.mark.parametrize("curator_first", [False, True])
def test_oversized_collection_stays_blocked_if_one_file_is_rejected(world, curator_first):
    for i in range(1, BOT_BATCH_MEDIA_LIMIT + 1):
        world.io.files[(BOT, str(i))] = b"photo"
        world.post(message(i, SINGLE, photo=str(i)))
    big = message(BOT_BATCH_MEDIA_LIMIT + 1, SINGLE, video="big", size=25 * 1024 * 1024)
    world.post(big)
    batch = world.gw.sessions.current(BOT, SINGLE)
    world.post(message(BOT_BATCH_MEDIA_LIMIT + 2, SINGLE, text="Готово"))
    runner = SimpleNamespace(tenant=world.tenants["demo"], store=world.store, clock=world.clock,
                             enqueue=lambda *args, **kwargs: pytest.fail("partial draft queued"))
    if curator_first:
        world.gw.sessions.close(batch, world.clock())
        assert enqueue_ready_batches(runner, on_error=pytest.fail) == []
    world.gw.pump()
    assert enqueue_ready_batches(runner, on_error=pytest.fail) == []
    assert world.rows("SELECT count(asset_id),count(media_error) FROM ingress_update WHERE batch_id=?",
                      batch.batch_id) == [(BOT_BATCH_MEDIA_LIMIT, 1)]
    assert world.rows("""SELECT json_extract(details,'$.reason') FROM event_log
                         WHERE tenant_slug='demo' AND event='bot_batch_skipped'""") == [("batch_media_limit",)]
