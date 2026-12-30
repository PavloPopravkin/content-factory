"""The scripts that install, check and roll back the Postiz gate (ops/postiz-gate), the linked restore they ask for, and
the short release gate.

Everything runs on stubs of curl, ss, systemctl, loginctl, docker, heavy, s3 and hq-once in a temporary directory; no
service, no network. A stub notes its call in `calls`, so a test can also say what did not happen and in which order."""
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
        case $key in via*) exit "$(cat "$STUB/curl-exit" 2>/dev/null || echo 0)" ;; esac
    """,
    "docker": """echo "docker $*" >> "$STUB/calls"; cat "$STUB/neighbours" """,
    # The linked restore itself: its counts, its exit code, and maybe a neighbour that restarts meanwhile.
    "heavy": """
        echo "heavy $*" >> "$STUB/calls"
        [ ! -e "$STUB/neighbour-restarts" ] || echo restarted > "$STUB/neighbours"
        cat "$STUB/counts"
        exit "$(cat "$STUB/heavy-exit" 2>/dev/null || echo 0)"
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
          enable|restart|disable|stop)
            for unit in "${@:3}"; do case $verb in
              enable) echo enabled > "$STUB/is-enabled-$unit" ;;
              restart) echo active > "$STUB/is-active-$unit" ;;
              disable) rm -f "$STUB/is-enabled-$unit" ;;
              stop) rm -f "$STUB/is-active-$unit" ;;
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
        self.gate, self.release = root / "home/.local/share/cf-postiz-gate", root / "release"  # %h/... of the units
        self.units, self.env = root / "home/.config/systemd/user", self.gate / "gate.env"
        self.before = root / "before"
        for directory in (self.stub, self.gate, self.release / "deploy"):
            directory.mkdir(parents=True)
        for name, body in STUBS.items():
            executable(self.stub / "bin" / name, body)
        shutil.copytree(ROOT / "deploy/postiz-gate", self.release / "deploy/postiz-gate")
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


# --- the backup -------------------------------------------------------------------------------------------------

@pytest.fixture
def backup(tmp_path, capsys):
    """Write the three receipts, `change` may break them first; returns the path of the linked one.

    The generation is from the writer of postiz_prod_backup.sh, the other two have the shape of the accepted receipts of
    21.12.2026 in /secure/backups/postiz-es-plan."""
    helper = runpy.run_path(str(ROOT / "ops/postiz_backup_checks.py"))
    directory, plan = tmp_path / "backups/20261228T062104Z", tmp_path / "plan"
    directory.mkdir(parents=True)
    plan.mkdir()

    def write(change=None, *, age=timedelta(hours=1)):
        files = {"postiz.dump": "postiz_sql", "temporal-temporal.dump": "temporal_history", "uploads.tar": "postiz_uploads"}
        start = datetime.now(timezone.utc) - age
        stamps = [(start + timedelta(seconds=second)).strftime("%Y-%m-%dT%H:%M:%S.%fZ") for second in range(7)]
        sums = {}
        for name in files:
            (directory / name).write_text(name)
            sums[name] = hashlib.sha256(name.encode()).hexdigest()
        events, checksums = tmp_path / "events", tmp_path / "checksums"
        events.write_text("".join(f"{component} capture {stamps[2]} {stamps[3]}\n"
                                  f"{component} verification {stamps[4]} {stamps[5]}\n" for component in files.values()))
        checksums.write_text("".join(f"{sums[name]}  {name}\n" for name in files))
        capsys.readouterr()
        helper["write_receipt"](events, checksums, directory.name, stamps[5])
        documents = {
            "generation": json.loads(capsys.readouterr().out),
            "visibility": {
                "component": "temporal_visibility", "status": "restored", "full_t02": False,
                "snapshot": {"name": "vis-20261228t061900z", "start": stamps[0], "end": stamps[1],
                             "indices": ["temporal_visibility_v1_dev"], "shards": {"total": 1, "failed": 0, "successful": 1}},
                "restore": {"compare": {"pre": 33, "post": 33, "restored": 33, "changed_during": 0}}},
            "linked": {
                "status": "verified_linked_temporal", "full_t02": False, "confirmed_at": stamps[6],
                "history_generation": str(directory), "visibility_receipt": str(plan / "receipt-20261228T061900Z.json"),
                "visibility_docs": 33, "listed": 3, "described": 2}}
        if change:
            change(documents)
        text = json.dumps(documents["generation"])
        (directory / "receipt.json").write_text(text)
        sums["receipt.json"] = hashlib.sha256(text.encode()).hexdigest()
        (directory / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in sums.items()))
        (plan / "receipt-20261228T061900Z.json").write_text(json.dumps(documents["visibility"]))
        documents["linked"] = {
            "history_sha256": sums["temporal-temporal.dump"],
            "visibility_receipt_sha256": hashlib.sha256(json.dumps(documents["visibility"]).encode()).hexdigest(),
        } | documents["linked"]
        (plan / "linked.json").write_text(json.dumps(documents["linked"]))
        return plan / "linked.json"
    return write


