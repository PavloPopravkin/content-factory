from pathlib import Path
import shutil
from threading import Event

from fastapi.testclient import TestClient
import pytest
from typer.testing import CliRunner

from botkit import BOT, SECRET, SINGLE, message, world
from content_factory.bot import app as service
from content_factory.bot.gateway import SECRET_HEADER, Gateway
from content_factory.cli import app as cli
from content_factory.storage import LockedError, Store

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/tenants/demo"


def test_service_authentication_and_lifespan_pump(world, tmp_path, monkeypatch):
    root = tmp_path / "tenants"
    for slug, tenant in world.tenants.items():
        path = root / slug / "tenant.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(tenant.model_dump_json(by_alias=True))
        shutil.copyfile(EXAMPLE / tenant.policy_file, path.parent / tenant.policy_file)
    monkeypatch.setenv("TG_TOKEN_7001", "fixture-token")
    monkeypatch.setenv("TG_SECRET_7001", SECRET)
    monkeypatch.setenv("CF_DB", str(world.path))
    monkeypatch.setenv("CF_TENANTS_ROOT", str(root))
    monkeypatch.setenv("CF_BOT_MEDIA_DIR", str(world.media_dir))
    monkeypatch.setenv("CF_TELEGRAM_API_URL", "http://telegram.invalid:8080")
    monkeypatch.setenv("CF_BOT_PUMP_INTERVAL", "0.01")
    monkeypatch.delenv("CF_TELEGRAM_CA_FILE", raising=False)
    monkeypatch.delenv("CF_SPEECH_URL", raising=False)
    monkeypatch.delenv("CF_WHISPER_URL", raising=False)

    def fake_io(client, tokens, *, base_url):
        assert base_url == "http://telegram.invalid:8080"
        assert tokens(BOT) == "fixture-token"
        return world.io

    processed = Event()
    pump = Gateway.pump

    def observe_pump(gateway):
        result = pump(gateway)
        if result.processed:
            processed.set()
        return result

    monkeypatch.setattr(service, "HttpTelegramIO", fake_io)
    monkeypatch.setattr(Gateway, "pump", observe_pump)
    with TestClient(service.app) as client:
        url = f"/cf/tg/{BOT}"
        assert client.post(url, json=message(1, SINGLE, text="ignored")).status_code == 403
        assert client.post(url, headers={SECRET_HEADER: "wrong"}, json=message(2, SINGLE, text="ignored")).status_code == 403
        assert client.post(url, headers={SECRET_HEADER: SECRET}, json=message(3, SINGLE, text="note")).status_code == 200
        assert world.rows("SELECT update_id FROM ingress_update") == [(3,)]
        assert processed.wait(timeout=5)
        assert world.rows("SELECT batch_id IS NOT NULL FROM ingress_update") == [(1,)]


def test_speech_address_falls_back_to_the_old_variable(monkeypatch):
    monkeypatch.delenv("CF_SPEECH_URL", raising=False)
    monkeypatch.delenv("CF_WHISPER_URL", raising=False)
    assert service.BotSettings.from_env().speech_url is None
    monkeypatch.setenv("CF_WHISPER_URL", "http://old.invalid:8178")
    assert service.BotSettings.from_env().speech_url == "http://old.invalid:8178"
    monkeypatch.setenv("CF_SPEECH_URL", "http://new.invalid:8178")
    assert service.BotSettings.from_env().speech_url == "http://new.invalid:8178"


def test_second_service_cannot_recover_or_pump_the_same_database(tmp_path, monkeypatch):
    db, alias = tmp_path / "factory.sqlite3", tmp_path / "alias.sqlite3"
    alias.symlink_to(db)
    starts = []
    start = Gateway.start

    def observe_start(gateway):
        starts.append(gateway.store.path)
        start(gateway)

    monkeypatch.setattr(Gateway, "start", observe_start)
    first = service.create_app(service.BotSettings(db=db))
    second = service.create_app(service.BotSettings(db=alias))
    with TestClient(first):
        with pytest.raises(LockedError, match="bot pump already running"):
            with TestClient(second):
                pytest.fail("another service started a pump for the same database")
        assert starts == [db]
    with TestClient(second):
        assert starts == [db, db]


def test_cli_binds_bot_and_adds_member_idempotently(tmp_path):
    root, db = tmp_path / "tenants", tmp_path / "factory.sqlite3"
    demo = root / "demo"
    shutil.copytree(EXAMPLE, demo)
    runner = CliRunner()
    options = ["--db", str(db), "--tenants-root", str(root)]
    bind_args = [*options, "bot", "bind", BOT, "--tenant", "demo",
                 "--token-ref", "TG_TOKEN_7001", "--secret-token-ref", "TG_SECRET_7001"]
    bind = runner.invoke(cli, bind_args)
    assert bind.exit_code == 0, bind.output
    member_args = [*options, "member", "add", "--tenant", "demo", "--tg-user-id", str(SINGLE),
                   "--display-name", "Test Member", "--language", "uk", "--role", "contributor"]
    member = runner.invoke(cli, member_args)
    assert member.exit_code == 0, member.output
    with Store(db) as store:
        binding = store.get_bot(BOT)
        assert (binding.tenant_slugs, binding.token_ref, binding.secret_token_ref) == (
            ["demo"], "TG_TOKEN_7001", "TG_SECRET_7001")
        assert store.member_by_tg("demo", SINGLE).display_name == "Test Member"
        original = list(store.db.iterdump())
        for args, result in [(bind_args, bind), (member_args, member)]:
            replay = runner.invoke(cli, args)
            assert replay.exit_code == 0 and replay.output == result.output
        assert runner.invoke(cli, [*bind_args[:-1], "DIFFERENT_SECRET_REF"]).exit_code == 1
        assert runner.invoke(cli, [*member_args[:-1], "viewer"]).exit_code == 1
        assert list(store.db.iterdump()) == original
