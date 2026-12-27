"""The platform baseline comes from the places file of the installation (docs/shabbat.md, docs/design/shabbat-baseline.md).

Every test here owns its file (`places_file` in conftest.py). The file of the host is never read.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
import typer
from typer.testing import CliRunner

from adminkit import settings as admin_settings
from content_factory import __version__, shabbat
from content_factory.admin.app import create_app as create_admin
from content_factory.bot import app as bot_service
from content_factory.cli import app as cf
from content_factory.shabbat import KYIV, Code, check
from guardkit import ORG, build_world

ROOT = Path(__file__).parents[1]
SUNDAY = datetime.fromisoformat("2026-11-01T12:00:00Z")  # a plain day: allowed when everything works
NO_BASELINE = ["shabbat_unknown", "shabbat_error:error_no_baseline"]
MADRID = ("madrid", 40.4168, -3.7038, "Europe/Madrid")


def place(**changes) -> dict:
    return {"name": "kyiv", "lat": 50.4501, "lon": 30.5234, "tz": "Europe/Kyiv", **changes}


def document(*places, **changes) -> dict:
    return {"schema": 1, "places": list(places), **changes}


# --- the file ----------------------------------------------------------------------------------------------------

BAD_FILES = {
    "empty file": "",
    "broken json": '{"schema": 1, "places": [',
    "not an object": "[]",
    "no places": json.dumps({"schema": 1}),
    "empty list": json.dumps(document()),
    "a list of names": json.dumps(document("kyiv")),
    "unknown tz": json.dumps(document(place(tz="Mars/Olympus_Mons"))),
    "tz of another continent": json.dumps(document(place(tz="America/Chicago"))),
    "latitude out of range": json.dumps(document(place(lat=91))),
    "no name": json.dumps(document(place(name=""))),
    "duplicate names": json.dumps(document(place(), place(lat=50.0))),
    "a place that says it is off": json.dumps(document(place(active=False))),
    "a list that says it is off": json.dumps(document(place(), active=False)),
    "another schema": json.dumps(document(place(), schema=2)),
    "schema is a boolean": json.dumps(document(place(), schema=True)),
    "places given twice": json.dumps(document(place(name="madrid")))[:-1] + ', "places": ' + json.dumps([place()]) + "}",
    "a name that is not text": json.dumps(document(place(name="\ud800"))),
    "a huge file": json.dumps(document(place())) + " " * shabbat.PLACES_BYTES,
}


def assert_no_baseline() -> None:
    for places in ([], None, [KYIV]):
        verdict = check(SUNDAY, places)
        assert (verdict.allowed, verdict.code, verdict.reasons) == (False, Code.ERR_NO_BASELINE, NO_BASELINE)
        assert verdict.window is None


@pytest.mark.parametrize("text", BAD_FILES.values(), ids=BAD_FILES.keys())
def test_a_file_that_cannot_be_trusted_denies(places_file, text):
    assert check(SUNDAY, []).allowed
    places_file.path.write_text(text, encoding="utf-8")
    assert_no_baseline()


def test_no_file_and_a_directory_or_a_pipe_in_its_place_deny(places_file):
    places_file.path.unlink()
    assert_no_baseline()
    places_file.path.mkdir()
    assert_no_baseline()
    places_file.path.rmdir()
    os.mkfifo(places_file.path)
    assert_no_baseline()


def test_the_baseline_holds_a_caller_without_places(places_file):
    verdict = check(datetime.fromisoformat("2026-12-26T12:00:00Z"), [])
    assert verdict.code is Code.IN_WINDOW and tuple(verdict.window.names) == ("kyiv",)
    assert verdict.resume_at == datetime.fromisoformat("2026-12-26T15:09:00Z")


def test_a_replaced_file_counts_from_the_next_check(places_file):
    evening = datetime.fromisoformat("2026-12-26T17:00:00Z")  # over in Kyiv, not yet in Madrid
    assert check(evening, []).code is Code.OK
    places_file.write(MADRID)
    assert check(evening, []).code is Code.IN_WINDOW
    places_file.write(("kyiv", KYIV.lat, KYIV.lon, KYIV.tz))
    assert check(evening, []).code is Code.OK


@pytest.mark.parametrize("value", [None, ""])
def test_without_the_variable_the_file_has_one_fixed_path(places_file, monkeypatch, value):
    assert shabbat.PLACES_FILE == "/etc/content-factory/platform/places.json"
    if value is None:
        monkeypatch.delenv("CF_PLATFORM_PLACES")
    else:
        monkeypatch.setenv("CF_PLATFORM_PLACES", value)
    monkeypatch.setattr(shabbat, "PLACES_FILE", str(places_file.path))
    assert shabbat.baseline() == (KYIV,)


def test_the_fingerprint_names_the_places_and_not_the_layout_of_the_file(places_file):
    kyiv = ("kyiv", KYIV.lat, KYIV.lon, KYIV.tz)
    places_file.write(kyiv, MADRID)
    one = shabbat.fingerprint(shabbat.baseline())
    places_file.path.write_text(json.dumps(document(dict(zip(("tz", "lon", "lat", "name"), reversed(MADRID))), place()),
                                           indent=4), encoding="utf-8")
    assert shabbat.fingerprint(shabbat.baseline()) == one
    places_file.write(kyiv, ("madrid", 40.4168, -3.7, "Europe/Madrid"))
    assert shabbat.fingerprint(shabbat.baseline()) != one


def test_the_example_of_the_readme_is_a_valid_file(monkeypatch):
    monkeypatch.setenv("CF_PLATFORM_PLACES", str(ROOT / "examples/platform/places.json"))
    assert shabbat.baseline() == (KYIV,)


# --- the start of every process ------------------------------------------------------------------------------------

def test_the_shell_entry_exits_nine_without_the_file_and_still_shows_help(places_file):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "CF_PLATFORM_PLACES": str(places_file.path)}

    def run(*args):
        return subprocess.run([sys.executable, "-m", "content_factory.shabbat", *args], env=env, capture_output=True,
                              text=True, timeout=60)

    assert run("--preset", "kyiv", "--at", "2026-12-26T19:00:00Z").returncode == 0
    assert run("--preset", "kyiv", "--at", "2026-12-26T15:08:00Z").returncode == 3
    places_file.path.unlink()
    lost = run("--preset", "kyiv", "--at", "2026-12-26T19:00:00Z")
    assert lost.returncode == 9 and json.loads(lost.stdout)["code"] == "error_no_baseline"
    assert run("--help").returncode == 0


HEALTH = {"health run", "health status"}  # they have to run to report the fault


def commands(group: typer.Typer = cf, path: tuple[str, ...] = ()):
    for info in group.registered_commands:
        yield " ".join((*path, info.name)), info.callback
    for info in group.registered_groups:
        yield from commands(info.typer_instance, (*path, info.name))


def test_every_cf_command_but_health_refuses_to_start_without_the_file(places_file, capsys):
    places_file.path.unlink()
    found = dict(commands())
    assert HEALTH < set(found) and {"tick", "slot add", "db migrate", "shadow match"} < set(found)
    for name in found.keys() - HEALTH:
        with pytest.raises(typer.Exit) as refused:
            found[name]()  # no arguments: the command itself is never reached
        assert refused.value.exit_code == 1, name
        assert "error_no_baseline" in capsys.readouterr().err, name


def test_cf_shows_help_and_version_without_the_file(places_file, tmp_path):
    places_file.path.unlink()

    def run(*args):
        return CliRunner().invoke(cf, ["--db", str(tmp_path / "db.sqlite3"), *args])

    for args in (["--help"], ["tick", "--help"], ["slot", "add", "--help"], ["--version"]):
        shown = run(*args)
        assert shown.exit_code == 0, (args, shown.output)
    assert run("--version").output.strip() == __version__
    refused = run("db", "migrate")
    assert refused.exit_code == 1 and "error_no_baseline" in refused.output
    assert not (tmp_path / "db.sqlite3").exists()


def test_the_services_do_not_start_without_the_file(places_file, store, tenant, tmp_path):
    world = build_world(store, tenant, tmp_path)
    places_file.path.unlink()

    def policy():
        world.app_client()

    def admin():
        create_admin(store.path, admin_settings())

    def bot():
        with TestClient(bot_service.create_app(bot_service.BotSettings(db=tmp_path / "bot.sqlite3"))):
            pytest.fail("the bot started")

    for start in (policy, admin, bot):
        with pytest.raises(shabbat.ShabbatError) as refused:
            start()
        assert refused.value.code is Code.ERR_NO_BASELINE, start.__name__


# --- the wire: a running policy API ----------------------------------------------------------------------------------

def test_a_running_policy_api_admits_nothing_while_the_file_is_gone(places_file, store, tenant, tmp_path):
    world = build_world(store, tenant, tmp_path)
    draft = {"phase": "automation", "org": ORG, "surface": "agent_tool", "action": "create_draft", "features": []}
    assert world.signed(world.call("/policy/admit", draft)).status_code == 200
    places_file.path.unlink()
    denied = world.signed(world.call("/policy/admit", draft))
    assert denied.status_code == 403
    assert denied.json() == {"allow": False, "verdict": "deny", "code": "denied", "reasons": NO_BASELINE}
    assert set(NO_BASELINE) <= set(world.reasons())
    places_file.write(("kyiv", KYIV.lat, KYIV.lon, KYIV.tz))
    assert world.reserve().status_code == 200, "the same process admits again, without a restart"