def put(value, document, *keys):
    def change(documents):
        place = documents[document]
        for key in keys[:-1]:
            place = place[key]
        place[keys[-1]] = value
    return change


@pytest.mark.parametrize("status", ["verified_partial", "verified"])
def test_a_linked_restore_and_a_working_gate_allow_the_change(machine, backup, status):
    linked = backup(put(status, "generation", "status"))
    passed(machine.run("before-caddy.sh", machine.write_env(), linked, machine.before), "CADDY MAY BE CHANGED")
    assert machine.before.read_text() == "307\n404\n"
    refused(machine.run("before-caddy.sh", machine.write_env(), linked, machine.before), "already exists")


@pytest.mark.parametrize(("change", "reason"), [
    (put("restored", "linked", "status"), "not a linked restore"),
    (put(0, "linked", "visibility_docs"), "proves nothing"),
    (put(0, "linked", "listed"), "proves nothing"),
    (put(True, "linked", "described"), "proves nothing"),
    (put("20261228T062104Z", "linked", "history_generation"), "relative path"),
    (put("2999-01-01T00:00:00+00:00", "linked", "confirmed_at"), "invalid times of the linked restore"),
    (put("2026-01-01T00:00:00+00:00", "linked", "confirmed_at"), "invalid times of the linked restore"),
    (put("postiz_sql", "visibility", "component"), "Visibility is not restored"),
    (put("snapshot_ok", "visibility", "status"), "Visibility is not restored"),
    (put(32, "visibility", "restore", "compare", "restored"), "Visibility counts differ"),
    (put(34, "visibility", "restore", "compare", "pre"), "Visibility counts differ"),
    (put(34, "visibility", "restore", "compare", "post"), "Visibility counts differ"),
    (put({"total": 2, "failed": 1, "successful": 1}, "visibility", "snapshot", "shards"), "incomplete Visibility snapshot"),
    (put({"total": 0, "failed": 0, "successful": 0}, "visibility", "snapshot", "shards"), "incomplete Visibility snapshot"),
    (put("2026-01-01T00:00:00Z", "visibility", "snapshot", "start"), "the linked restore is older than"),
    (put("2999-01-01T00:00:00Z", "visibility", "snapshot", "end"), "invalid times of the linked restore"),
    (put("failed", "generation", "status"), "invalid receipt"),
    (put("20261227T062104Z", "generation", "generation"), "invalid receipt"),
    (put("absent", "generation", "components", "postiz_sql", "capture", "status"), "postiz_sql is not captured"),
    (put("absent", "generation", "components", "temporal_history", "verification", "status"),
     "temporal_history is not captured and verified"),
    (put("catalog_only", "generation", "components", "temporal_history", "verification", "check"),
     "invalid receipt of temporal_history"),
    (put([], "generation", "components", "postiz_uploads", "artifacts"), "invalid receipt of postiz_uploads"),
])
def test_one_broken_receipt_forbids_the_change(machine, backup, change, reason):
    refused(machine.run("before-caddy.sh", machine.write_env(), backup(change), machine.before), reason)
    assert not machine.before.exists() and not machine.calls


