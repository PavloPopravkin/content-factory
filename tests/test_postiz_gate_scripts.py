"""The scripts that install, check and roll back the Postiz gate (ops/postiz-gate), and the short release gate.

Everything runs on stubs of curl, ss, systemctl, loginctl, s3 and hq-once in a temporary directory; no service, no
network. A stub notes its call in `calls`, so a test can also say what did not happen and in which order."""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import subprocess
import sys
import textwrap
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "ops/postiz-gate"
README = (SCRIPTS / "README.md").read_text(encoding="utf-8")
SHORT_GATE = ROOT / ".claude/skills/content-factory-merge-platform/release-gate-short.sh"
SERVICE, TIMER = "cf-postiz-gate.service", "cf-postiz-gate-health.timer"

STUBS = {
    # The answer of `answers` for this question; none there means nobody listens.
    "curl": """
        url=${!#} method='' uri='' host=''
        for arg; do case $arg in
          'X-Forwarded-Method: '*) method=${arg#*: } ;; 'X-Forwarded-Uri: '*) uri=${arg#*: } ;;
          'X-Forwarded-Host: '*) host=${arg#*: } ;;
        esac; done
        case $url in
          https://postiz.croscor.com/*) key="via ${url#https://postiz.croscor.com}" ;;
          http://127.0.0.1:8913/policy/gate) key="ask $method $uri $host" ;;
          *) exit 3 ;;
        esac
        echo "curl $key" >> "$STUB/calls"
        answer=$(grep -F -- "$key=" "$STUB/answers") || { printf '000 '; exit 7; }
        printf '%s' "${answer#"$key="}"
    """,
    "ss": """[ ! -e "$STUB/listen" ] || sed 's/.*/LISTEN 0 2048 & 0.0.0.0:*/' "$STUB/listen" """,
    "sleep": "",
    "loginctl": """echo "$(cat "$STUB/linger" 2>/dev/null || echo yes)" """,
    # A user manager with two facts a unit: enabled and active.
    "systemctl": """
        echo "systemctl $*" >> "$STUB/calls"
        verb=$2
        [ ! -e "$STUB/fail-$verb" ] || exit 1
        case $verb in
          show) cat "$STUB/pid" ;;
          kill) [ -e "$STUB/unkillable" ] || echo 4343 > "$STUB/pid" ;;
          is-active|is-enabled)
            fact=$(cat "$STUB/$verb-${!#}" 2>/dev/null)
            [ "$3" = --quiet ] || echo "${fact:-inactive}"
            [ "$fact" = active ] || [ "$fact" = enabled ] ;;
          enable|restart|disable)
            for unit in "${@:3}"; do case $verb in
              enable) echo enabled > "$STUB/is-enabled-$unit" ;;
              restart) echo active > "$STUB/is-active-$unit" ;;
              disable) rm -f "$STUB/is-enabled-$unit" "$STUB/is-active-$unit" ;;
            esac; done ;;
        esac
    """,
}


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + textwrap.dedent(body).strip() + "\n", encoding="utf-8")
    path.chmod(0o755)


