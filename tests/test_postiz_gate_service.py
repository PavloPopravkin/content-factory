"""The gate-only process of prod Postiz (OPS-3): the answers of api/policy.py, a strict start, no other route, and its
user units. The route table itself is tests/test_postiz_gate.py."""
from configparser import ConfigParser
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest

from content_factory.api import gate, policy
from content_factory.shabbat import check as shabbat_check

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "deploy/postiz-gate"
HOST = "postiz.test"
WED = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
SABBATH = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)


def question(method="GET", uri="/launches", host=HOST):
    return [("X-Forwarded-Method", method), ("X-Forwarded-Host", host), ("X-Forwarded-Uri", uri)]


@pytest.fixture
def hosts(monkeypatch):
    monkeypatch.setenv("CF_POSTIZ_HOSTS", HOST)


@pytest.fixture
def both(hosts, tenant, tmp_path):
    """The same question to the two apps at the same moment; the answers must be equal to the byte."""
    tenants, now = [tenant], [WED]
    alone = TestClient(gate.create_app(tenants=tenants, clock=lambda: now[0]))
    full = TestClient(policy.create_app(db_path=tmp_path / "none.sqlite3", tenants=tenants, secret="stand-only-" + "x" * 40,
                                        clock=lambda: now[0], keys={}))

    def ask(headers, at):
        now[0] = at
        one, other = (client.get("/policy/gate", headers=headers) for client in (alone, full))
        assert (one.status_code, one.content, one.headers) == (other.status_code, other.content, other.headers)
        return one
    return ask


@pytest.mark.parametrize(("headers", "weekday", "sabbath"), [
    (question(), "ok", "ok"),
    (question("HEAD"), "ok", "ok"),
    (question("POST", "/cf/tg/bot-1"), "ok", "ok"),
    (question("POST", "/api/posts"), "ok", "shabbat_window"),
    (question(uri="/launches?org=x"), "ok", "shabbat_window"),
    (question(uri="/brand-new-page?loggedAuth=secret"), "route_unlisted", "route_unlisted"),
    (question(uri="/uploads/../api/posts"), "bad_path", "bad_path"),
    (question("get"), "bad_method", "bad_method"),
    (question(host="evil.test"), "unknown_host", "unknown_host"),
    (question()[1:], "bad_headers", "bad_headers"),
    (question() + [("X-Forwarded-Uri", "/launches")], "bad_headers", "bad_headers"),
])
def test_the_answers_are_those_of_the_policy_api(both, headers, weekday, sabbath):
    assert both(headers, WED).headers["X-CF-Gate-Code"] == weekday
    assert both(headers, SABBATH).headers["X-CF-Gate-Code"] == sabbath


def test_the_edges_of_the_window_and_a_lost_places_file(both, places_file):
    window = shabbat_check(WED).window
    for at, status in ((window.start - timedelta(minutes=1), 204), (window.start, 503), (window.end, 204)):
        assert both(question("POST", "/api/posts"), at).status_code == status
    places_file.path.unlink()
    assert both(question(), WED).headers["X-CF-Gate-Code"] == "shabbat_unknown"


# --- the log of refusals ----------------------------------------------------------------------------------------

def gate_lines(text):
    return [line.removeprefix("postiz gate: ") for line in text if line.startswith("postiz gate: ")]


@pytest.mark.parametrize(("headers", "line"), [
    (question("POST", "/api/posts"), "refused shabbat_window POST /api/posts"),
    (question("DELETE", "/api/mcp/pk_secret?key=secret"), "refused shabbat_window DELETE /api/mcp"),
    (question(uri="/launches?org=secret"), "refused shabbat_window GET /launches"),
    (question("POST", "/mcp/pk_secret?key=secret"), "refused route_unlisted POST /mcp"),  # one line, not two
    (question(uri="/" + "a" * 5000), "refused route_unlisted GET /" + "a" * 95),
    (question(uri="/uploads/../secret"), "refused bad_path"),
    (question("secret"), "refused bad_method"),
    (question(host="secret.test"), "refused unknown_host"),
    (question(uri="/secret")[1:], "refused bad_headers"),
])
def test_a_refusal_is_one_line_without_a_secret(hosts, tenant, caplog, headers, line):
    client = TestClient(gate.create_app(tenants=[tenant], clock=lambda: SABBATH))
    assert client.get("/policy/gate", headers=headers).status_code == 503
    assert gate_lines(caplog.messages) == [line]
    assert "secret" not in caplog.text