@pytest.mark.parametrize(("hours", "reason"), [(73, "postiz_sql is older than"), (-1, "invalid times of postiz_sql")])
def test_an_old_or_future_backup_forbids_the_change(machine, backup, hours, reason):
    linked = backup(age=timedelta(hours=hours))
    refused(machine.run("before-caddy.sh", machine.write_env(), linked, machine.before), reason)
    assert not machine.before.exists() and not machine.calls


def test_a_damaged_foreign_or_absent_file_forbids_the_change(machine, backup):
    linked = backup()
    generation = Path(json.loads(linked.read_text())["history_generation"])
    (generation / "postiz.dump").write_text("damaged")
    refused(machine.run("before-caddy.sh", machine.write_env(), linked, machine.before), "mismatch: postiz.dump")
    refused(machine.run("before-caddy.sh", machine.write_env(), linked.with_name("none"), machine.before), "STOP")
    refused(machine.run("before-caddy.sh", machine.write_env(), generation / "receipt.json", machine.before), "STOP")
    for foreign in ("receipt.json", "postiz.dump"):  # a file of the generation is not the receipt of Visibility
        linked = backup(put(str(generation / foreign), "linked", "visibility_receipt"))
        refused(machine.run("before-caddy.sh", machine.write_env(), linked, machine.before), "STOP")
    assert not machine.before.exists() and not machine.calls


def test_an_answer_that_curl_did_not_finish_forbids_the_change(machine, backup):
    machine.flag("curl-exit", "18")
    refused(machine.run("before-caddy.sh", machine.write_env(), backup(), machine.before),
            r"/launches: no complete answer \(curl exit 18, got '307'\)")
    assert not machine.before.exists()


# --- the linked restore -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("replaced,reason", [
    ("history", "SQL History is not the one that was restored"),
    ("visibility", "the Visibility receipt is not the one that was restored"),
])
def test_another_backup_under_the_same_path_forbids_the_change(machine, backup, replaced, reason):
    linked = backup()
    restored = passed_receipt(restore_linked(machine, linked))
    given = json.loads(linked.read_text())
    if replaced == "history":
        generation = Path(given["history_generation"])
        old, new = hashlib.sha256(b"temporal-temporal.dump").hexdigest(), hashlib.sha256(b"other").hexdigest()
        (generation / "temporal-temporal.dump").write_bytes(b"other")
        text = (generation / "receipt.json").read_text().replace(old, new)
        sums = (generation / "SHA256SUMS").read_text().replace(old, new).replace(
            hashlib.sha256((generation / "receipt.json").read_bytes()).hexdigest(), hashlib.sha256(text.encode()).hexdigest())
        (generation / "receipt.json").write_text(text)
        (generation / "SHA256SUMS").write_text(sums)
    else:
        witness = Path(given["visibility_receipt"])
        witness.write_text(witness.read_text().replace("vis-20261228t061900z", "vis-20261228t061901z"))
    refused(machine.run("before-caddy.sh", machine.write_env(), restored, machine.before), reason)