class Machine:
    """The home, the release and the stubs of one test."""

    def __init__(self, root, places):
        self.root, self.stub = root, root / "stub"
        self.gate, self.release = root / "postiz-gate", root / "release"
        self.units, self.env = root / "home/.config/systemd/user", self.gate / "gate.env"
        self.before = root / "before"
        for directory in (self.stub, self.gate, self.release / "deploy", root / "home"):
            directory.mkdir(parents=True)
        for name, body in STUBS.items():
            executable(self.stub / "bin" / name, body)
        shutil.copytree(ROOT / "deploy/postiz-gate", self.release / "deploy/postiz-gate")
        for unit in (self.release / "deploy/postiz-gate").glob("*.service"):
            text = unit.read_text(encoding="utf-8")
            unit.write_text(re.sub("(?m)^EnvironmentFile=.*", f"EnvironmentFile={self.env}", text), encoding="utf-8")
        shutil.copytree(ROOT / "examples/tenants/demo", self.release / "tenants/demo")
        # The python of the release: this one, with the places of the test; it notes the environment it was given.
        executable(self.release / "venv/bin/python", f"""
            env > {self.stub}/env
            CF_PLATFORM_PLACES={places} PYTHONPATH={ROOT / 'src'} exec {sys.executable} "$@"
        """)
        self.answers = {
            "ask GET /launches postiz.croscor.com": "204 ok",
            "ask POST /api/posts postiz.croscor.com": "204 ok",
            "ask GET /a/../launches postiz.croscor.com": "503 bad_path",
            "ask GET /launches evil.test": "503 unknown_host",
        }
        self.route("plain")
        (self.stub / "listen").write_text("127.0.0.1:8913\n")
        (self.stub / "pid").write_text("4242\n")

    def route(self, name):
        dots = "404 " if name == "plain" else "503 bad_path"
        self.answers |= {"via /launches": "307 ", "via /a/../launches": dots, "via /api/docs": "404 "}

    def flag(self, name, text=""):
        (self.stub / name).write_text(text)

    def write_env(self, path=None, **changes):
        lines = {"CF_RELEASE": self.release, "CF_TENANTS_ROOT": self.release / "tenants", "CF_GATE_TENANTS": "demo",
                 "CF_POSTIZ_HOSTS": "postiz.croscor.com", "CF_GATE_PORT": "8913"} | changes
        path = path or self.env
        path.write_text("".join(f"{name}={value}\n" for name, value in lines.items() if value is not None))
        return path

    def run(self, script, *args, **env):
        self.flag("answers", "".join(f"{key}={value}\n" for key, value in self.answers.items() if value is not None))
        (self.stub / "calls").unlink(missing_ok=True)
        return subprocess.run([str(SCRIPTS / script), *map(str, args)], capture_output=True, text=True, timeout=60, env={
            "PATH": f"{self.stub / 'bin'}:/usr/bin:/bin", "HOME": str(self.root / "home"), "STUB": str(self.stub)} | env)

    @property
    def calls(self):
        path = self.stub / "calls"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def machine(tmp_path, places_file):
    return Machine(tmp_path, places_file.path)


def passed(result, line):
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == line


def refused(result, reason):
    assert result.returncode != 0, result.stdout
    assert re.search(reason, result.stderr), result.stderr


# --- the environment file ---------------------------------------------------------------------------------------

def test_the_preflight_starts_the_gate_in_a_clean_environment(machine):
    env = machine.write_env()
    passed(machine.run("preflight.sh", env, CF_TENANTS_ROOT="/elsewhere", SPILL="1"), f"ok  the gate starts with {env}")
    seen = dict(line.split("=", 1) for line in (machine.stub / "env").read_text().splitlines())
    assert seen["CF_TENANTS_ROOT"] == str(machine.release / "tenants")
    assert not {"SPILL", "HOME", "STUB"} & set(seen)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"CF_TENANTS_ROOT": " /missing"}, "cannot read the line"),  # used to pass with a CF_TENANTS_ROOT of the shell
    ({"CF_TENANTS_ROOT": "/missing"}, "no tenants directory"),
    ({"CF_TENANTS_ROOT": None}, "CF_TENANTS_ROOT is missing"),
    ({"CF_GATE_TENANTS": None}, "CF_GATE_TENANTS is missing"),
    ({"CF_GATE_TENANTS": "demo,wwg"}, r"no tenant under .*'wwg'"),
    ({"CF_GATE_PORT": "$(touch ran)"}, "cannot read the line"),
    ({"CF_GATE_PORT": "http"}, "is not a port"),
    ({"CF_DB": "/x"}, "unknown name CF_DB"),
    ({"CF_GATE_PORT": "8913\nCF_GATE_PORT=8914"}, "is set twice"),
])
def test_the_preflight_refuses_a_broken_file(machine, changes, reason):
    env = machine.write_env(**changes)
    good = {"CF_TENANTS_ROOT": str(machine.release / "tenants"), "CF_GATE_TENANTS": "demo"}
    refused(machine.run("preflight.sh", env, **good), reason)
    assert not list(machine.root.rglob("ran"))


