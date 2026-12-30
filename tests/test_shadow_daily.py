"""scripts/shadow_yh_daily.sh with stubs for sudo, docker, the Shabbat guard and the steward digest."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from content_factory import shabbat
from content_factory.config import load_tenant
from content_factory.storage import Store
from test_shadow_verify import write_snapshot

ROOT = Path(__file__).parents[1]
LEGACY_ROOT = "/root/compute/yourhelp-autopost"


def setup(tmp_path: Path, *, shabbat_rc: int = 1, counts: str = "1|0|0", fail: str = "") -> dict:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for script in ("shadow_yh_daily.sh", "shadow_yh_refresh.sh", "shadow_yh_verify.py"):
        shutil.copy2(ROOT / "scripts" / script, repo / "scripts")
    (repo / "src").symlink_to(ROOT / "src")
    (repo / "tenants").symlink_to(ROOT / "tenants")
    python = repo / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    clock = tmp_path / "capture-time"
    driver = python.with_name("capture-test.py")
    driver.write_text(
        "from datetime import datetime\n"
        "from pathlib import Path\n"
        "import sys\n"
        "from content_factory import cli\n"
        "capture = cli.capture_yourhelp\n"
        "def capture_with_test_clock(directory):\n"
        f"    return capture(directory, now=lambda: datetime.fromisoformat(Path({str(clock)!r}).read_text().strip()))\n"
        "cli.capture_yourhelp = capture_with_test_clock\n"
        "cli.app(args=sys.argv[3:])\n"
    )
    python.write_text(f'#!/bin/sh\ncase " $* " in *" capture-yourhelp "*)\n'
                      f'  exec "{sys.executable}" "{driver}" "$@" ;;\nesac\n'
                      f'case "$*" in "-m content_factory.shadow_evidence "*)\n'
                      f'  echo "retained history $3" >>"{tmp_path / "calls.log"}" ;;\nesac\n'
                      f'exec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    home = tmp_path / "home"
    guard = home / "www/server-root/scripts/lib/shabbat.py"
    guard.parent.mkdir(parents=True)
    guard.write_text(f"raise SystemExit({shabbat_rc})\n")
    notify = home / "www/server-root/scripts/steward/notify.py"
    notify.parent.mkdir(parents=True)
    notify.write_text(f"import sys\nopen({str(tmp_path / 'notify.log')!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    clock.write_text("2026-12-11T04:00:00Z\n")
    (bin_dir / "date").write_text(
        f'#!/bin/sh\nif [ "$*" = "-u +%Y-%m-%dT%H:%M:%SZ" ]; then\n'
        f'  cat "{clock}"\nelse\n  exec /bin/date "$@"\nfi\n')
    (bin_dir / "sudo").write_text(
        f'#!/bin/sh\necho "sudo $*" >>"{log}"\n[ "$1" = -n ] && shift\n'
        f'case "$2" in if=/root/compute/yourhelp-autopost/*)\n'
        f'  file="if={tmp_path}/source/${{2##*/}}"; shift 2; exec dd "$file" "$@";;\nesac\n'
        f'case "$3" in /root/compute/yourhelp-autopost/*)\n'
        f'  cat "{tmp_path}/source/${{3##*/}}" || exit $?\n'
        f'  if [ "${{3##*/}}" = posted.jsonl ] && [ -f "{clock}.after" ]; then\n'
        f'     cp "{clock}.after" "{clock}"\n  fi\n  exit 0;;\nesac\nexec "$@"\n')
    state = tmp_path / "state"
    (state / "factory-db").mkdir(parents=True)
    (state / "compose.env").write_text("CFS_FACTORY_REV=test\n")
    fork = tmp_path / "fork"
    (fork / "deploy").mkdir(parents=True)
    compose = fork / "deploy/compose.shadow.yml"
    compose.touch()
    factory_id, postgres_id = "a" * 64, "b" * 64
    for service, container, mount in (
        ("cfs-factory", factory_id, {"Source": str(state / "factory-db"), "Destination": "/var/lib/cfs-factory"}),
        ("cfs-postgres", postgres_id, {"Type": "volume", "Name": "postiz-cf-shadow_cfs-postgres-data",
                                      "Destination": "/var/lib/postgresql/data"}),
    ):
        labels = {"com.docker.compose.project": "postiz-cf-shadow", "com.docker.compose.service": service,
                  "com.docker.compose.project.config_files": str(compose)}
        (bin_dir / f"{container}.json").write_text(
            json.dumps([{"Id": container, "Config": {"Labels": labels}, "Mounts": [mount], "State": {"Running": False}}])
        )
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\necho "docker $*" >>{log}\n'
        f'case "$*" in "ps "*cfs-postgres) echo "{postgres_id}"; exit 0;;\n'
        f' "ps "*cfs-factory) echo "{factory_id}"; exit 0;;\n'
        f' "inspect "*) cat "{bin_dir}/$2.json"; exit $?;;\n'
        f' "exec "*psql*) echo "{counts}"; exit 0;; esac\n'
        f'case "$*" in *" {fail} "*|*" {fail}") [ -n "{fail}" ] && exit 1;; esac\n'
        'exit 0\n')
    for stub in ("sudo", "docker", "date"):
        (bin_dir / stub).chmod(0o755)
    source = write_snapshot(tmp_path / "source")
    return {"repo": repo, "home": home, "bin": bin_dir, "log": log, "state": state, "fork": fork, "source": source,
            "db": state / "factory-db/shadow.sqlite3", "match": state / "factory-db/shadow.match.json",
            "notify": tmp_path / "notify.log", "clock": clock, "guard": guard}


def run(env: dict, *, source_override: bool = False, factory_db: Path | str = "") -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(env["repo"] / "scripts/shadow_yh_daily.sh"), str(env["state"]), str(env["fork"])],
                          env={**os.environ, "HOME": str(env["home"]), "PATH": f"{env['bin']}:{os.environ['PATH']}",
                               "CFS_YH_SOURCE": str(env["source"]) if source_override else "",
                               "CFS_YH_FACTORY_DB": str(factory_db)},
                          capture_output=True, text=True, timeout=180)


def calls(env: dict) -> list[str]:
    return env["log"].read_text().splitlines() if env["log"].exists() else []


def fake_sleep(env: dict, body: str = "") -> None:
    sleeper = env["bin"] / "sleep"
    sleeper.write_text(f'#!/bin/sh\necho "sleep $*" >>"{env["log"]}"\n' + body)
    sleeper.chmod(0o755)


def test_a_clean_run_stops_refreshes_starts_and_verifies_in_order_and_leaves_no_snapshot(tmp_path):
    env = setup(tmp_path)
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    actions = [line for line in calls(env) if line.startswith(("sudo ", "docker compose ", "docker exec "))]
    assert [line.split(" -- ")[0] for line in actions[:6]] == ["sudo -n cat"] * 6
    assert [line.rsplit("/", 1)[-1] for line in actions[:6]] == ["slots.json", "slots-state.json", "posted.jsonl"] * 2
    assert len(actions) == 9 and actions[6].endswith(" stop cfs-factory")
    assert " up -d " in actions[7] and actions[7].endswith(" cfs-factory")
    assert "psql -X -h /var/run/postgresql -p 5432" in actions[8]
    ordered = calls(env)
    assert ordered.index("retained history --check") < ordered.index(actions[6])
    assert ordered.index(actions[6]) < ordered.index("retained history --retain") < ordered.index(actions[7])
    assert "total=3 published=2 planned=1" in done.stdout and done.stdout.count(" PASS\n") == 5
    lines = done.stdout.splitlines()
    match_line = "match day=2026-12-10 matched=true streak=3 mismatches=0"
    assert lines.count(match_line) == 1
    assert lines.index("verify check 5 PASS") < lines.index(match_line)
    rows = json.loads(env["match"].read_text())
    assert [len(row.pop("compared")) for row in rows][:2] == [0, 0]
    assert rows == [
        {"day": f"2026-12-{day:02d}", "matched": True, "streak": day - 7, "mismatches": [],
         "captured_at": "2026-12-11T04:00:00Z", "evidence_version": 3,
         "baseline_sha256": shabbat.fingerprint(shabbat.baseline())} for day in (8, 9, 10)]
    assert env["db"].is_file()
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]
    assert "SECRET" not in done.stdout + done.stderr and "secret-host" not in done.stdout + done.stderr
    assert not env["notify"].exists()


def working_db(env: dict) -> Path:
    """An untouched working database, registered from the tenant file the run itself uses."""
    db = env["state"].parent / "factory/factory.sqlite3"
    with Store(db) as store:
        store.migrate()
        store.register(load_tenant(ROOT / "tenants/yourhelp/tenant.yaml"))
    return db


def test_a_paired_working_database_is_passed_to_the_match_and_gets_no_new_files(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    report = env["match"].read_bytes()
    db = working_db(env)
    (env["source"] / ".tgcamp-handoff.json").write_text(json.dumps({"cf_db": str(db), "legacy_root": LEGACY_ROOT}))
    before = {path.name: path.read_bytes() for path in db.parent.iterdir()}
    done = run(env, factory_db=db)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "factory database sidecars before=none after=none\n" in done.stdout
    assert done.stdout.count("match day=") == 3 and str(db) not in done.stdout + done.stderr
    assert {path.name: path.read_bytes() for path in db.parent.iterdir()} == before
    assert env["match"].read_bytes() == report
    assert f"sudo -n dd if={LEGACY_ROOT}/.tgcamp-handoff.json iflag=nofollow bs=4096 count=1 status=none" in calls(env)


@pytest.mark.parametrize("fault", ["path", "root", "extra key", "broken", "absent", "relative", "symlink"])
def test_a_working_database_outside_the_handoff_pair_refuses_the_match_before_the_stop(tmp_path, fault):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    report, shadow = env["match"].read_bytes(), (env["db"].stat().st_ino, env["db"].read_bytes())
    db = "factory.sqlite3" if fault == "relative" else working_db(env)
    pair = {"cf_db": str(db), "legacy_root": LEGACY_ROOT} | {
        "path": {"cf_db": f"{db}.other"}, "root": {"legacy_root": "/elsewhere"}, "extra key": {"more": 1}}.get(fault, {})
    config = env["source"] / ".tgcamp-handoff.json"
    if fault == "symlink":
        config.symlink_to("pair.json")  # a valid pair behind it
    if fault != "absent":
        config.write_text("{" if fault == "broken" else json.dumps(pair))
    done = run(env, factory_db=db)
    assert done.returncode == 1 and "match day=" not in done.stdout
    assert "match refused: CFS_YH_FACTORY_DB is not cf_db of the handoff configuration" in done.stderr
    assert "match refused" in env["notify"].read_text()
    assert "Service: not touched" in done.stderr and sum(" stop " in line for line in calls(env)) == 1
    assert (env["db"].stat().st_ino, env["db"].read_bytes()) == shadow
    assert str(db) not in done.stdout + done.stderr and env["match"].read_bytes() == report


def test_a_working_database_that_cannot_be_read_fails_the_match(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    report, db = env["match"].read_bytes(), tmp_path / "absent.sqlite3"
    (env["source"] / ".tgcamp-handoff.json").write_text(json.dumps({"cf_db": str(db), "legacy_root": LEGACY_ROOT}))
    done = run(env, factory_db=db)
    assert done.returncode == 1 and "match (exit 1)" in done.stderr and "match day=" not in done.stdout
    assert env["match"].read_bytes() == report and not db.exists()


def test_the_shabbat_window_or_an_unknown_one_touches_nothing(tmp_path):
    for rc, code, word in ((0, 0, "skip: Shabbat window"), (2, 1, "unknown")):
        env = setup(tmp_path / str(rc), shabbat_rc=rc)
        done = run(env)
        assert done.returncode == code and word in done.stdout + done.stderr
        assert calls(env) == [] and not env["db"].exists() and not env["match"].exists()


def test_a_failed_stop_skips_the_refresh_but_starts_the_factory_and_reports(tmp_path):
    env = setup(tmp_path, fail="stop")
    done = run(env)
    assert done.returncode == 1 and "stop cfs-factory" in done.stderr
    assert any(" up -d " in line for line in calls(env)) and not env["db"].exists()
    assert "Shadow YourHelp" in env["notify"].read_text()
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]


def test_same_factory_running_after_stop_blocks_the_first_refresh(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].stat().st_ino, env["db"].read_bytes(), env["match"].read_bytes()
    env["clock"].write_text("2026-12-12T04:00:00Z\n")
    docker = env["bin"] / "docker"
    inspect = env["bin"] / ("a" * 64 + ".json")
    docker.write_text(docker.read_text().replace(
        'case "$*" in "ps "',
        f'case "$*" in *" stop "*) sed -i \'s/"Running": false/"Running": true/\' "{inspect}";; esac\n'
        'case "$*" in "ps "',
        1,
    ))
    done = run(env)
    assert "phase stop rc=0" in done.stdout
    assert json.loads(inspect.read_text())[0]["State"]["Running"] is True
    assert done.returncode == 1, done.stdout + done.stderr
    assert "refresh blocked: stopped ownership" in done.stderr and "Service: running" in done.stderr
    assert "phase start#1 rc=0" in done.stdout
    assert "phase refresh" not in done.stdout and "match day=" not in done.stdout
    assert (env["db"].stat().st_ino, env["db"].read_bytes(), env["match"].read_bytes()) == before


def test_postiz_with_a_post_fails_the_run(tmp_path):
    env = setup(tmp_path, counts="1|0|1")
    done = run(env)
    assert done.returncode == 1 and "verify check 4 FAIL" in done.stdout and "verify" in done.stderr
    assert "match day=" not in done.stdout and not env["match"].exists()


def test_a_policy_mismatch_is_recorded_and_logged_without_ids(tmp_path):
    env = setup(tmp_path)
    path = env["source"] / "slots-state.json"
    state = json.loads(path.read_text())
    state["p1"]["ts"] = "2026-12-10T03:00:00+02:00"
    path.write_text(json.dumps(state))
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "match day=2026-12-10 matched=false streak=0 mismatches=1\n" in done.stdout
    assert "p1" not in done.stdout and "outside working hours" not in done.stdout
    row = json.loads(env["match"].read_text())[-1]
    assert row["mismatches"] == [{"channel_id": "yourhelp-fb", "legacy_id": "p1",
                                  "reason": "policy:outside working hours"}]


def test_an_unreadable_source_keeps_the_old_db_without_restarting_the_factory(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    working = env["db"].read_bytes()
    evidence = env["match"].read_bytes()
    (env["source"] / "posted.jsonl").unlink()
    done = run(env)
    assert done.returncode == 1 and "snapshot posted.jsonl" in done.stderr
    assert env["db"].read_bytes() == working
    assert env["match"].read_bytes() == evidence and "match day=" not in done.stdout
    assert sum(" up -d " in line for line in calls(env)) == 1
    assert sum(" stop " in line for line in calls(env)) == 1
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]


def test_sunday_fills_friday_after_saturday_skip_and_uses_the_pre_read_clock(tmp_path):
    env = setup(tmp_path)
    for day in ("09", "10", "11"):
        env["clock"].write_text(f"2026-12-{day}T04:00:00Z\n")
        done = run(env)
        assert done.returncode == 0, done.stdout + done.stderr
    before = env["match"].read_bytes()
    env["clock"].write_text("2026-12-12T04:00:00Z\n")
    env["guard"].write_text("raise SystemExit(0)\n")
    assert "skip: Shabbat window" in run(env).stdout
    assert env["match"].read_bytes() == before

    env["guard"].write_text("raise SystemExit(1)\n")
    env["clock"].write_text("2026-12-13T04:00:00Z\n")
    env["clock"].with_suffix(".after").write_text("2026-12-14T04:00:00Z\n")
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "match day=2026-12-11 matched=true streak=6 mismatches=0\n" in done.stdout
    assert "match day=2026-12-12 matched=true streak=7 mismatches=0\n" in done.stdout
    assert "match day=2026-12-13" not in done.stdout
    assert json.loads(env["match"].read_text())[-1]["captured_at"] == "2026-12-13T04:00:00Z"
    env["clock"].with_suffix(".after").unlink()
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "match day=2026-12-13 matched=true streak=8 mismatches=0\n" in done.stdout


def test_sunday_backfill_records_an_orphan_and_keeps_the_gap_in_the_streak(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    env["clock"].write_text("2026-12-13T04:00:00Z\n")
    journal = env["source"] / "posted.jsonl"
    before = journal.read_text()
    journal.write_text(before + json.dumps({"id": "ORPHAN-PRIVATE", "ts": "2026-12-11T12:00+02:00",
                                           "result": {"fb": {"post_id": "receipt"}}}) + "\n")
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "match day=2026-12-11 matched=false streak=0 mismatches=1\n" in done.stdout
    assert "match day=2026-12-12 matched=true streak=1 mismatches=0\n" in done.stdout
    assert "ORPHAN-PRIVATE" not in done.stdout + done.stderr
    recorded = env["match"].read_bytes()
    journal.write_text(before)
    assert run(env).returncode == 0
    assert env["match"].read_bytes() == recorded


def test_refresh_of_override_files_cannot_record_a_day(tmp_path):
    env = setup(tmp_path)
    done = run(env, source_override=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert env["db"].is_file() and not env["match"].exists()
    assert "skip: match requires the authoritative YourHelp source" in done.stdout


def test_override_cannot_replace_an_authoritative_database(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    done = run(env, source_override=True)
    assert done.returncode == 1 and "manual refresh requires a separate diagnostic database" in done.stderr
    assert sum(" stop " in line for line in calls(env)) == 1
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


def test_stable_malformed_journal_is_rejected_before_stop(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    journal = env["source"] / "posted.jsonl"
    with journal.open("a") as file:
        file.write(json.dumps({"id": "p1", "ts": "2026-12-10T12:03", "ch": "fb", "progress": ["bad"]}) + "\n")
    done = run(env)
    assert done.returncode == 1 and "snapshot capture or import" in done.stderr
    assert sum(" stop " in line for line in calls(env)) == 1
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


def test_refresh_refuses_inputs_changed_after_capture(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    refresh = env["repo"] / "scripts/shadow_yh_refresh.sh"
    refresh.rename(refresh.with_suffix(".original"))
    refresh.write_text('#!/bin/sh\nprintf "\\n" >>"$1/slots.json"\n'
                       'exec bash "${0%.sh}.original" "$@"\n')
    done = run(env)
    assert done.returncode == 1 and "refresh: retained history check failed (exit 1)" in done.stderr
    assert "match day=" not in done.stdout
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


@pytest.mark.parametrize("change", ["database", "sidecar"])
def test_refresh_will_not_swap_after_a_change_during_refresh(tmp_path, change):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    verify = env["repo"] / "scripts/shadow_yh_verify.py"
    original = verify.with_name("shadow_yh_verify_original.py")
    verify.rename(original)
    mutation = ("    stat = old.stat()\n    os.utime(old, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))\n"
                if change == "database" else '    old.with_suffix(".sqlite3-shm").touch()\n')
    verify.write_text(
        "import os, runpy, sys\nfrom pathlib import Path\n"
        "target = Path(sys.argv[sys.argv.index('--db') + 1])\n"
        "if '--sends-only' in sys.argv and target.parent.name.startswith('.shadow-yh-refresh.'):\n"
        f"    old = Path({str(env['db'])!r})\n"
        + mutation + f"runpy.run_path({str(original)!r}, run_name='__main__')\n"
    )
    done = run(env)
    reason = "current database changed" if change == "database" else "current SQLite sidecar"
    assert done.returncode == 1 and f"refresh: {reason} (exit 1)" in done.stderr
    assert "match day=" not in done.stdout and "refresh recovery" not in done.stdout
    assert "phase refresh-retry" not in done.stdout
    if change == "sidecar":
        assert env["db"].with_suffix(".sqlite3-shm").is_file()
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


def test_persistent_wal_keeps_the_stale_database_and_report_until_a_later_clean_run(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    fake_sleep(env)
    with closing(sqlite3.connect(env["db"])) as db:
        db.execute("UPDATE event_log SET at='2026-12-10T12:00:00+00:00' WHERE event='legacy_import_run'")
        db.commit()
    before = env["db"].read_bytes(), env["match"].read_bytes()
    with closing(sqlite3.connect(env["db"])) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM event_log").fetchone()
        sidecars = [env["db"].with_name(env["db"].name + suffix) for suffix in ("-wal", "-shm")]
        assert all(path.exists() for path in sidecars)
        blocked = run(env)
        assert blocked.returncode == 1
        assert "phase snapshot rc=0" in blocked.stdout and "phase stop rc=0" in blocked.stdout
        assert blocked.stdout.count("phase refresh rc=75") == 1 and "phase refresh-retry" not in blocked.stdout
        assert calls(env).count("sleep 5") == 18
        assert all(f"verify check {i} PASS" in blocked.stdout for i in range(1, 5))
        assert "verify check 5 FAIL" in blocked.stdout and "match day=" not in blocked.stdout
        assert "refresh: current SQLite sidecar (exit 75), still present after waiting up to 90 s" in blocked.stderr
        assert "DB unchanged" in blocked.stderr and "Service: running" in blocked.stderr
        assert all(path.exists() for path in sidecars)
        assert (env["db"].read_bytes(), env["match"].read_bytes()) == before
    recovered = run(env)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert recovered.stdout.count(" PASS\n") == 5 and "matched=true" in recovered.stdout


@pytest.mark.parametrize("during_grace", ["clear", "dangling", "database_changed", "snapshot_changed", "running", "guard"])
def test_one_sidecar_recovery_rechecks_the_stopped_owner_database_and_snapshot(tmp_path, during_grace):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    env["clock"].write_text("2026-12-12T04:00:00Z\n")
    docker = env["bin"] / "docker"
    sidecar = env["db"].with_name("shadow.sqlite3-shm")
    target_db = env["db"].with_name("target.sqlite3")
    env["db"].rename(target_db)
    env["db"].symlink_to(target_db.name)
    target_sidecar = target_db.with_suffix(".sqlite3-journal")
    # Model files present at stop under both names of the database.
    target_setup = (f'ln -s missing-journal "{target_sidecar}"' if during_grace == "dangling"
                    else f'touch "{target_sidecar}"')
    docker.write_text(docker.read_text().replace(
        'case "$*" in "ps "', f'case "$*" in *" stop "*) touch "{sidecar}"; {target_setup};; esac\n'
        'case "$*" in "ps "', 1))
    refresh = env["repo"] / "scripts/shadow_yh_refresh.sh"
    original = refresh.with_suffix(".original")
    refresh.rename(original)
    snap_path = tmp_path / "snapshot-path"
    refresh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >"{snap_path}"\nexec bash "{original}" "$@"\n')
    after_clear = {
        "clear": "",
        "dangling": "",
        "database_changed": f'touch -m -d "2000-01-01 UTC" "{env["db"]}"\n',
        "snapshot_changed": f'printf "\\n" >>"$(cat "{snap_path}")/slots.json"\n',
        "running": f'sed -i \'s/"Running": false/"Running": true/\' "{env["bin"] / ("a" * 64 + ".json")}"\n',
        "guard": f'echo "raise SystemExit(0)" >"{env["guard"]}"\n',
    }[during_grace]
    # The fixture stands in for SQLite closing the two files at different times.
    clear_target = "" if during_grace == "dangling" else f'unlink "{target_sidecar}"\n' + after_clear
    fake_sleep(env, f'case $(grep -c "^sleep " "{env["log"]}") in\n'
                    f'  1) unlink "{sidecar}";;\n  3) {clear_target or ":"};;\nesac\n')
    done = run(env)
    assert done.stdout.count("phase refresh rc=75") == 1 and "refresh recovery: current SQLite sidecar" in done.stdout
    assert not sidecar.exists()
    assert str(tmp_path) not in done.stdout + done.stderr
    if during_grace == "dangling":
        assert calls(env).count("sleep 5") == 18
        assert target_sidecar.is_symlink() and not target_sidecar.exists()
        assert target_sidecar.readlink() == Path("missing-journal")
        assert "still present after waiting up to 90 s" in done.stderr
        assert "phase refresh-retry" not in done.stdout
    else:
        assert calls(env).count("sleep 5") == 3 and not target_sidecar.exists()
    if during_grace == "clear":
        assert done.returncode == 0, done.stdout + done.stderr
        assert done.stdout.count("phase refresh-retry rc=0") == 1
        assert not env["db"].is_symlink() and target_db.read_bytes() == before[0]
        assert done.stdout.count(" PASS\n") == 5 and "match day=2026-12-11 matched=true" in done.stdout
        return
    assert done.returncode == 1
    assert "match day=" not in done.stdout
    assert env["db"].readlink() == Path(target_db.name)
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before
    if during_grace in ("running", "guard"):
        assert "refresh recovery blocked" in done.stderr and "phase refresh-retry" not in done.stdout
    elif during_grace != "dangling":
        assert done.stdout.count("phase refresh-retry rc=1") == 1
        reason = "current database changed" if during_grace == "database_changed" else "retained history check failed"
        assert f"refresh: {reason} (exit 1)" in done.stderr


@pytest.mark.parametrize("use_real_refresh", [False, True])
def test_clean_verify_cannot_credit_a_no_apply_run(tmp_path, use_real_refresh):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    refresh = env["repo"] / "scripts/shadow_yh_refresh.sh"
    dry_run = 'echo "dry-run importer=yourhelp tenant=yourhelp total=3 published=2 planned=1"'
    if use_real_refresh:
        original = refresh.with_suffix(".original")
        refresh.rename(original)
        refresh.write_text(f'#!/bin/sh\n{dry_run} >"$4"\nexec bash "{original}" "$@"\n')
        expected = "refresh: missing applied import summary"
    else:
        refresh.write_text(f'#!/bin/sh\n{dry_run}\n')
        expected = "refresh: database was not replaced"
    done = run(env)
    assert done.returncode == 1 and expected in done.stderr
    assert done.stdout.count(" PASS\n") == 5 and "match day=" not in done.stdout
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


def test_stale_capture_is_rejected_with_a_fixed_reason_before_stop(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    before = env["db"].read_bytes(), env["match"].read_bytes()
    env["clock"].write_text("2026-12-11T03:59:59Z\n")
    done = run(env)
    assert done.returncode == 1 and "retained history: stale capture" in done.stderr
    assert "retained history: stale capture" in env["notify"].read_text()
    assert "phase stop" not in done.stdout and "match day=" not in done.stdout
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == before


@pytest.mark.parametrize("sunday_failure", ["missing", "unstable"])
def test_monday_retries_friday_after_a_failed_sunday_capture(tmp_path, sunday_failure):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    env["clock"].write_text("2026-12-12T04:00:00Z\n")
    env["guard"].write_text("raise SystemExit(0)\n")
    assert "skip: Shabbat window" in run(env).stdout
    env["guard"].write_text("raise SystemExit(1)\n")
    env["clock"].write_text("2026-12-13T04:00:00Z\n")

    journal = env["source"] / "posted.jsonl"
    before = journal.read_bytes()
    sudo = env["bin"] / "sudo"
    original = sudo.read_text()
    # Change one source just after the first complete read. Both generations are individually readable.
    if sunday_failure == "unstable":
        sudo.write_text(original.replace('  if [ "${3##*/}" = posted.jsonl ]',
                                        f'  [ "${{3##*/}}" != posted.jsonl ] || printf "\\n" >>"{journal}"\n'
                                        '  if [ "${3##*/}" = posted.jsonl ]'))
    else:
        journal.unlink()
    recorded = env["db"].read_bytes(), env["match"].read_bytes()
    done = run(env)
    expected_error = "unstable YourHelp snapshot" if sunday_failure == "unstable" else "snapshot posted.jsonl"
    assert done.returncode == 1 and expected_error in done.stderr
    assert "match day=" not in done.stdout
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == recorded
    assert sum(" stop " in line for line in calls(env)) == 1

    sudo.write_text(original)
    journal.write_bytes(before)
    env["clock"].write_text("2026-12-14T04:00:00Z\n")
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [line.split()[1] for line in done.stdout.splitlines() if line.startswith("match day=")] == [
        "day=2026-12-11", "day=2026-12-12", "day=2026-12-13"]
    assert "match day=2026-12-13 matched=true streak=6 mismatches=0" in done.stdout


def test_canonical_import_keeps_a_covered_plan_without_an_attempt(tmp_path):
    env = setup(tmp_path)
    plan = env["source"] / "slots.json"
    rows = json.loads(plan.read_text())
    rows.append(rows[0] | {"id": "untouched-plan", "at": "2026-12-10T16:00"})
    plan.write_text(json.dumps(rows))
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "match day=2026-12-10 matched=true streak=3 mismatches=0" in done.stdout


@pytest.mark.parametrize("retained_receipt", [False, True])
def test_recompare_prior_pass_when_a_plan_disappears(tmp_path, retained_receipt):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    plan = env["source"] / "slots.json"
    if retained_receipt:
        # A complete ledger still supports the date when every plan row has gone.
        plan.write_text("[]")
    else:
        # A new confirmed publication keeps the aggregate count equal despite the lost evidence.
        rows = [row for row in json.loads(plan.read_text()) if row["id"] != "p2"]
        rows.append(rows[0] | {"id": "replacement"})
        plan.write_text(json.dumps(rows))
        for name in ("slots-state.json", "posted.jsonl"):
            path = env["source"] / name
            path.write_text(path.read_text().replace("p2", "replacement"))
    recorded = env["db"].read_bytes(), env["match"].read_bytes()
    done = run(env)
    if retained_receipt:
        assert done.returncode == 0, done.stdout + done.stderr
        assert "match day=2026-12-10 matched=false streak=0 mismatches=2" in done.stdout
        assert json.loads(env["match"].read_text())[-1]["mismatches"] == [
            {"channel_id": "yourhelp-fb", "reason": "receipt_without_legacy_slot", "legacy_id": slot_id}
            for slot_id in ("p1", "p2")]
    else:
        assert done.returncode == 1 and "retained history" in done.stderr
        assert sum(" stop " in line for line in calls(env)) == 1
        assert "match day=" not in done.stdout
        assert (env["db"].read_bytes(), env["match"].read_bytes()) == recorded


def test_moved_confirmed_receipt_does_not_make_its_old_day_empty(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    recorded = env["db"].read_bytes(), env["match"].read_bytes()
    for name in ("slots-state.json", "posted.jsonl"):
        path = env["source"] / name
        path.write_text(path.read_text().replace("2026-12-10T12:03", "2026-12-11T12:03"))
    env["clock"].write_text("2026-12-12T04:00:00Z\n")
    done = run(env)
    assert done.returncode == 1 and "retained history" in done.stderr
    assert sum(" stop " in line for line in calls(env)) == 1
    assert "match day=" not in done.stdout
    assert (env["db"].read_bytes(), env["match"].read_bytes()) == recorded


def test_preflight_sees_confirmed_history_in_the_running_databases_wal(tmp_path):
    env = setup(tmp_path)
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    before = env["db"].read_bytes(), env["match"].read_bytes()
    db = sqlite3.connect(env["db"])
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("UPDATE delivery SET created_at='2026-12-09T10:03:00+00:00' WHERE state='published'")
        db.commit()
        assert env["db"].read_bytes() == before[0]
        done = run(env)
        assert done.returncode == 1 and "retained history" in done.stderr
        assert sum(" stop " in line for line in calls(env)) == 1
        assert (env["db"].read_bytes(), env["match"].read_bytes()) == before
    finally:
        db.close()


def test_first_authoritative_capture_with_only_orphans_records_a_mismatch(tmp_path):
    env = setup(tmp_path)
    (env["source"] / "slots.json").write_text("[]")
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(env["match"].read_text())[-1]
    assert not report["matched"] and report["streak"] == 0
    assert report["mismatches"] == [
        {"channel_id": "yourhelp-fb", "reason": "receipt_without_legacy_slot", "legacy_id": legacy_id}
        for legacy_id in ("p1", "p2")]


def test_orphan_evidence_survives_a_swap_without_a_report(tmp_path):
    env = setup(tmp_path)
    plan = env["source"] / "slots.json"
    state = env["source"] / "slots-state.json"
    journal = env["source"] / "posted.jsonl"
    env["clock"].write_text("2025-02-06T04:00:00Z\n")
    rows = json.loads(plan.read_text())
    rows[0]["at"], rows[1]["at"] = "2025-02-04T12:00", "2025-02-05T12:00"
    plan.write_text(json.dumps(rows))
    saved = json.loads(state.read_text())
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    for row, record in zip(rows, records, strict=False):
        saved[row["id"]]["ts"] = record["ts"] = row["at"]
    state.write_text(json.dumps(saved))
    journal.write_text("\n".join(map(json.dumps, records)) + "\n")
    original = run(env)
    assert original.returncode == 0, original.stdout + original.stderr
    original_db, original_report = env["db"].read_bytes(), env["match"].read_bytes()

    # Capture A retains the receipt. Postiz fails after the DB swap and before the day's report.
    plan.write_text(json.dumps(rows[1:]))
    docker = env["bin"] / "docker"
    original_docker = docker.read_text()
    docker.write_text(original_docker.replace('echo "1|0|0"', 'echo "1|0|1"'))
    failed = run(env)
    assert failed.returncode == 1 and "verify check 4 FAIL" in failed.stdout
    assert "match day=" not in failed.stdout and "total=" not in failed.stdout
    assert env["db"].read_bytes() != original_db and env["match"].read_bytes() == original_report

    # Capture B loses even the orphan receipt. Publication p2 on the 5th still supplies valid history.
    docker.write_text(original_docker)
    state.write_text(json.dumps({"p2": saved["p2"]}))
    journal.write_text(json.dumps(records[1]) + "\n")
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    report = {row["day"]: row for row in json.loads(env["match"].read_text())}
    assert report["2025-02-04"]["mismatches"] == [
        {"channel_id": "yourhelp-fb", "reason": "receipt_without_legacy_slot", "legacy_id": "p1"}]
    assert report["2025-02-04"]["streak"] == 0 and report["2025-02-05"]["streak"] == 1