def passed_receipt(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return Path(result.stdout.splitlines()[-1])


def restore_linked(machine, linked, **counts):
    given = json.loads(linked.read_text())
    machine.flag("neighbours", "/postiz 05f5986de23e true 2026-12-21T02:42:35Z\n")
    machine.flag("counts", json.dumps({"visibility_docs": 33, "listed": 3, "described": 2, "full_t02": False} | counts))
    return machine.run("../postiz_linked_restore.sh", given["history_generation"], given["visibility_receipt"])


def test_the_linked_restore_writes_the_receipt_that_allows_the_change(machine, backup):
    linked = backup()
    given = json.loads(linked.read_text())
    result = restore_linked(machine, linked)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (f"heavy python3 -B temporal_restore_linked.py --sql-generation {given['history_generation']} "
            f"--visibility-receipt {given['visibility_receipt']}") in machine.calls
    passed(machine.run("before-caddy.sh", machine.write_env(), result.stdout.splitlines()[-1], machine.before),
           "CADDY MAY BE CHANGED")


@pytest.mark.parametrize(("flag", "text", "counts", "reason"), [
    ("neighbour-restarts", "", {}, "a container of prod Postiz changed"),
    ("heavy-exit", "1", {}, "the linked restore failed"),
    ("unused", "", {"described": 0}, "proves nothing"),
])
def test_a_failed_linked_restore_leaves_no_receipt(machine, backup, flag, text, counts, reason):
    linked = backup()
    machine.flag(flag, text)
    refused(restore_linked(machine, linked, **counts), reason)
    assert not list(linked.parent.glob("content-factory-linked-*.json"))


@pytest.mark.parametrize("kind", ["run", "snaprun"])
def test_the_linked_restore_reads_the_journals_of_the_rollout_and_of_a_repeat_snapshot(monkeypatch, kind):
    monkeypatch.syspath_prepend(str(ROOT / "ops"))
    linked = importlib.import_module("temporal_restore_linked")
    stamp = "20261229T031600Z"
    path, final = linked.PLAN_ROOT / f"receipt-{stamp}.json", linked.PLAN_ROOT / f"final-{stamp}.json"
    snapshot = {"name": f"vis-{stamp.lower()}", "uuid": "A" * 22, "indices": [linked.INDEX],
                "start": "2026-12-29T03:16:28.816Z", "end": "2026-12-29T03:16:29.416Z",
                "shards": {"total": 1, "failed": 0, "successful": 1}}
    window = ["2026-12-29T03:15:00+00:00", "2026-12-29T04:15:00+00:00"]
    receipt = {"component": "temporal_visibility", "status": "restored", "full_t02": False, "window": window,
               "journal": str(linked.PLAN_ROOT / f"{kind}-{stamp}.json"), "snapshot": snapshot,
               "repository": {"name": linked.REPOSITORY, "host": str(linked.REPO_ROOT)},
               "measures": {"final_measure": str(final)}}
    journal = {"kind": kind, "ts": stamp, "window": window, "states": ["snapshot_ok", "receipt"], "receipt": str(path),
               "snapshot": snapshot["name"], "snapshot_uuid": snapshot["uuid"], "final_measure": str(final)}
    wrong = [{"kind": "rollback"}, {"snapshot_uuid": "B" * 22}]
    if kind == "run":  # only the rollout repeats the times of the snapshot in its journal
        journal |= {"snapshot_start": snapshot["start"], "snapshot_end": snapshot["end"]}
        wrong.append({"snapshot_end": snapshot["start"]})
    assert linked.parse_visibility(receipt, journal, path, stamp)[3] == final
    for change in wrong:
        with pytest.raises(linked.rehearsal.RehearsalError):
            linked.parse_visibility(receipt, journal | change, path, stamp)


# --- the Caddy route --------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("question", "answer", "reason"), [
    ("ask GET /launches evil.test", "204 ok", "foreign host"),
    ("via /launches", "502 ", "/launches answers '502'"),
    ("via /launches", None, r"/launches: no complete answer \(curl exit 7, got '000'\)"),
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
    first = next(number for number, call in enumerate(machine.calls) if "systemctl" in call)
    assert "curl via /launches" in machine.calls[:first]
    assert machine.calls.index(f"systemctl --user stop {TIMER}") < machine.calls.index(f"systemctl --user stop {SERVICE}")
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


@pytest.mark.parametrize(("service", "timer"), [
    ("disabled active", "enabled inactive"), ("enabled active", "disabled inactive"), ("disabled inactive", "enabled active")])
def test_a_rollback_brings_back_both_states_of_every_unit(machine, service, timer):
    (machine.stub / "listen").unlink()
    passed(install(machine, "first"), "INSTALLED, now run check-gate.sh")
    was = {SERVICE: service.split(), TIMER: timer.split()}
    for unit, (enabled, active) in was.items():
        machine.flag(f"is-enabled-{unit}", enabled + "\n")
        machine.flag(f"is-active-{unit}", active + "\n")
    passed(install(machine, "second"), "INSTALLED, now run check-gate.sh")

    def on(fact, unit, word):
        path = machine.stub / f"{fact}-{unit}"
        return path.exists() and path.read_text().strip() == word
    assert all(on("is-enabled", unit, "enabled") and on("is-active", unit, "active") for unit in was)

    passed(machine.run("restore.sh", machine.root / "second"), f"RESTORED from {machine.root / 'second'}")
    for unit, (enabled, active) in was.items():
        assert on("is-enabled", unit, "enabled") == (enabled == "enabled"), unit
        assert on("is-active", unit, "active") == (active == "active"), unit
    assert (f"systemctl --user stop {SERVICE}" in machine.calls) == ("inactive" in service)  # else Postiz would be 502


@pytest.fixture
def moved(machine):
    """A gate that runs from another directory, as the one of 28.12.2026 does, and the install that moves it."""
    old = machine.root / "volume/postiz-gate/gate.env"
    old.parent.mkdir(parents=True)
    machine.write_env(old)
    old.chmod(0o400)
    machine.units.mkdir(parents=True)
    for source in (machine.release / "deploy/postiz-gate").glob("cf-*"):
        text = source.read_text().replace("EnvironmentFile=%h/.local/share/cf-postiz-gate/gate.env",
                                          f"EnvironmentFile={old}\nExecStartPre=/usr/bin/true")
        (machine.units / source.name).write_text(text)
    for unit in (SERVICE, TIMER):
        machine.flag(f"is-enabled-{unit}", "enabled\n")
        machine.flag(f"is-active-{unit}", "active\n")
    machine.old, machine.old_units = old, {path.name: path.read_text() for path in machine.units.iterdir()}
    facts = (old.read_bytes(), old.stat().st_mtime_ns, old.stat().st_ino)
    machine.old_is_untouched = lambda: (old.read_bytes(), old.stat().st_mtime_ns, old.stat().st_ino) == facts
    passed(install(machine, "saved", CF_POSTIZ_HOSTS="postiz.croscor.com,second.test"), "INSTALLED, now run check-gate.sh")
    return machine


def test_the_move_to_another_directory_and_the_way_back(moved):
    assert f"EnvironmentFile={moved.old}" not in (moved.units / SERVICE).read_text()
    assert "second.test" in moved.env.read_text() and moved.old_is_untouched()
    assert (moved.root / "saved/gate.env").read_bytes() == moved.old.read_bytes()
    moved.route("gated")  # a gate runs before and after, so Caddy keeps its route
    for _ in range(2):  # the second run finds everything in its place
        passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
        assert {path.name: path.read_text() for path in moved.units.iterdir()} == moved.old_units
        assert moved.old_is_untouched() and f"systemctl --user restart {SERVICE}" in moved.calls
        assert not any(verb in call for call in moved.calls for verb in (" stop ", " disable "))
    assert not moved.env.exists()
    passed(install(moved, "again"), "INSTALLED, now run check-gate.sh")


@pytest.mark.parametrize("lost", [True, False])
def test_the_way_back_needs_the_former_file_as_it_was(moved, lost):
    """Lost: the volume of the former gate is closed. Its unit would not start, so the present gate stays."""
    moved.old.unlink()
    if not lost:
        moved.old.write_text("CF_GATE_PORT=8914\n")
    units = {path.name: path.read_text() for path in moved.units.iterdir()}
    refused(moved.run("restore.sh", moved.root / "saved"), "cannot be read or differs from")
    assert {path.name: path.read_text() for path in moved.units.iterdir()} == units and moved.env.exists()
    assert not moved.calls


def test_a_move_does_not_overwrite_a_file_that_no_unit_reads(moved):
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    moved.env.write_text("somebody's\n")
    refused(install(moved, "again"), "exists, but the installed unit reads")
    assert moved.env.read_text() == "somebody's\n" and not (moved.root / "again").exists()


def test_a_second_way_back_does_not_write_the_former_file(moved):
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    moved.old.chmod(0o600)
    moved.old.write_text("edited since\n")
    refused(moved.run("restore.sh", moved.root / "saved"), "cannot be read or differs from")
    assert moved.old.read_text() == "edited since\n"


def test_a_move_that_stops_half_way_leaves_the_former_units(moved):
    """The old process would go on, but after a boot a unit without its environment file does not start."""
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    mv = moved.stub / "bin/mv"
    mv.write_text("#!/bin/sh\necho injected >&2\nexit 1\n")
    mv.chmod(0o755)
    result = install(moved, "again")
    assert result.returncode != 0 and "injected" in result.stderr
    assert {path.name: path.read_text() for path in moved.units.iterdir()} == moved.old_units


def test_a_move_that_stops_at_the_units_can_be_taken_back_and_repeated(moved):
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    stub = moved.stub / "bin/install"
    executable(stub, "echo injected >&2; exit 1")
    result = install(moved, "half")
    assert result.returncode != 0 and "injected" in result.stderr and moved.env.exists()
    stub.unlink()
    passed(moved.run("restore.sh", moved.root / "half"), f"RESTORED from {moved.root / 'half'}")
    assert {path.name: path.read_text() for path in moved.units.iterdir()} == moved.old_units
    assert not moved.env.exists() and moved.old_is_untouched()
    passed(install(moved, "again"), "INSTALLED, now run check-gate.sh")


def test_the_way_back_from_a_state_without_the_mark_of_a_move(moved):
    (moved.root / "saved/moved").unlink()
    moved.old.unlink()
    refused(moved.run("restore.sh", moved.root / "saved"), "cannot be read or differs from")
    assert moved.env.exists() and not moved.calls


def test_the_same_read_only_file_does_not_stop_a_rollback(moved):
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    passed(install(moved, "again"), "INSTALLED, now run check-gate.sh")
    moved.env.chmod(0o400)
    passed(install(moved, "next"), "INSTALLED, now run check-gate.sh")
    shutil.copy(moved.root / "next/gate.env", moved.env)
    moved.env.chmod(0o400)
    passed(moved.run("restore.sh", moved.root / "next"), f"RESTORED from {moved.root / 'next'}")


def test_a_move_needs_the_file_of_the_gate_that_runs(moved):
    passed(moved.run("restore.sh", moved.root / "saved"), f"RESTORED from {moved.root / 'saved'}")
    moved.old.unlink()
    refused(install(moved, "again"), "there would be no way back")
    assert {path.name: path.read_text() for path in moved.units.iterdir()} == moved.old_units
    assert not (moved.root / "again").exists() and not moved.env.exists()


def test_places_that_only_the_config_accepts_stop_the_install(machine):
    """The service used to be restarted with them and then refused every request."""
    (machine.stub / "listen").unlink()
    config = machine.release / "tenants/demo/tenant.yaml"
    config.write_text(config.read_text().replace("lon: 30.5234", "lon: -87.6298", 1))
    result = install(machine, "saved")
    refused(result, "the gate does not start")
    assert "tz Europe/Kyiv does not fit longitude" in result.stderr
    assert not machine.units.exists() and not machine.calls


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

BLOCKS = [textwrap.dedent(block) for block in re.findall(r"(?ms)^ *```bash\n(.*?)^ *```$", README)]


def run_block(text, path="/usr/bin:/bin", after="", **env):
    """Run the block of the instruction that contains `text`."""
    block, = (block for block in BLOCKS if text in block)
    return subprocess.run(["bash", "-c", block + after], capture_output=True, text=True, env={"PATH": path} | env)


def test_every_block_of_the_instruction_is_bash():
    assert len(BLOCKS) >= 5
    for block in BLOCKS:
        result = subprocess.run(["bash", "-n"], input=block, capture_output=True, text=True)
        assert result.returncode == 0, block + result.stderr


def test_the_first_block_of_the_instruction_stops_without_a_release(tmp_path):
    assert run_block("GATE=$HOME").returncode != 0
    missing = {"RELEASE": str(tmp_path / "none"), "OPS": "/earlier/release"}
    assert run_block("GATE=$HOME", **missing).returncode != 0
    assert run_block("GATE=$HOME", after='echo "${OPS-unset}"', **missing).stdout == "unset\n"
    result = run_block("GATE=$HOME", after='echo "$? $OPS $GATE"', RELEASE=str(tmp_path), HOME="/home-of-pavel")
    assert result.stdout == f"0 {tmp_path}/ops/postiz-gate /home-of-pavel/.local/share/cf-postiz-gate\n"


def test_the_gate_and_its_release_are_in_the_directory_of_the_units():
    unit = (ROOT / "deploy/postiz-gate" / SERVICE).read_text(encoding="utf-8")
    directory, = re.findall(r"(?m)^EnvironmentFile=%h/(.+)/gate\.env$", unit)
    variables, = (block for block in BLOCKS if "GATE=$HOME" in block)
    build, = (block for block in BLOCKS if "git archive" in block)
    assert f"GATE=$HOME/{directory}\n" in variables
    assert f"RELEASE=$HOME/{directory}/releases/${{COMMIT:0:12}}\n" in build


def test_the_block_for_caddy_is_the_fragment_of_the_stand_and_drops_the_session_only_for_the_gate():
    def route(text):
        found, = re.findall(r"(?ms)^\troute \{\n(.*?)^\t\}$", text)
        return [line for line in found.splitlines() if not line.strip().startswith("#")]
    block, = (block for block in re.findall(r"(?ms)^```caddy\n(.*?)^```$", README) if "forward_auth" in block)
    fragment = (SCRIPTS / "postiz-gate.caddy").read_text(encoding="utf-8")
    for stand, prod in (("18791", "8913"), ("127.0.0.1:18792", "localhost:4007"), ("127.0.0.1:18793", "localhost:8912")):
        fragment = fragment.replace(stand, prod)
    assert route(block) == route(fragment)
    question, rest = "\n".join(route(block)).split("\t@static")
    for header in ("Cookie", "Authorization"):
        assert f"\t\t\theader_up -{header}\n" in question
    assert "header_up" not in rest


def test_the_stand_asks_the_application_of_prod():
    unit = (ROOT / "deploy/postiz-gate" / SERVICE).read_text(encoding="utf-8")
    module, = re.findall(r"uvicorn (\S+):app_from_env", unit)
    stand = (SCRIPTS / "stand.py").read_text(encoding="utf-8")
    assert re.findall(r"(?m)^from (content_factory\S+) import create_app\b", stand) == [module]


def test_the_instruction_reverts_only_a_commit_that_exists(tmp_path):
    calls = tmp_path / "calls"
    executable(tmp_path / "bin/git", f"""
        echo "$3 ${{!#}}" >> {calls}
        [[ $3 != cat-file || $5 == '0123abcd^{{commit}}' ]]
    """)
    path = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    assert run_block("revert", path).returncode != 0 and not calls.exists()
    assert run_block("revert", path, CADDY_COMMIT="ffff").returncode != 0 and "revert" not in calls.read_text()
    assert run_block("revert", path, CADDY_COMMIT="0123abcd").returncode == 0
    assert calls.read_text().splitlines()[-1] == "revert 0123abcd"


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
                for number, piece in enumerate([ask] if isinstance(ask, bytes) else ask):
                    if number:
                        time.sleep(0.1)
                    connection.sendall(piece)
                time.sleep(wait)
            return (status, "", "", "")
        return module.hanging_factory(port, caddy, list(reached), timeout=0.5)
    return check


@pytest.mark.parametrize("ask", [b"GET /policy/gate HTTP/1.1\r\n\r\n", (b"GET ", b"/policy/gate HTTP/1.1\r\n\r\n")])
def test_a_hang_is_a_question_and_a_wait_until_the_timeout(hang, ask):
    answer, waited, problems = hang(504, ask=ask)
    assert (answer[0], problems) == (504, []) and 0.45 <= waited < 2.5


@pytest.mark.parametrize(("status", "options", "problem"), [
    (502, {"ask": None}, "the factory got no question"),  # used to pass as "factory hangs"
    (502, {"ask": b""}, "the factory got no question"),
    (502, {"ask": b"GET /policy"}, "the factory got no question"),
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
        [ ! -e "$STUB/silent" ] || exit 0
        [ ! -e "$STUB/green" ] || {
          echo "hq-once: content-factory/full is already green on tree 0123abcd0123, 1.0 h ago, 870 s saved"; exit 0; }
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
          *'-m pytest'*)
            [ ! -e "$STUB/suite-does-nothing" ] || exit 0
            bash -c "$script" ;;
          *)
            [ ! -e "$STUB/stand-does-nothing" ] || exit 0
            run=${script%%;*} screens=.cf/p11-release/screens
            rm -rf "$screens"; mkdir -p "$screens"; touch "$screens"/{1..31}.png; echo "${run#run=}" > "$screens/run" ;;
        esac
    """)
    executable(mirror / ".venv/bin/pip", "")
    executable(mirror / ".venv/bin/python", '[ -d .cf ] || exit 1; echo "3 passed in 1.00s"')
    executable(tree / ".claude/skills/verify-content-factory/run.sh", "")
    suite = tree / ".claude/skills/content-factory-merge-platform/release-gate-short.sh"
    suite.parent.mkdir(parents=True)
    suite.write_bytes(SHORT_GATE.read_bytes())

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
    assert "PYTEST rc=0 FROM CACHE, not run now: hq-once: content-factory/full is already green on tree" in result.stdout
    assert result.stdout.splitlines()[-1].startswith("GATE rc=0 pytest=cache ")


def test_a_silent_success_of_hq_once_is_not_a_green_suite(short_gate):
    assert short_gate().returncode == 0  # leaves the mark of a real run behind
    (short_gate.stub / "silent").touch()
    result = short_gate()
    assert result.returncode == 1 and "hq-once named no green tree" in result.stdout
    assert result.stdout.splitlines()[-1] == "GATE rc=1"


@pytest.mark.parametrize("ran_before", [False, True])
def test_a_suite_without_the_mark_of_this_run_from_s3_is_not_green(short_gate, ran_before):
    if ran_before:
        assert short_gate("pytest").returncode == 0  # an older mark stays in the mirror
    (short_gate.stub / "suite-does-nothing").touch()
    result = short_gate("pytest")
    assert result.returncode == 1 and "no mark of this run from S3" in result.stdout
    assert result.stdout.splitlines()[-1].startswith("PYTEST-ONLY rc=1 ")
    result = short_gate()
    assert result.returncode == 1 and result.stdout.splitlines()[-1] == "GATE rc=1"


@pytest.mark.parametrize(("mode", "total"), [
    ("pytest", "PYTEST-ONLY rc=0 "), ("stand", "STAND-ONLY rc=0, the suite was not run ")])
def test_one_leg_alone_does_not_pass_for_the_gate(short_gate, mode, total):
    result = short_gate(mode)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith(total) and "GATE rc=" not in result.stdout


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