def test_the_environment_file_is_written_only_when_the_gate_starts_with_it(machine):
    new = machine.gate / "gate.env.new"
    refused(machine.run("write-env.sh", "", "demo", new), "usage")
    refused(machine.run("write-env.sh", machine.root / "none", "demo", new), "no release directory")
    refused(machine.run("write-env.sh", machine.release, "demo,wwg", new), "is not written")
    assert not new.exists()
    passed(machine.run("write-env.sh", machine.release, "demo", new), f"ok  the gate starts with {new}")
    assert new.read_text() == machine.write_env().read_text()
    refused(machine.run("write-env.sh", machine.release, "demo", new), "already exists")


# --- the running gate -------------------------------------------------------------------------------------------

def test_the_running_gate(machine):
    env = machine.write_env()
    passed(machine.run("check-gate.sh", env, "open"), "GATE OK")
    assert not any(" kill " in call for call in machine.calls)
    passed(machine.run("check-gate.sh", env, "open", "--kill"), "GATE OK")
    refused(machine.run("check-gate.sh", env, "window"), "expected '503 shabbat_window', got '204 ok'")
    machine.answers["ask POST /api/posts postiz.croscor.com"] = "503 shabbat_window"
    passed(machine.run("check-gate.sh", env, "window"), "GATE OK")
    refused(machine.run("check-gate.sh", env, "open"), "expected '204 ok', got '503 shabbat_window'")
    for args in ((), (env,), (env, "maybe"), (env, "open", "--klil")):
        refused(machine.run("check-gate.sh", *args), "usage")


@pytest.mark.parametrize(("question", "answer"), [
    ("GET /launches postiz.croscor.com", "503 shabbat_unknown"),
    ("GET /launches postiz.croscor.com", "204 "),
    ("GET /a/../launches postiz.croscor.com", "204 ok"),
    ("GET /launches evil.test", "503 bad_path"),
])
def test_one_wrong_answer_fails_the_check(machine, question, answer):
    machine.answers["ask " + question] = answer
    refused(machine.run("check-gate.sh", machine.write_env(), "open"), f"got '{answer.strip()}'")


@pytest.mark.parametrize(("flag", "text", "reason"), [
    ("listen", "0.0.0.0:8913\n", "listens on loopback only"),
    ("listen", "127.0.0.1:8913\n[::1]:8913\n", "listens on loopback only"),
    ("fail-start", "", "the probe .* failed"),
    ("fail-kill", "", "the kill failed"),
    ("unkillable", "", "no new process after the kill"),
    ("pid", "0\n", "has no process"),
])
def test_a_failed_command_fails_the_check_though_the_gate_answers(machine, flag, text, reason):
    machine.flag(flag, text)
    refused(machine.run("check-gate.sh", machine.write_env(), "open", "--kill"), reason)


def test_a_gate_that_does_not_answer_fails_the_check(machine):
    machine.answers.clear()
    refused(machine.run("check-gate.sh", machine.write_env(), "open"), r"no answer \(exit 7\)")


# --- the backup and the Caddy route -----------------------------------------------------------------------------