def test_an_unknown_window_is_in_the_log_and_a_pass_is_not(hosts, tenant, places_file, caplog):
    now = [WED]
    client = TestClient(gate.create_app(tenants=[tenant], clock=lambda: now[0]))
    assert client.get("/policy/gate", headers=question("POST", "/api/posts")).status_code == 204
    now[0] = SABBATH
    assert client.get("/policy/gate", headers=question()).status_code == 204
    assert gate_lines(caplog.messages) == []
    places_file.path.unlink()
    assert client.get("/policy/gate", headers=question()).status_code == 503
    assert gate_lines(caplog.messages) == ["refused shabbat_unknown GET /launches"]


def test_a_flood_of_refusals_does_not_fill_the_log(hosts, tenant, caplog):
    client = TestClient(gate.create_app(tenants=[tenant], clock=lambda: SABBATH))
    for _ in range(200):
        assert client.get("/policy/gate", headers=question("POST", "/api/posts")).status_code == 503
    assert 30 < len(gate_lines(caplog.messages)) < 100  # the 200 may fall into two minutes


def test_a_flood_of_one_code_is_counted_and_hides_no_other(caplog):
    now = [30.0]
    write = gate.limited_refusals(lambda: now[0])
    for _ in range(1000):
        write("bad_path", "")
    write("shabbat_unknown", "GET /launches")
    assert gate_lines(caplog.messages) == ["refused bad_path"] * 30 + [
        "refused bad_path: over 30 in a minute, the rest are counted", "refused shabbat_unknown GET /launches"]
    caplog.clear()
    now[0] = 60.0
    write("bad_path", "")
    write("shabbat_unknown", "GET /launches")
    assert gate_lines(caplog.messages) == [
        "refused bad_path: 970 more were not written", "refused bad_path", "refused shabbat_unknown GET /launches"]


