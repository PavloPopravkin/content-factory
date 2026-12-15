"""scripts/shadow_yh_daily.sh with stubs for sudo, docker, the Shabbat guard and the steward digest."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from test_shadow_verify import write_snapshot

ROOT = Path(__file__).parents[1]


def setup(tmp_path: Path, *, shabbat_rc: int = 1, counts: str = "1|0|0", fail: str = "") -> dict:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for script in ("shadow_yh_daily.sh", "shadow_yh_refresh.sh", "shadow_yh_verify.py"):
        shutil.copy2(ROOT / "scripts" / script, repo / "scripts")
    (repo / "src").symlink_to(ROOT / "src")
    (repo / "tenants").symlink_to(ROOT / "tenants")
    python = repo / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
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
    (bin_dir / "sudo").write_text(f'#!/bin/sh\necho "sudo $*" >>{log}\n[ "$1" = -n ] && shift\nexec "$@"\n')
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
            json.dumps([{"Id": container, "Config": {"Labels": labels}, "Mounts": [mount]}])
        )
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\necho "docker $*" >>{log}\n'
        f'case "$*" in "ps "*cfs-postgres) echo "{postgres_id}"; exit 0;;\n'
        f' "ps "*cfs-factory) echo "{factory_id}"; exit 0;;\n'
        f' "inspect "*) cat "{bin_dir}/$2.json"; exit $?;;\n'
        f' "exec "*psql*) echo "{counts}"; exit 0;; esac\n'
        f'case "$*" in *" {fail} "*|*" {fail}") [ -n "{fail}" ] && exit 1;; esac\n'
        'exit 0\n')
    for stub in ("sudo", "docker"):
        (bin_dir / stub).chmod(0o755)
    source = write_snapshot(tmp_path / "source")
    return {"repo": repo, "home": home, "bin": bin_dir, "log": log, "state": state, "fork": fork, "source": source,
            "db": state / "factory-db/shadow.sqlite3", "notify": tmp_path / "notify.log"}


def run(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(env["repo"] / "scripts/shadow_yh_daily.sh"), str(env["state"]), str(env["fork"])],
                          env={**os.environ, "HOME": str(env["home"]), "PATH": f"{env['bin']}:{os.environ['PATH']}",
                               "CFS_YH_SOURCE": str(env["source"])},
                          capture_output=True, text=True, timeout=180)


def calls(env: dict) -> list[str]:
    return env["log"].read_text().splitlines() if env["log"].exists() else []


def test_a_clean_run_stops_refreshes_starts_and_verifies_in_order_and_leaves_no_snapshot(tmp_path):
    env = setup(tmp_path)
    done = run(env)
    assert done.returncode == 0, done.stdout + done.stderr
    actions = [line for line in calls(env) if line.startswith(("sudo ", "docker compose ", "docker exec "))]
    assert [line.split(" -- ")[0] for line in actions[:3]] == ["sudo -n cat"] * 3
    assert len(actions) == 6 and actions[3].endswith(" stop cfs-factory")
    assert " up -d " in actions[4] and actions[4].endswith(" cfs-factory")
    assert "psql -X -h /var/run/postgresql -p 5432" in actions[5]
    assert "total=3 published=2 planned=1" in done.stdout and done.stdout.count(" PASS\n") == 5
    assert env["db"].is_file()
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]
    assert "SECRET" not in done.stdout + done.stderr and "secret-host" not in done.stdout + done.stderr
    assert not env["notify"].exists()


def test_the_shabbat_window_or_an_unknown_one_touches_nothing(tmp_path):
    for rc, code, word in ((0, 0, "skip: Shabbat window"), (2, 1, "unknown")):
        env = setup(tmp_path / str(rc), shabbat_rc=rc)
        done = run(env)
        assert done.returncode == code and word in done.stdout + done.stderr
        assert calls(env) == [] and not env["db"].exists()


def test_a_failed_stop_skips_the_refresh_but_starts_the_factory_and_reports(tmp_path):
    env = setup(tmp_path, fail="stop")
    done = run(env)
    assert done.returncode == 1 and "stop cfs-factory" in done.stderr
    assert any(" up -d " in line for line in calls(env)) and not env["db"].exists()
    assert "Shadow YourHelp" in env["notify"].read_text()
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]


def test_postiz_with_a_post_fails_the_run(tmp_path):
    env = setup(tmp_path, counts="1|0|1")
    done = run(env)
    assert done.returncode == 1 and "verify check 4 FAIL" in done.stdout and "verify" in done.stderr


def test_an_unreadable_source_keeps_the_old_db_without_restarting_the_factory(tmp_path):
    env = setup(tmp_path)
    assert run(env).returncode == 0
    working = env["db"].read_bytes()
    (env["source"] / "posted.jsonl").unlink()
    done = run(env)
    assert done.returncode == 1 and "snapshot posted.jsonl" in done.stderr
    assert env["db"].read_bytes() == working
    assert sum(" up -d " in line for line in calls(env)) == 1
    assert sum(" stop " in line for line in calls(env)) == 1
    assert sorted(path.name for path in env["state"].iterdir()) == [".daily.lock", "compose.env", "factory-db"]