@pytest.fixture
def backup(tmp_path, capsys):
    """Write a generation with the writer of postiz_prod_backup.sh, then let the test make it full and break it."""
    helper = runpy.run_path(str(ROOT / "ops/postiz_backup_checks.py"))
    directory = tmp_path / "backups/20261228T062104Z"
    directory.mkdir(parents=True)

    def write(change=None, *, partial=False, age=timedelta(hours=1)):
        files = {"postiz.dump": "postiz_sql", "temporal-temporal.dump": "temporal_history", "uploads.tar": "postiz_uploads"}
        start = datetime.now(timezone.utc) - age
        stamps = [(start + timedelta(seconds=second)).strftime("%Y-%m-%dT%H:%M:%S.%fZ") for second in range(4)]
        sums = {}
        for name in (*files, "visibility.tar"):
            (directory / name).write_text(name)
            sums[name] = hashlib.sha256(name.encode()).hexdigest()
        events, checksums = tmp_path / "events", tmp_path / "checksums"
        events.write_text("".join(f"{component} capture {stamps[0]} {stamps[1]}\n"
                                  f"{component} verification {stamps[2]} {stamps[3]}\n" for component in files.values()))
        checksums.write_text("".join(f"{sums[name]}  {name}\n" for name in files))
        capsys.readouterr()
        helper["write_receipt"](events, checksums, directory.name, stamps[3])
        receipt = json.loads(capsys.readouterr().out)
        if not partial:
            receipt |= {"status": "verified", "complete_restore": True}
            receipt["components"]["temporal_visibility"] |= {
                "capture": {"status": "captured", "started_at": stamps[0], "finished_at": stamps[1]},
                "verification": {"status": "verified", "check": "linked_restore", "started_at": stamps[2],
                                 "finished_at": stamps[3]},
                "artifacts": [{"path": "visibility.tar", "sha256": sums["visibility.tar"]}]}
        if change:
            change(receipt)
        text = json.dumps(receipt)
        (directory / "receipt.json").write_text(text)
        sums["receipt.json"] = hashlib.sha256(text.encode()).hexdigest()
        (directory / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in sums.items()))
        return directory
    return write


def visibility(**changes):
    return lambda receipt: receipt["components"]["temporal_visibility"].update(changes)


def test_a_full_backup_and_a_working_gate_allow_the_change(machine, backup):
    passed(machine.run("before-caddy.sh", machine.write_env(), backup(), machine.before), "CADDY MAY BE CHANGED")
    assert machine.before.read_text() == "307\n404\n"
    refused(machine.run("before-caddy.sh", machine.write_env(), backup(), machine.before), "already exists")


@pytest.mark.parametrize(("options", "reason"), [
    ({"partial": True}, "not a full restore: status verified_partial"),
    ({"change": lambda receipt: receipt.update(status="verified_partial")}, "not a full restore"),
    ({"change": lambda receipt: receipt.update(complete_restore=False)}, "not a full restore"),
    ({"change": lambda receipt: receipt.update(generation="20261227T062104Z")}, "invalid receipt"),
    ({"change": lambda receipt: receipt["components"].pop("temporal_visibility")}, "invalid receipt"),
    ({"change": visibility(capture={"status": "absent"})}, "temporal_visibility is not captured"),
    ({"change": visibility(verification={"status": "absent"})}, "temporal_visibility is not captured and verified"),
    ({"change": visibility(artifacts=[])}, "invalid receipt of temporal_visibility"),
    ({"change": visibility(artifacts=[{"path": "elsewhere", "sha256": "0"}])}, "invalid receipt of temporal_visibility"),
    ({"age": timedelta(hours=73)}, "was captured more than"),
    ({"age": timedelta(hours=-1)}, "invalid capture or verification time"),
])
def test_a_backup_that_is_not_full_forbids_the_change(machine, backup, options, reason):
    refused(machine.run("before-caddy.sh", machine.write_env(), backup(**options), machine.before), reason)
    assert not machine.before.exists() and not machine.calls


def test_a_damaged_or_absent_backup_forbids_the_change(machine, backup):
    directory = backup()
    (directory / "postiz.dump").write_text("damaged")
    refused(machine.run("before-caddy.sh", machine.write_env(), directory, machine.before), "mismatch: postiz.dump")
    refused(machine.run("before-caddy.sh", machine.write_env(), directory.parent / "none", machine.before), "STOP")
    assert not machine.before.exists()