def test_a_refusal_reaches_the_journal_from_the_command_of_the_unit(installed, places_file):
    """uvicorn sets up logging itself, so the real command runs here; systemd sends both of its streams to the journal."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    _, command = unit("cf-postiz-gate.service")["Service"]["ExecStart"].split("${CF_RELEASE}/venv/bin/uvicorn ")
    arguments = command.replace("${CF_GATE_PORT}", str(port)).split()

    def ask(headers):
        connection = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", "/policy/gate", headers=dict(headers))
            return connection.getresponse().status
        finally:
            connection.close()

    process = subprocess.Popen([sys.executable, "-m", "uvicorn", *arguments], cwd="/", text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env=os.environ | {"PYTHONPATH": str(ROOT / "src")})
    try:
        for _ in range(300):
            try:
                assert ask(question()) == 204
                break
            except ConnectionRefusedError:
                assert process.poll() is None, process.stdout.read()
                time.sleep(0.1)
        assert ask(question(uri="/uploads/../pk_secret")) == 503
        places_file.path.unlink()  # refused whatever the day of this run
        assert ask(question("POST", "/api/mcp/pk_secret?key=secret")) == 503
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=30)
    assert gate_lines(output.splitlines()) == ["refused bad_path", "refused shabbat_unknown POST /api/mcp"], output
    assert "secret" not in output


# --- the start and the routes -----------------------------------------------------------------------------------

@pytest.fixture
def installed(hosts, tmp_path, monkeypatch, places_file):
    """A good configuration, with none of the variables of the policy API."""
    root = tmp_path / "tenants"
    shutil.copytree(ROOT / "examples/tenants/demo", root / "demo")
    monkeypatch.setenv("CF_TENANTS_ROOT", str(root))
    monkeypatch.setenv("CF_GATE_TENANTS", "demo")
    for name in ("CF_DB", "CF_POLICY_HMAC_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return root


def test_it_serves_the_gate_and_nothing_else(installed, tmp_path):
    client = TestClient(gate.app_from_env(), follow_redirects=False)
    assert client.get("/policy/gate", headers=question()).status_code == 204  # an open route, whatever the day
    # An older FastAPI has no HEAD here (405), a newer one gives it the answer of GET. It never lets more through.
    assert client.head("/policy/gate", headers=question()).status_code in (204, 405)
    assert client.head("/policy/gate", headers=question(uri="/a/../launches")).status_code in (503, 405)
    assert client.post("/policy/gate", headers=question()).status_code == 405
    for path in ("/", "/policy/gate/", "/policy/admit", "/policy/report", "/docs", "/redoc", "/openapi.json"):
        assert client.get(path, headers=question()).status_code == 404, path
        assert client.post(path, headers=question()).status_code == 404, path
    assert not list(tmp_path.rglob("*.sqlite3"))


@pytest.mark.parametrize(("name", "value", "error"), [
    ("CF_POSTIZ_HOSTS", None, "CF_POSTIZ_HOSTS is empty"),
    ("CF_POSTIZ_HOSTS", " , ", "CF_POSTIZ_HOSTS is empty"),
    ("CF_POSTIZ_HOSTS", "https://postiz.test", "without a scheme"),
    ("CF_TENANTS_ROOT", None, "CF_TENANTS_ROOT is not set"),
    ("CF_TENANTS_ROOT", "/nonexistent/tenants", "no tenant under"),
    ("CF_GATE_TENANTS", None, "CF_GATE_TENANTS is empty"),
    ("CF_GATE_TENANTS", " , ", "CF_GATE_TENANTS is empty"),
    ("CF_GATE_TENANTS", "demo,wwg", r"no tenant under .* for \['wwg'\]"),
])
def test_a_wrong_variable_stops_the_start(installed, monkeypatch, name, value, error):
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=error):
        gate.app_from_env()


def test_a_broken_tenant_or_no_platform_places_stops_the_start(installed, places_file):
    assert gate.app_from_env()
    config = installed / "demo/tenant.yaml"
    good = config.read_text(encoding="utf-8")
    config.write_text("slug: demo\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid tenant config"):
        gate.app_from_env()
    config.write_text(good, encoding="utf-8")
    (installed / "demo").rename(installed / "renamed")
    with pytest.raises(ValueError, match="differs from directory name"):
        gate.app_from_env()
    (installed / "renamed").rename(installed / "demo")
    places_file.path.unlink()
    with pytest.raises(Exception, match="no platform baseline"):
        gate.app_from_env()


@pytest.mark.parametrize(("good", "wrong", "reason"), [
    ("lon: 30.5234", "lon: -87.6298", "tz Europe/Kyiv does not fit longitude -87.6298"),
    ("lat: 50.4501", "lat: 89.9", "no sunset at"),
])
def test_places_that_only_the_config_accepts_stop_the_start(installed, monkeypatch, good, wrong, reason):
    """The gate used to start and then answered 503 to every request."""
    monkeypatch.setattr(gate, "_now", lambda: WED)
    config = installed / "demo/tenant.yaml"
    text = config.read_text(encoding="utf-8")
    assert good in text
    config.write_text(text.replace(good, wrong, 1), encoding="utf-8")
    assert gate.load_tenants(installed)
    with pytest.raises(ValueError, match=f"would be refused: shabbat_unknown, {reason}"):
        gate.app_from_env()


def test_the_gate_starts_inside_the_window(installed, monkeypatch):
    monkeypatch.setattr(gate, "_now", lambda: SABBATH)
    assert not shabbat_check(SABBATH).allowed
    assert gate.app_from_env()


def test_a_tenant_directory_without_its_file_stops_the_start(installed, monkeypatch):
    """Without the file the gate used to start with the other tenants and a shorter window."""
    shutil.copytree(installed / "demo", installed / "wwg")
    config = installed / "wwg/tenant.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("slug: demo", "slug: wwg"), encoding="utf-8")
    monkeypatch.setenv("CF_GATE_TENANTS", "demo, wwg")
    assert gate.app_from_env()
    config.rename(config.with_name("tenant.yaml.bak"))
    with pytest.raises(ValueError, match=r"no tenant under .* for \['wwg'\]"):
        gate.app_from_env()
    monkeypatch.setenv("CF_GATE_TENANTS", "demo")  # a directory nobody named is an error too, with its file or without
    with pytest.raises(ValueError, match=r"\['wwg'\] under .* are not in CF_GATE_TENANTS"):
        gate.app_from_env()


# --- the probe and the units ------------------------------------------------------------------------------------

@pytest.fixture
def probe():
    spec = importlib.util.spec_from_file_location("postiz_gate_probe", UNITS / "probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_probe_asks_an_open_route_over_http(hosts, tenant, probe):
    now = [WED]
    client = TestClient(gate.create_app(tenants=[tenant], clock=lambda: now[0]))

    class Gate(BaseHTTPRequestHandler):
        def do_GET(self):
            answer = client.get(self.path, headers=[(k, v) for k, v in self.headers.items() if k.startswith("X-")])
            self.send_response(answer.status_code)
            self.send_header("X-CF-Gate-Code", answer.headers["X-CF-Gate-Code"])
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Gate) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for now[0] in (WED, SABBATH):
                assert probe.ask(server.server_port, HOST) == ""
            assert probe.ask(server.server_port, "evil.test") == "status 503, code unknown_host"
        finally:
            server.shutdown()
        port = server.server_port
    assert "ConnectionRefusedError" in probe.ask(port, HOST)


@pytest.mark.parametrize(("answers", "code", "pauses"), [
    ([""], 0, []), (["down", ""], 0, [60]), (["down", "down"], 1, [60, 0])])
def test_the_probe_fails_after_two_minutes_in_a_row(probe, monkeypatch, answers, code, pauses):
    monkeypatch.setenv("CF_GATE_PORT", "8913")
    monkeypatch.setenv("CF_POSTIZ_HOSTS", f"{HOST}, second.test")
    slept, asked = [], []
    monkeypatch.setattr(probe.time, "sleep", slept.append)
    monkeypatch.setattr(probe, "ask", lambda *args: asked.append(args) or answers[len(asked) - 1])
    assert probe.main() == code
    assert (slept, set(asked)) == (pauses, {(8913, HOST)})


def unit(name):
    parser = ConfigParser(interpolation=None, delimiters=("=",), comment_prefixes=("#",))
    parser.optionxform = str
    parser.read_string((UNITS / name).read_text(encoding="utf-8"))  # strict: a repeated key is an error
    return parser


def test_user_units():
    service, health = unit("cf-postiz-gate.service"), unit("cf-postiz-gate-health.service")
    run = service["Service"]
    assert "content_factory.api.gate:app_from_env --factory --host 127.0.0.1 --port ${CF_GATE_PORT} " in run["ExecStart"]
    assert (run["Restart"], service["Unit"]["StartLimitIntervalSec"]) == ("always", "0")
    assert service["Install"]["WantedBy"] == "default.target"  # multi-user.target does not exist in a user manager
    # No leading "-": a missing file stops the unit.
    assert run["EnvironmentFile"] == health["Service"]["EnvironmentFile"] == "%h/.local/share/cf-postiz-gate/gate.env"
    assert "ExecStartPre" not in run  # nothing waits for a volume that a person opens after a boot
    assert not [file.name for file in UNITS.iterdir() if file.is_file() and "/secure" in file.read_text(encoding="utf-8")]
    assert health["Unit"]["OnFailure"] == "cf-postiz-gate-alert@%n.service"
    assert health["Service"]["ExecStart"].endswith("${CF_RELEASE}/deploy/postiz-gate/probe.py")
    assert unit("cf-postiz-gate-health.timer")["Install"]["WantedBy"] == "timers.target"
    alert = unit("cf-postiz-gate-alert@.service")
    assert alert["Unit"]["StartLimitBurst"] == "1" and "EnvironmentFile" not in alert["Service"]
    for file in UNITS.glob("*.service"):
        assert not {"User", "Group"} & set(unit(file.name)["Service"]), file.name  # a user manager refuses them