@pytest.mark.parametrize(("question", "answer", "reason"), [
    ("ask GET /launches evil.test", "204 ok", "foreign host"),
    ("via /launches", "502 ", "/launches answers '502'"),
    ("via /launches", None, "/launches answers '000'"),
    ("via /a/../launches", "503 bad_path", "the gate is in the route"),
])
def test_a_wrong_gate_or_route_forbids_the_change(machine, backup, question, answer, reason):
    machine.answers[question] = answer
    refused(machine.run("before-caddy.sh", machine.write_env(), backup(), machine.before), reason)
    assert not machine.before.exists()


def test_the_route_after_a_reload(machine):
    machine.before.write_text("307\n404\n")
    passed(machine.run("check-caddy.sh", "plain", machine.before), "ROUTE OK: plain")
    passed(machine.run("check-caddy.sh", "plain"), "ROUTE OK: plain")
    refused(machine.run("check-caddy.sh", "gated", machine.before), "expected '503 bad_path', got '404'")
    machine.route("gated")
    passed(machine.run("check-caddy.sh", "gated", machine.before), "ROUTE OK: gated")
    refused(machine.run("check-caddy.sh", "plain", machine.before), "expected '404', got '503 bad_path'")
    refused(machine.run("check-caddy.sh", "plain"), "the gate is in the route")
    for args in ((), ("gated",), ("open", machine.before)):
        refused(machine.run("check-caddy.sh", *args), "usage")
    refused(machine.run("check-caddy.sh", "gated", machine.root / "none"), "no answers from before the change")


@pytest.mark.parametrize(("question", "answer"), [("/launches", "502 "), ("/launches", "200 "), ("/api/docs", "200 ")])
def test_a_wrong_page_after_a_reload(machine, question, answer):
    machine.before.write_text("307\n404\n")
    for route in ("gated", "plain"):
        machine.route(route)
        machine.answers["via " + question] = answer
        refused(machine.run("check-caddy.sh", route, machine.before), f"{question}: expected .*, got '{answer.strip()}'")


# --- install and restore ----------------------------------------------------------------------------------------

def install(machine, saved, **changes):
    machine.write_env(machine.gate / "gate.env.new", **changes)
    return machine.run("install.sh", machine.gate / "gate.env.new", machine.root / saved)


def test_the_first_install_and_its_full_rollback(machine):
    (machine.stub / "listen").unlink()
    passed(install(machine, "saved"), "INSTALLED, now run check-gate.sh")
    assert len(list(machine.units.iterdir())) == 4 and machine.env.exists()
    assert not (machine.gate / "gate.env.new").exists()
    assert (machine.stub / f"is-active-{SERVICE}").exists() and (machine.stub / f"is-enabled-{TIMER}").exists()

    machine.route("gated")  # the reload of the rollback failed: without the gate Postiz would be 502 for everybody
    refused(machine.run("restore.sh", machine.root / "saved"), "the former route is not live: the gate stays")
    assert not any("systemctl" in call for call in machine.calls)
    assert len(list(machine.units.iterdir())) == 4 and machine.env.exists()

    machine.route("plain")
    passed(machine.run("restore.sh", machine.root / "saved"), f"RESTORED from {machine.root / 'saved'}")
    stop = machine.calls.index(f"systemctl --user disable --now {TIMER} {SERVICE}")
    assert "curl via /launches" in machine.calls[:stop]
    assert not list(machine.units.iterdir()) and not machine.env.exists()
    assert not list(machine.stub.glob("is-*"))


def test_the_next_release_and_the_way_back(machine):
    (machine.stub / "listen").unlink()
    passed(install(machine, "first"), "INSTALLED, now run check-gate.sh")
    old = {path.name: path.read_text() for path in (*machine.units.iterdir(), machine.env)}
    unit = machine.release / "deploy/postiz-gate" / SERVICE
    unit.write_text(unit.read_text() + "# next\n")
    machine.flag("listen", "127.0.0.1:8913\n")  # our own gate holds the port
    passed(install(machine, "second", CF_POSTIZ_HOSTS="postiz.croscor.com,second.test"), "INSTALLED, now run check-gate.sh")
    assert (machine.units / SERVICE).read_text().endswith("# next\n") and "second.test" in machine.env.read_text()
    machine.route("gated")  # the gate runs before and after, so the route does not matter
    passed(machine.run("restore.sh", machine.root / "second"), f"RESTORED from {machine.root / 'second'}")
    assert {path.name: path.read_text() for path in (*machine.units.iterdir(), machine.env)} == old
    assert not any("disable" in call for call in machine.calls)
    assert f"systemctl --user restart {SERVICE}" in machine.calls


def test_an_install_that_cannot_work_changes_nothing(machine):
    refused(install(machine, "saved"), "port 8913 is taken")
    (machine.stub / "listen").unlink()
    refused(install(machine, "saved", CF_GATE_TENANTS="demo,wwg"), "the gate does not start")
    machine.flag("linger", "no\n")
    refused(install(machine, "saved"), "Linger: expected 'yes', got 'no'")
    machine.flag("linger", "yes\n")
    (machine.root / "used").mkdir()
    refused(install(machine, "used"), "needs a new directory")
    (machine.release / "deploy/postiz-gate" / TIMER).unlink()
    refused(install(machine, "saved"), "the release has no")
    assert not machine.units.exists() and not machine.env.exists() and not (machine.root / "saved").exists()


# --- the instruction --------------------------------------------------------------------------------------------

def test_every_block_of_the_instruction_is_bash():
    blocks = [textwrap.dedent(block) for block in re.findall(r"(?ms)^ *```bash\n(.*?)^ *```$", README)]
    assert len(blocks) >= 5
    for block in blocks:
        result = subprocess.run(["bash", "-n"], input=block, capture_output=True, text=True)
        assert result.returncode == 0, block + result.stderr


def test_the_instruction_names_every_tenant_and_only_scripts_that_exist():
    lists = re.findall(r'write-env\.sh" "\$RELEASE" (\S+)', README)
    assert lists and {frozenset(names.split(",")) for names in lists} == {
        frozenset(path.parent.name for path in (ROOT / "tenants").glob("*/tenant.yaml"))}
    named = set(re.findall(r'\$OPS/([a-z-]+\.sh)', README))
    scripts = {path.name for path in SCRIPTS.glob("*.sh")} - {"common.sh"}
    assert named == scripts
    for name in scripts:
        assert os.access(SCRIPTS / name, os.X_OK), name
        assert "\nset -euo pipefail\n" in (SCRIPTS / name).read_text(encoding="utf-8"), name


# --- the hanging factory of the stand ---------------------------------------------------------------------------

@pytest.fixture
def hang():
    spec = importlib.util.spec_from_file_location("postiz_gate_hang", SCRIPTS / "hang.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def check(status, *, ask=b"GET /policy/gate HTTP/1.1\r\n\r\n", wait=0.5, reached=()):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]

        def caddy():
            if ask is None:
                return (status, "", "", "")
            with socket.create_connection(("127.0.0.1", port), 5) as connection:
                connection.sendall(ask)
                time.sleep(wait)
            return (status, "", "", "")
        return module.hanging_factory(port, caddy, list(reached), timeout=0.5)
    return check


def test_a_hang_is_a_question_and_a_wait_until_the_timeout(hang):
    answer, waited, problems = hang(504)
    assert (answer[0], problems) == (504, []) and 0.45 <= waited < 2.5


@pytest.mark.parametrize(("status", "options", "problem"), [
    (502, {"ask": None}, "the factory got no question"),  # used to pass as "factory hangs"
    (502, {"ask": b""}, "the factory got no question"),
    (502, {"ask": b"GET /launches HTTP/1.1\r\n\r\n"}, "the factory got no question"),
    (502, {"wait": 0.1}, "answered after 0."),
    (200, {}, "status 200"),
    (504, {"reached": [("api4007", "GET", "/launches")]}, "reached Postiz"),
])
def test_an_instant_refusal_is_not_a_hang(hang, status, options, problem):
    _, _, problems = hang(status, **options)
    assert len(problems) == 1 and problems[0].startswith(problem)


# --- the short release gate -------------------------------------------------------------------------------------

@pytest.fixture
def short_gate(tmp_path):
    stub, tree, home = tmp_path / "stub", tmp_path / "tree", tmp_path / "home"
    mirror = stub / "mirror"
    mirror.mkdir(parents=True)
    executable(stub / "bin/git", '[ "$1" != rev-parse ] || echo 0123abcd')
    executable(stub / "bin/hq-once", """
        [ ! -e "$STUB/green" ] || { echo "hq-once: full is already green on tree 0123abcd"; exit 0; }
        while [ "$1" != -- ]; do shift; done
        shift; exec "$@"
    """)
    # The mirror: the suite runs there for real on a stub python, the stand only leaves its screens.
    executable(home / "bin/s3", """
        echo "$1" >> "$STUB/calls"
        if [ "$1" = --pull ]; then cp -r "$STUB/mirror/$2" "$2"; exit; fi
        script=${!#}
        cd "$STUB/mirror" || exit 1
        case $script in
          run=*)
            [ ! -e "$STUB/stand-does-nothing" ] || exit 0
            run=${script%%;*} screens=.cf/p11-release/screens
            rm -rf "$screens"; mkdir -p "$screens"; touch "$screens"/{1..31}.png; echo "${run#run=}" > "$screens/run" ;;
          *) bash -c "$script" ;;
        esac
    """)
    executable(mirror / ".venv/bin/pip", "")
    executable(mirror / ".venv/bin/python", '[ -d .cf ] || exit 1; echo "3 passed in 1.00s"')
    executable(tree / ".claude/skills/verify-content-factory/run.sh", "")

    def run(*args, **env):
        return subprocess.run(["bash", str(SHORT_GATE), *args], cwd=tree, capture_output=True, text=True, timeout=60, env={
            "PATH": f"{stub / 'bin'}:/usr/bin:/bin", "HOME": str(home), "STUB": str(stub)} | env)
    run.stub = stub
    return run


def test_a_full_short_gate_runs_the_suite_on_a_clean_mirror(short_gate):
    result = short_gate()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 passed" in result.stdout and "CACHE" not in result.stdout
    assert re.search(r"(?m)^PYTEST rc=0 2\S+$", result.stdout) and "screens 31" in result.stdout
    assert result.stdout.splitlines()[-1].startswith("GATE rc=0 pytest=run ")


def test_a_cached_suite_is_called_cached(short_gate):
    assert short_gate().returncode == 0  # leaves the mark of a real run behind
    (short_gate.stub / "green").touch()
    result = short_gate()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PYTEST rc=0 FROM CACHE, not run now: hq-once: full is already green on tree" in result.stdout
    assert result.stdout.splitlines()[-1].startswith("GATE rc=0 pytest=cache ")


def test_the_stand_alone_says_that_the_suite_was_skipped(short_gate):
    result = short_gate("stand")
    assert "PYTEST" not in result.stdout
    assert result.stdout.splitlines()[-1].startswith("GATE rc=0 pytest=skipped ")


@pytest.mark.parametrize(("args", "env", "reason"), [
    (("typo",), {}, "unknown mode 'typo'"), (("",), {"S3_DRY": "1"}, "S3_DRY is set"),
    ((), {"S3_DRY": "1"}, "S3_DRY is set"), (("pytest",), {"S3_DRY": "1"}, "S3_DRY is set"),
    (("stand",), {"S3_DRY": "1"}, "S3_DRY is set"),
])
def test_a_typo_or_a_dry_run_is_not_a_gate(short_gate, args, env, reason):
    result = short_gate(*args, **env)
    assert result.returncode == 2 and reason in result.stdout
    assert not (short_gate.stub / "calls").exists()


def test_screens_of_an_older_run_do_not_count(short_gate):
    assert short_gate().returncode == 0
    (short_gate.stub / "stand-does-nothing").touch()
    result = short_gate()
    assert result.returncode == 1 and "the screens are not from this run" in result.stdout
    assert "GATE rc=0" not in result.stdout
