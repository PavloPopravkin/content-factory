"""scripts/clean-install-check.sh without Docker: README blocks, preflight, gates, checks and the result line."""
import http.server
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/clean-install-check.sh"
README = ROOT / "README.md"
STEPS = ["inputs", "clone", "build-postiz", "build-stt", "reset", "tenants", "overlay", "bot", "curator", "approve",
         "wait", "receipt", "teardown"]
TUESDAY = "2026-12-15T10:00:00+00:00"
RESULT = re.compile(r"^(PASS curator=(offline|custom) voice=ok dist=(build|cache) t=\d+s"
                    r"|FAIL [a-z][a-z0-9-]* \S.*|HOLD shabbat \S+ window=\S+ resume=\S+ horizon=\d+min)$")


def run(*args, now=TUESDAY, **env):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "CF_CLEAN_NOW": now, **env})


def call(function, *args, cwd=None):
    """A function of the script, sourced without running main."""
    return subprocess.run(["bash", "-c", 'source "$1"; shift; "$@"', "_", str(SCRIPT), function, *args],
                          capture_output=True, text=True, timeout=120, cwd=cwd)


def readme(tmp_path, blocks, extra=""):
    parts = ["# Test\n"]
    for number, body in blocks:
        parts.append(f"<!-- clean-install:{number} -->\n```bash\n{body}\n```\n<!-- /clean-install:{number} -->\n")
    path = tmp_path / "README.md"
    path.write_text("\n".join(parts) + extra, encoding="utf-8")
    return path


def repo(path, files):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    return path


@pytest.fixture(scope="module")
def blocks(tmp_path_factory):
    """The thirteen blocks of the real README, cut out the way the check script cuts them."""
    out = tmp_path_factory.mktemp("blocks")
    listed = call("extract_blocks", str(README), str(out))
    assert listed.returncode == 0, listed.stderr
    return out


def heredocs(block):
    """The bodies of the python heredocs of a block, in order."""
    return re.findall(r"<<'PY'\n(.*?)\nPY\n", block.read_text(encoding="utf-8"), re.S)


def run_block(path, cwd, env=None, timeout=60):
    """A block the way the check script runs it: bash -euo pipefail, from the root."""
    base = {"PATH": os.environ["PATH"], "HOME": str(cwd), "LANG": "C.UTF-8"}
    return subprocess.run(["bash", "--noprofile", "--norc", "-euo", "pipefail", str(path)], cwd=cwd, env={**base, **(env or {})},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


# --- README blocks ---------------------------------------------------------------------------------------------

def test_readme_blocks_are_the_thirteen_steps_in_order():
    listed = run("--list-blocks")
    assert listed.returncode == 0, listed.stderr
    rows = [line.split() for line in listed.stdout.splitlines()]
    assert [(int(n), name) for n, name, _ in rows] == list(enumerate(STEPS, 1))
    text = README.read_text(encoding="utf-8")
    assert text.index("<!-- clean-install:1 -->") < text.index("## CLI")


def test_extracted_blocks_hold_the_code_in_order(tmp_path):
    source = readme(tmp_path, [(n, f"echo step {n}") for n in range(1, len(STEPS) + 1)])
    out = tmp_path / "blocks"
    out.mkdir()
    listed = call("extract_blocks", str(source), str(out))
    assert listed.returncode == 0, listed.stderr
    assert [line.split()[:2] for line in listed.stdout.splitlines()] == [[str(n), s] for n, s in enumerate(STEPS, 1)]
    assert (out / "1.sh").read_text() == "echo step 1\n" and (out / "13.sh").read_text() == "echo step 13\n"


def test_blocks_out_of_order_or_broken_are_refused(tmp_path):
    cases = {
        "order": [(2, "echo two"), (1, "echo one")],
        "count": [(1, "echo one")],
    }
    for name, blocks_ in cases.items():
        (tmp_path / name).mkdir()
        result = run("--list-blocks", "--readme", str(readme(tmp_path / name, blocks_)))
        assert result.returncode != 0, name
    (tmp_path / "open").mkdir()
    unclosed = tmp_path / "open/README.md"
    unclosed.write_text("<!-- clean-install:1 -->\n```bash\necho\n```\n", encoding="utf-8")
    result = run("--list-blocks", "--readme", str(unclosed))
    assert result.returncode != 0 and "not closed" in result.stderr
    (tmp_path / "prose").mkdir()
    prose = tmp_path / "prose/README.md"
    prose.write_text("<!-- clean-install:1 -->\nrun this:\n```bash\necho\n```\n<!-- /clean-install:1 -->\n")
    result = run("--list-blocks", "--readme", str(prose))
    assert result.returncode != 0 and "outside the fence" in result.stderr


def test_every_block_of_the_readme_is_valid_bash(blocks):
    for number in range(1, len(STEPS) + 1):
        checked = subprocess.run(["bash", "-n", str(blocks / f"{number}.sh")], capture_output=True, text=True)
        assert checked.returncode == 0, (number, checked.stderr)


def test_readme_names_each_requirement_and_the_strict_shell():
    text = README.read_text(encoding="utf-8")
    section = text[text.index("## Clean install (second tenant)"):text.index("**1. Inputs.**")]
    for needle in ("Linux on amd64", "/var/run/docker.sock", "rootful", "rootless", "`ss`", "`openssl`", "curl",
                   "/usr/bin/python3", "tzdata", "bubblewrap", "user namespaces", "bash -euo pipefail"):
        assert needle in section, needle


def test_a_block_runs_from_the_root_with_nothing_of_the_callers_environment(tmp_path):
    root = tmp_path / "root"
    (root / "home").mkdir(parents=True)
    block = tmp_path / "block.sh"
    block.write_text('printf "%s|%s|%s|%s|%s\\n" "$PWD" "$HOME" "$PATH" "$LANG" "${CALLER_SECRET-unset}" > out\n'
                     'echo "${CF_FACTORY_SRC-none}" >> out\n')
    env = {**os.environ, "CALLER_SECRET": "leak"}
    result = subprocess.run(["bash", "-c", 'source "$1"; shift; run_clean "$@"', "_", str(SCRIPT),
                             str(root), str(tmp_path / "log"), str(block), "CF_FACTORY_SRC=/src.bundle"],
                            capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, (tmp_path / "log").read_text()
    first, second = (root / "out").read_text().splitlines()
    assert first == f"{os.path.realpath(root)}|{root}/home|/usr/local/bin:/usr/bin:/bin|C.UTF-8|unset"
    assert second == "/src.bundle"


# --- block 1: no credentials in a source URL ------------------------------------------------------------------------

SECRET = "s3cr3t-token-value"
GOOD_SOURCE = "https://example.org/r.git"


@pytest.mark.parametrize("url", [
    f"https://user:{SECRET}@example.org/r.git",
    f"https://{SECRET}@example.org/r.git",
    f"http://u:{SECRET}@example.org/r.git",
    f"ssh://git:{SECRET}@example.org/r.git",
    f"https://example.org/r.git?access_token={SECRET}",
    f"https://example.org/r.git#{SECRET}",
    f"ftp://{SECRET}@example.org/r.git",
    f"git://{SECRET}@example.org/r.git",
])
@pytest.mark.parametrize("which", ["CF_FACTORY_SRC", "CF_POSTIZ_SRC"])
def test_block_one_refuses_a_url_with_credentials_and_writes_nothing(blocks, tmp_path, url, which):
    env = {"CF_FACTORY_SRC": GOOD_SOURCE, "CF_POSTIZ_SRC": GOOD_SOURCE, which: url}
    result = run_block(blocks / "1.sh", tmp_path, env)
    assert result.returncode != 0
    assert which in result.stderr and "credential helper" in result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert not (tmp_path / "cf-clean.rc").exists()


@pytest.mark.parametrize("url", [
    "https://example.org/r.git",
    "ssh://git@example.org/r.git",
    "git@example.org:org/r.git",
    "https://example.org/path/a@b.git",
    "/var/tmp/postiz-cf.bundle",
    "file:///var/tmp/postiz-cf.bundle",
    "git+ssh://git@example.org/r.git",
    "ssh+git://git@example.org/r.git",
    "file://someone@localhost/var/tmp/postiz-cf.bundle",
])
def test_block_one_accepts_urls_without_a_secret(blocks, tmp_path, url):
    result = run_block(blocks / "1.sh", tmp_path, {"CF_FACTORY_SRC": url, "CF_POSTIZ_SRC": GOOD_SOURCE})
    assert result.returncode == 0, result.stderr
    assert f"CF_FACTORY_SRC={url}" in (tmp_path / "cf-clean.rc").read_text().replace("\\", "")


# --- cf-clean.rc: only values of this install -----------------------------------------------------------------------

UNSET = re.search(r"^unset .+$", README.read_text(encoding="utf-8"), re.M)[0]  # the line block 1 writes to cf-clean.rc


def test_nothing_that_a_later_block_records_is_taken_from_the_callers_shell(blocks, tmp_path):
    recorded = set()
    for number in range(2, len(STEPS) + 1):
        text = (blocks / f"{number}.sh").read_text(encoding="utf-8")
        for line in re.findall(r"printf '%s=%q\\n' (.+) >> cf-clean\.rc", text):
            recorded.update(re.findall(r'(\w+) "\$', line))
        for name in re.findall(r"^send (\w+)_update ", text, re.M):
            recorded.update((f"{name}_update", f"{name}_message"))
    assert {"stt_image", "stt_image_id", "voice_update", "close_message", "slot"} <= recorded
    assert set(UNSET.split()[1:]) == recorded
    inherited = {name: "inherited" for name in recorded}
    made = run_block(blocks / "1.sh", tmp_path, {**inherited, "CF_FACTORY_SRC": GOOD_SOURCE, "CF_POSTIZ_SRC": GOOD_SOURCE})
    assert made.returncode == 0, made.stderr
    show = tmp_path / "show.sh"
    show.write_text(". ./cf-clean.rc\nenv\nset -o posix\nset\n")
    shown = run_block(show, tmp_path, inherited)
    assert shown.returncode == 0 and "=inherited" not in shown.stdout


def test_block_two_records_no_revision_that_git_did_not_give(blocks, tmp_path):
    executable(tmp_path / "bin/git", 'case "$*" in *rev-parse*) exit 128 ;; esac')
    executable(tmp_path / "bin/python3", ":")
    executable(tmp_path / "venv/bin/python", ":")
    note = tmp_path / "factory/examples/clean-install/materials/voice.ogg"
    note.parent.mkdir(parents=True)
    note.write_bytes(b"OggS")
    rc = tmp_path / "cf-clean.rc"
    rc.write_text(f"work={tmp_path}/work; factory={tmp_path}/factory; postiz={tmp_path}/postiz; venv={tmp_path}/venv\n"
                  "CF_FACTORY_SRC=f; CF_POSTIZ_SRC=p\n")
    result = run_block(blocks / "2.sh", tmp_path, {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}"})
    assert result.returncode != 0
    assert "factory_rev=" not in rc.read_text() and "postiz_image=" not in rc.read_text()


# --- block 6: the places file is there before the first command ---------------------------------------------------

def test_block_six_installs_the_places_file_that_the_cli_of_the_install_reads(blocks, tmp_path):
    source = {name: (ROOT / name).read_text(encoding="utf-8") for name in (
        "examples/platform/places.json", "examples/tenants/kolos/tenant.yaml", "examples/tenants/demo/tenant.yaml")}
    repo(tmp_path / "work/content-factory", source)
    subprocess.run(["git", "-C", str(tmp_path / "work/content-factory"), "-c", "user.name=t", "-c", "user.email=t@t.test",
                    "commit", "-q", "-m", "source"], check=True)
    fixtures = tmp_path / "work/postiz-cf/deploy/stand/fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "identity.json").write_text('{"org_api_key": "synthetic"}')
    calls = tmp_path / "calls.log"
    executable(tmp_path / "work/venv/bin/cf", f'cat "$CF_PLATFORM_PLACES" >> "{calls}"')
    one = run_block(blocks / "1.sh", tmp_path, {"CF_FACTORY_SRC": GOOD_SOURCE, "CF_POSTIZ_SRC": GOOD_SOURCE})
    assert one.returncode == 0, one.stderr
    with (tmp_path / "cf-clean.rc").open("a") as rc:
        rc.write("factory_rev=test\nstt_image=stt:test\n")  # recorded by earlier blocks
    six = run_block(blocks / "6.sh", tmp_path)
    assert six.returncode == 0, six.stderr
    assert calls.read_text() == source["examples/platform/places.json"] * 2  # `cf tenant validate` of both tenants
    installed = tmp_path / "state/platform/places.json"
    assert installed.stat().st_mode & 0o777 == 0o644 and installed.parent.stat().st_mode & 0o777 == 0o755


# --- block 7: the IDs are recorded even when `up` fails -----------------------------------------------------------

def stand(tmp_path):
    """A fake install around block 7: `clean`, the fork's reset.sh, docker and curl are stubs that log their calls."""
    calls = tmp_path / "calls.log"
    (tmp_path / "state").mkdir()
    executable(tmp_path / "postiz/deploy/stand/reset.sh", f'echo "reset.sh $*" >> "{calls}"')
    executable(tmp_path / "bin/docker", 'case "$1" in network) echo true ;; inspect) echo healthy ;; esac')
    executable(tmp_path / "bin/curl", 'for a in "$@"; do\n'
               '  [ "$a" = -D ] && { echo "Content-Security-Policy: frame-ancestors \'self\'"; exit 0; }\n'
               'done\nprintf 200')
    (tmp_path / "cf-clean.rc").write_text(f"""root={tmp_path}; state={tmp_path}/state; postiz={tmp_path}/postiz; CFT_PORT=4057
stt_image=postiz-cf-clean-stt:own
clean() {{
  echo "clean $*" >> "{calls}"
  case "$1" in
    up) return "${{CLEAN_UP_RC:-0}}" ;;
    port) echo 127.0.0.1:4057 ;;
    logs) [ "$2" = cft-seed ] && echo "Web fixture user (ADMIN)" || true ;;
    ps) echo cid ;;
    config) [ "$2" != --images ] || echo "${{CLEAN_STT_IMAGE:-postiz-cf-clean-stt:own}}" ;;
  esac
}}
""")
    return calls, {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}


def test_block_seven_records_the_ids_when_up_fails_and_then_fails(blocks, tmp_path):
    calls, env = stand(tmp_path)
    result = run_block(blocks / "7.sh", tmp_path, {**env, "CLEAN_UP_RC": "5"})
    assert result.returncode == 5, result.stderr
    assert "clean up failed with exit 5" in result.stderr
    logged = calls.read_text().splitlines()
    up = next(i for i, line in enumerate(logged) if line.startswith("clean up "))
    record = next(i for i, line in enumerate(logged) if line.startswith("reset.sh --record "))
    assert up < record and logged[record].endswith("--apply")
    assert not any(line.startswith("clean restart") for line in logged), "the block went on after the failed up"


def test_block_seven_still_runs_to_the_end_when_up_succeeds(blocks, tmp_path):
    calls, env = stand(tmp_path)
    result = run_block(blocks / "7.sh", tmp_path, env)
    assert result.returncode == 0, result.stderr
    logged = calls.read_text().splitlines()
    assert any(line.startswith("reset.sh --record ") for line in logged)
    assert any(line.startswith("clean restart cft-bot") for line in logged)


def test_block_seven_refuses_a_fork_that_runs_another_speech_image(blocks, tmp_path):
    calls, env = stand(tmp_path)
    result = run_block(blocks / "7.sh", tmp_path, {**env, "CLEAN_STT_IMAGE": "cft-stt:whisper-v1.8.2"})
    assert result.returncode != 0 and "does not run postiz-cf-clean-stt:own" in result.stderr
    assert "clean up" not in calls.read_text()


# --- blocks 4 and 13: the speech image belongs to this install ------------------------------------------------------

STAND_TAG = "cft-stt:whisper-v1.8.2"
OWN_TAG = "postiz-cf-clean-stt:whisper-v1.8.2-0a1b2c3d"


def images(tmp_path, present=()):
    """A docker stub that keeps tags as files (content: the image ID) and logs its calls, as the fork's reset.sh does.
    DOCKER_DOWN: the daemon does not answer; INSPECT_FAILS: only `docker image inspect` fails."""
    tags, calls = tmp_path / "tags", tmp_path / "calls.log"
    tags.mkdir()
    calls.write_text("")
    for tag, ident in dict(present).items():
        (tags / tag).write_text(ident)
    executable(tmp_path / "bin/docker", f"""echo "docker $*" >> "{calls}"
[ -z "$DOCKER_DOWN" ] || {{ echo "Cannot connect to the Docker daemon" >&2; exit 1; }}
for last; do :; done
case "$1 $2" in
  "image ls") [ ! -e "{tags}/$last" ] || cat "{tags}/$last" ;;
  "image inspect") [ -z "$INSPECT_FAILS" ] || exit 42; cat "{tags}/$last" 2>/dev/null ;;
  "image rm") rm "{tags}/$last" ;;
  "build -t") printf sha256:built > "{tags}/$3" ;;
esac""")
    executable(tmp_path / "bin/openssl", "echo 0a1b2c3d")
    executable(tmp_path / "postiz/deploy/stand/reset.sh", f'echo "reset.sh $*" >> "{calls}"')
    (tmp_path / "state").mkdir()
    (tmp_path / "cf-clean.rc").write_text(f"state={tmp_path}/state; postiz={tmp_path}/postiz; factory=/factory\n{UNSET}\n")
    return tags, calls, {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}


def test_the_speech_image_has_a_tag_of_the_install_and_the_teardown_removes_only_it(blocks, tmp_path):
    tags, calls, env = images(tmp_path, {STAND_TAG: "sha256:built"})  # the same image under the stand's tag stays
    built = run_block(blocks / "4.sh", tmp_path, env)
    assert built.returncode == 0, built.stderr
    assert f"docker build -t {OWN_TAG} /factory/deploy/stt" in calls.read_text()
    (tmp_path / "state/objects.json").write_text("{}")
    removed = run_block(blocks / "13.sh", tmp_path, env)
    assert removed.returncode == 0, removed.stderr
    logged = calls.read_text().splitlines()
    assert not any(STAND_TAG in line.split() for line in logged)
    assert [line for line in logged if " rm" in line] == [f"docker image rm {OWN_TAG}"]
    assert logged.index(f"reset.sh --teardown {tmp_path}/state --apply") < logged.index(f"docker image rm {OWN_TAG}")
    assert [path.name for path in tags.iterdir()] == [STAND_TAG]


def test_block_four_never_builds_over_a_foreign_image(blocks, tmp_path):
    tags, calls, env = images(tmp_path, {OWN_TAG: "sha256:foreign"})
    result = run_block(blocks / "4.sh", tmp_path, env)
    assert result.returncode != 0 and "this install built nothing: not built over" in result.stderr
    assert "docker build" not in calls.read_text() and (tags / OWN_TAG).read_text() == "sha256:foreign"
    assert "stt_image=" not in (tmp_path / "cf-clean.rc").read_text()


def test_block_four_ignores_a_tag_inherited_from_the_shell(blocks, tmp_path):
    tags, calls, env = images(tmp_path, {STAND_TAG: "sha256:stand"})
    result = run_block(blocks / "4.sh", tmp_path, {**env, "stt_image": STAND_TAG, "stt_image_id": "sha256:stand"})
    assert result.returncode == 0, result.stderr
    assert STAND_TAG not in calls.read_text().split() and (tags / STAND_TAG).read_text() == "sha256:stand"
    assert (tags / OWN_TAG).read_text() == "sha256:built"


def test_a_second_run_of_block_four_builds_only_over_its_own_image(blocks, tmp_path):
    tags, calls, env = images(tmp_path)
    rc = tmp_path / "cf-clean.rc"
    for _ in range(2):
        assert run_block(blocks / "4.sh", tmp_path, env).returncode == 0
    assert calls.read_text().count("docker build ") == 2
    assert rc.read_text().count("\nstt_image=") == 1 and rc.read_text().count("\nstt_image_id=") == 1
    (tags / OWN_TAG).write_text("sha256:foreign")
    result = run_block(blocks / "4.sh", tmp_path, env)
    assert result.returncode != 0 and "not built over" in result.stderr
    assert calls.read_text().count("docker build ") == 2 and (tags / OWN_TAG).read_text() == "sha256:foreign"
    (tags / OWN_TAG).unlink()  # a free tag is built again
    assert run_block(blocks / "4.sh", tmp_path, env).returncode == 0


def test_block_four_records_an_image_id_only_after_a_successful_inspect(blocks, tmp_path):
    _, calls, env = images(tmp_path)
    result = run_block(blocks / "4.sh", tmp_path, {**env, "INSPECT_FAILS": "1"})
    assert "docker build" in calls.read_text() and result.returncode == 42
    assert "stt_image_id=" not in (tmp_path / "cf-clean.rc").read_text()


def test_blocks_four_and_thirteen_fail_when_the_daemon_does_not_answer(blocks, tmp_path):
    tags, calls, env = images(tmp_path)
    down = {**env, "DOCKER_DOWN": "1"}
    assert run_block(blocks / "4.sh", tmp_path, down).returncode != 0
    assert "docker build" not in calls.read_text()
    assert run_block(blocks / "4.sh", tmp_path, env).returncode == 0
    result = run_block(blocks / "13.sh", tmp_path, down)
    assert result.returncode != 0 and "Cannot connect" in result.stderr and (tags / OWN_TAG).exists()
    (tags / OWN_TAG).unlink()  # proven absent: nothing to remove, no error
    assert run_block(blocks / "13.sh", tmp_path, env).returncode == 0
    assert "docker image rm" not in calls.read_text()


def with_stub_docker(tmp_path, body, function, **env):
    """A function of the script with a docker stub first on its CLEAN_PATH."""
    executable(tmp_path / "bin/docker", body)
    return subprocess.run(["bash", "-c", 'source "$1"; CLEAN_PATH=$2:$CLEAN_PATH; "$3"', "_", str(SCRIPT),
                           str(tmp_path / "bin"), function], capture_output=True, text=True, timeout=60,
                          env={**os.environ, **env})


def test_every_docker_call_of_the_check_uses_the_system_socket(tmp_path):
    seen = tmp_path / "seen.log"
    for function, calls in (("project_left", 3), ("docker_root_dir", 1)):
        seen.write_text("")
        done = with_stub_docker(tmp_path, f'echo "$DOCKER_HOST|$DOCKER_CONTEXT" >> "{seen}"', function,
                                DOCKER_HOST="unix:///caller-side.sock", DOCKER_CONTEXT="caller")
        assert done.returncode == 0, done.stderr
        assert seen.read_text().splitlines() == ["unix:///var/run/docker.sock|"] * calls, function
    # The CLI starts in clean_docker alone; the snippets (gate-binds, checks) get the same socket.
    code = [line.strip() for line in SCRIPT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]
    assert [line for line in code if re.search(r"(^|[(|;&!] *|\b(if|then|do|env) +)docker ", line)] == []
    assert [line for line in code if 'docker "$@"' in line] == [
        'env -i PATH="$CLEAN_PATH" HOME=/nonexistent DOCKER_HOST="unix://$DOCKER_SOCK" docker "$@"']
    assert any(line.endswith('"$root/check/$1.sh" DOCKER_HOST="unix://$DOCKER_SOCK" ||') for line in code)


def test_the_check_does_not_call_a_project_empty_when_the_daemon_does_not_answer(tmp_path):
    def left(body):
        return with_stub_docker(tmp_path, body, "project_left")
    assert left(":").stdout == "0 containers, 0 volumes, 0 networks\n"
    assert left('[ "$1" != ps ] || printf "a\\nb\\n"').stdout == "2 containers, 0 volumes, 0 networks\n"
    for broken in ("exit 1", '[ "$1" != network ]'):
        failed = left(broken)
        assert failed.returncode != 0 and failed.stdout == "", broken


def test_the_teardown_without_a_record_leaves_a_speech_tag_that_was_moved(blocks, tmp_path):
    tags, calls, env = images(tmp_path)
    assert run_block(blocks / "4.sh", tmp_path, env).returncode == 0
    (tags / OWN_TAG).write_text("sha256:other")
    result = run_block(blocks / "13.sh", tmp_path, env)  # no objects.json: the install stopped before the stand
    assert result.returncode != 0 and "left alone" in result.stderr
    assert "reset.sh" not in calls.read_text() and (tags / OWN_TAG).exists()


def test_clean_env_hands_the_speech_tag_to_compose():
    text = README.read_text(encoding="utf-8")
    block = text[text.index("<!-- clean-install:6 -->"):text.index("<!-- /clean-install:6 -->")]
    assert '"$factory_rev" "$stt_image" >' in block and 'print(f"CFT_STT_IMAGE={stt_image}")' in block


def test_block_five_pulls_images_before_the_stand_and_nothing_else_does():
    text = README.read_text(encoding="utf-8")
    block = text[text.index("<!-- clean-install:5 -->"):text.index("<!-- /clean-install:5 -->")]
    assert block.index("deploy/stand/pull-images.sh --apply") < block.index("deploy/stand/reset.sh")
    prose = text[text.index("**5. Images, then a fresh stand"):text.index("<!-- clean-install:5 -->")]
    assert "only step of blocks 5 to 13 that reaches an image registry" in prose


# --- block 8: the bot's answer must be the success reply --------------------------------------------------------

class SimLog(http.server.BaseHTTPRequestHandler):
    messages: list = []

    def do_GET(self):  # noqa: N802
        body = json.dumps({"messages": self.messages}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def sim_log(messages):
    handler = type("Handler", (SimLog,), {"messages": messages})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# The block waits for minutes: the clock of the run is sped up so that a refusal shows in a fraction of a second.
FAST_CLOCK = ("import sys, time\n_real, _sleep = time.monotonic, time.sleep\n"
              "time.monotonic = lambda: _real() * 5000\ntime.sleep = lambda s: _sleep(s / 5000)\n"
              "sys.argv = sys.argv[1:]\nexec(compile(open(sys.argv[0]).read(), sys.argv[0], 'exec'))\n")


def wait_for_the_bot(blocks, tmp_path, messages, close=None):
    """`close`: the message ID that the block recorded for its "готово"; by default the first one in the log."""
    close = close or next(m["id"] for m in messages if m["side"] == "person")
    script = tmp_path / "wait.py"
    script.write_text(heredocs(blocks / "8.sh")[1], encoding="utf-8")
    server = sim_log(messages)
    try:
        return subprocess.run([sys.executable, "-c", FAST_CLOCK, str(script),
                               f"http://127.0.0.1:{server.server_port}/sim/log?wait=0", str(close)],
                              capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    finally:
        server.shutdown()


def chat(*items):
    """Messages of /sim/log: both sides share one sequence of IDs (new_message_id in the fork's telegram_fake.py)."""
    return [{"id": number, "side": side, "text": text} for number, (side, text) in enumerate(items, 1)]


@pytest.mark.parametrize("reply", ["Сбор материалов завершён. Готовлю пост.", "Збір матеріалів завершено. Готую пост.",
                                   "Collection has ended. I’m preparing the post."])
def test_block_eight_accepts_the_batch_finished_reply_in_any_language(blocks, tmp_path, reply):
    result = wait_for_the_bot(blocks, tmp_path, chat(("person", "готово"), ("bot", "Принято файлов: 1."), ("bot", reply)))
    assert result.returncode == 0, result.stderr
    assert f"bot: {reply}" in result.stdout


@pytest.mark.parametrize("name, messages", [
    ("error reply", chat(("person", "готово"), ("bot", "обработка фото не удалась"))),
    ("only the acknowledgement", chat(("person", "готово"), ("bot", "Принято файлов: 1."))),
    ("generic error", chat(("person", "готово"), ("bot", "Что-то пошло не так."))),
    ("no answer", chat(("person", "готово"))),
    ("success of an earlier batch", chat(("bot", "Сбор материалов завершён. Готовлю пост."), ("person", "готово"))),
])
def test_block_eight_fails_on_any_other_answer(blocks, tmp_path, name, messages):
    result = wait_for_the_bot(blocks, tmp_path, messages)
    assert result.returncode != 0, name
    assert "batch-finished reply" in result.stderr


def test_block_eight_counts_the_answers_after_its_own_close_not_after_the_last_one(blocks, tmp_path):
    success = "Сбор материалов завершён. Готовлю пост."
    log = chat(("bot", success), ("person", "готово"), ("bot", success), ("person", "готово"))
    own = wait_for_the_bot(blocks, tmp_path, log, close=2)
    assert own.returncode == 0, own.stderr
    last = wait_for_the_bot(blocks, tmp_path, log, close=4)  # the answers before this close are not its answers
    assert last.returncode != 0 and "(answers: [])" in last.stderr


def test_block_eight_waits_for_the_reply_with_a_reserve(blocks, tmp_path):
    result = wait_for_the_bot(blocks, tmp_path, chat(("person", "готово")))
    # With the bot's own constants the reply can come at second 188 (review of 26.12.2026).
    assert int(re.search(r"within (\d+) s", result.stderr)[1]) >= 188 + 60


def test_the_batch_finished_phrase_is_still_what_the_bot_says():
    from content_factory.bot.texts import TEXTS
    assert set(TEXTS) == {"uk", "ru", "en"} and all("batch_finished" in phrases for phrases in TEXTS.values())


# --- block 8: every update is sent once ----------------------------------------------------------------------------

def block_eight_sends(blocks, tmp_path):
    """The sends of block 8 with a curl stub that logs what the bot got. LOST=<text>: the answer to that send is lost."""
    text =(blocks / "8.sh").read_text(encoding="utf-8")
    sends = tmp_path / "sends.sh"
    sends.write_text(". ./cf-clean.rc\n" + text[text.index("send() {"):text.index('"$venv/bin/python" - "http://')], encoding="utf-8")
    executable(tmp_path / "venv/bin/python", f'exec "{sys.executable}" "$@"')
    executable(tmp_path / "bin/curl", f'echo "$*" >> "{tmp_path}/curl.log"\nn=$(wc -l < "{tmp_path}/curl.log")\n'
               '[ -z "$LOST" ] || case "$*" in *"$LOST"*) exit 52 ;; esac\n'
               'echo "{\\"ok\\": true, \\"update\\": {\\"update_id\\": $((100 + n)), '
               '\\"message\\": {\\"message_id\\": $((n))}}}"')
    rc = tmp_path / "cf-clean.rc"
    rc.write_text(f"venv={tmp_path}/venv; factory=/factory; CFT_PORT=4057\n{UNSET}\n")
    return sends, rc, {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "voice_update": "7"}


def test_a_second_run_of_block_eight_sends_nothing_again(blocks, tmp_path):
    sends, rc, env = block_eight_sends(blocks, tmp_path)
    for _ in range(2):
        done = run_block(sends, tmp_path, env)
        assert done.returncode == 0, done.stderr
    logged = (tmp_path / "curl.log").read_text().splitlines()
    assert len(logged) == 3 and "photo=@" in logged[0] and "voice=@" in logged[1] and "готово" in logged[2]
    assert rc.read_text().splitlines()[-6:] == ["photo_update=101", "photo_message=1", "voice_update=102",
                                                "voice_message=2", "close_update=103", "close_message=3"]
    assert "voice_update=102: sent before" in done.stdout


@pytest.mark.parametrize("name, sent, lost", [("photo_update", 1, "photo=@"), ("voice_update", 2, "voice=@"),
                                              ("close_update", 3, "готово")])
def test_an_update_whose_answer_was_lost_is_never_sent_again(blocks, tmp_path, name, sent, lost):
    sends, rc, env = block_eight_sends(blocks, tmp_path)
    first = run_block(sends, tmp_path, {**env, "LOST": lost})
    assert first.returncode == 52 and rc.read_text().splitlines()[-1] == f"{name}=unconfirmed"
    for _ in range(2):  # the answers come through again
        again = run_block(sends, tmp_path, env)
        assert again.returncode != 0
        assert again.stderr == (f"{name} is unconfirmed: the bot may already have this update, nothing is sent again; "
                                "start a new install\n")
    assert len((tmp_path / "curl.log").read_text().splitlines()) == sent


# --- block 8: the voice note must come back as text -----------------------------------------------------------------

SPOKEN = "Fresh rye bread is ready. Our bakery is open every morning."


def voice_db(path, transcript=SPOKEN, media_error=None, asset=True, update=2):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE ingress_update(bot_id, tenant_slug, update_id, kind, ts, asset_id, media_error, voice_attempts);
        CREATE TABLE asset(id, tenant_slug, data);
    """)
    if update:
        con.execute("INSERT INTO ingress_update VALUES('7001','kolos',?,'voice','2026-12-15T10:00:00+00:00',?,?,1)",
                    (update, "a1" if asset else None, media_error))
        con.execute("INSERT INTO asset VALUES('a1','kolos',?)",
                    (json.dumps({"transcript": transcript} if transcript else {}),))
    con.commit()
    con.close()
    return path


def wait_for_the_voice(blocks, tmp_path, **db):
    script = tmp_path / "voice.py"
    script.write_text(heredocs(blocks / "8.sh")[2], encoding="utf-8")
    return subprocess.run([sys.executable, "-c", FAST_CLOCK, str(script), str(voice_db(tmp_path / "v.db", **db)), "2",
                           "bread bakery morning"], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


@pytest.mark.parametrize("transcript", [SPOKEN, "fresh RYE, bread is ready! our bakery is open"])
def test_block_eight_accepts_the_transcript_whatever_its_case_and_punctuation(blocks, tmp_path, transcript):
    result = wait_for_the_voice(blocks, tmp_path, transcript=transcript)
    assert result.returncode == 0, result.stderr
    assert transcript in result.stdout


@pytest.mark.parametrize("db, message", [
    ({"asset": False}, "(1 attempts)"),
    ({"update": None}, "the bot stored no voice note"),
    ({"update": 9}, "the bot stored no voice note of kolos in update 2"),  # the same text in a note of another update
    ({"asset": False, "media_error": "transcription_failed"}, "not transcribed: transcription_failed"),
    ({"transcript": None}, "fewer than two of the words"),
    ({"transcript": "Thank you for watching."}, "fewer than two of the words"),
])
def test_block_eight_fails_without_the_transcript(blocks, tmp_path, db, message):
    result = wait_for_the_voice(blocks, tmp_path, **db)
    assert result.returncode != 0 and message in result.stderr, result.stderr


def test_block_eight_waits_as_long_as_the_bot_may_need(blocks, tmp_path):
    from content_factory.bot.app import BotSettings
    from content_factory.bot.ingress import RETRY_AFTER_S, VOICE_MAX_ATTEMPTS, VOICE_RETRY_STEP
    from content_factory.bot.voice import VOICE_RUNTIME
    worst = RETRY_AFTER_S  # one failed download
    for attempt in range(1, VOICE_MAX_ATTEMPTS + 1):
        worst += VOICE_RUNTIME.total_seconds() + BotSettings.pump_interval
        if attempt < VOICE_MAX_ATTEMPTS:
            worst += attempt * VOICE_RETRY_STEP.total_seconds()
    result = wait_for_the_voice(blocks, tmp_path, asset=False)
    assert int(re.search(r"within (\d+) s", result.stderr)[1]) >= 1.5 * worst


def test_the_voice_note_goes_before_the_batch_is_closed_and_its_text_has_the_words():
    text = README.read_text(encoding="utf-8")
    block = text[text.index("<!-- clean-install:8 -->"):text.index("<!-- /clean-install:8 -->")]
    voice = block.index("voice=@$factory/examples/clean-install/materials/voice.ogg")
    assert block.index("photo=@") < voice < block.index("готово")
    words = re.search(r'^voice_words="([^"]+)"', block, re.M)[1].split()
    assert SPOKEN in (ROOT / "examples/clean-install/materials/README.md").read_text(encoding="utf-8")
    assert len(words) == 3 and all(word in SPOKEN for word in words)


def test_the_preflight_names_a_missing_or_wrong_voice_fixture(tmp_path):
    note = tmp_path / "voice.ogg"
    assert "No such file" in call("voice_problem", str(note)).stdout
    note.write_bytes(b"RIFF" + bytes(100))
    assert "is not OGG Opus" in call("voice_problem", str(note)).stdout
    note.write_bytes(b"OggS" + bytes(24) + b"OpusHead" + bytes(100_000))
    assert "is over 100 KB" in call("voice_problem", str(note)).stdout
    note.write_bytes(b"OggS" + bytes(24) + b"OpusHead" + bytes(5_000))
    assert call("voice_problem", str(note)).stdout == ""


# --- block 11: the DRAFT row is required next to `published` -------------------------------------------------------

def slot_db(path, *, version=2, approved=2, approvals=(("admin", 2),), demo=0, drafts=(), deliveries=(), release="1"):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE slot(tenant_slug, id, version, approved_version, at);
        CREATE TABLE event_log(tenant_slug, slot_id, event, details, at);
        CREATE TABLE postiz_draft(tenant_slug, slot_id, post_id);
        CREATE TABLE postiz_post(tenant_slug, slot_id, post_id);
        CREATE TABLE delivery(tenant_slug, slot_id, state, error, created_at, external_ids);
    """)
    con.execute("INSERT INTO slot VALUES('kolos','slot1',?,?,'2026-12-15T10:05:00+00:00')", (version, approved))
    for number, (via, at_version) in enumerate(approvals):
        con.execute("INSERT INTO event_log VALUES('kolos','slot1','slot_approved',?,?)",
                    (json.dumps({"via": via, "version": at_version, "actor": "tg:111"}), f"2026-12-15T10:0{number}:00+00:00"))
    for post_id in drafts:
        con.execute("INSERT INTO postiz_draft VALUES('kolos','slot1',?)", (post_id,))
    for state in deliveries:
        con.execute("INSERT INTO delivery VALUES('kolos','slot1',?,NULL,'2026-12-15T10:05:10+00:00',?)",
                    (state, json.dumps({"release_id": release})))
    for _ in range(demo):
        con.execute("INSERT INTO postiz_draft VALUES('demo','slot9','d1')")
    con.commit()
    con.close()
    return path


def run_wait_block(blocks, tmp_path, db):
    script = tmp_path / "wait11.py"
    script.write_text(heredocs(blocks / "11.sh")[0], encoding="utf-8")
    return subprocess.run([sys.executable, "-c", FAST_CLOCK, str(script), str(db), "slot1"],
                          capture_output=True, text=True, timeout=60)


def test_block_eleven_needs_the_draft_row_besides_published(blocks, tmp_path):
    with_draft = run_wait_block(blocks, tmp_path, slot_db(tmp_path / "a.db", drafts=["p1"], deliveries=["published"]))
    assert with_draft.returncode == 0, with_draft.stderr
    assert "published at" in with_draft.stdout and "DRAFT p1" in with_draft.stdout
    without = run_wait_block(blocks, tmp_path, slot_db(tmp_path / "b.db", deliveries=["published"]))
    assert without.returncode != 0 and "no postiz_draft row" in without.stderr
    empty_id = run_wait_block(blocks, tmp_path, slot_db(tmp_path / "c.db", drafts=[None], deliveries=["published"]))
    assert empty_id.returncode != 0 and "no postiz_draft row" in empty_id.stderr


def test_block_eleven_still_fails_on_a_failed_delivery(blocks, tmp_path):
    result = run_wait_block(blocks, tmp_path, slot_db(tmp_path / "d.db", drafts=["p1"], deliveries=["failed"]))
    assert result.returncode != 0 and "delivery failed" in result.stderr


# --- block 12: it asserts one receipt, the admin approval of the current version, no demo rows ----------------------

def receipt_block(blocks, tmp_path, receipts, **db):
    """Block 12 whole, with `clean exec` answering `receipts` and the install's database built by slot_db."""
    state = tmp_path / "state"
    (state / "factory-data").mkdir(parents=True)
    db.setdefault("deliveries", ["published"])
    slot_db(state / "factory-data/factory.sqlite3", **db)
    (tmp_path / "venv/bin").mkdir(parents=True)
    (tmp_path / "venv/bin/python").symlink_to(sys.executable)
    (tmp_path / "receipts.json").write_text(json.dumps(receipts), encoding="utf-8")
    (tmp_path / "cf-clean.rc").write_text(f"""state={state}; venv={tmp_path}/venv; slot=slot1
clean() {{ cat > /dev/null; cat "{tmp_path}/receipts.json"; }}
cf() {{ echo "cf $*"; }}
""")
    return run_block(blocks / "12.sh", tmp_path)


def receipts(count=1, message_id=True, method="sendPhoto"):
    return {"provider_posts": count, "receipts": [{"chat_id": -100, "method": method,
                                                   **({"message_id": n + 1} if message_id else {})}
                                                  for n in range(count)]}


def test_block_twelve_passes_on_the_good_run(blocks, tmp_path):
    result = receipt_block(blocks, tmp_path, receipts(), drafts=["p1"], deliveries=["published"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "receipt message 1, approved via=admin at version 2, demo untouched"
    assert "approved 2026-12-15T10:00:00+00:00 slot1 version=2 via=admin tg:111" in result.stdout


@pytest.mark.parametrize("name, got, db, message", [
    ("two receipts", receipts(2), {}, "exactly one receipt"),
    ("no receipt", receipts(0), {}, "exactly one receipt"),
    ("receipt without an ID", receipts(message_id=False), {}, "message_id"),
    ("approved by cli", receipts(), {"approvals": [("cli", 2)]}, "via=admin"),
    ("admin approval of an older version", receipts(), {"approvals": [("admin", 1)]}, "current version"),
    ("slot moved after the approval", receipts(), {"version": 3, "approved": 2}, "current version"),
    ("no approval at all", receipts(), {"approvals": []}, "via=admin"),
    ("demo rows", receipts(), {"demo": 1}, "tenant demo has 1 Postiz rows"),
    ("receipt of another publication", receipts(), {"release": "99"}, "is not the receipt's message_id"),
    ("text instead of the photo", receipts(method="sendMessage"), {}, "expected 'sendPhoto'"),
    ("message_id that is not a number", {"provider_posts": 1, "receipts": [
        {"chat_id": -100, "method": "sendPhoto", "message_id": "None"}]}, {"release": None}, "exactly one receipt"),
    ("message_id of a non-ASCII digit", {"provider_posts": 1, "receipts": [
        {"chat_id": -100, "method": "sendPhoto", "message_id": "\u00b2"}]}, {"release": "\u00b2"}, "exactly one receipt"),
])
def test_block_twelve_fails_when_a_claim_does_not_hold(blocks, tmp_path, name, got, db, message):
    result = receipt_block(blocks, tmp_path, got, **db)
    assert result.returncode != 0, name
    assert message in result.stderr, result.stderr


# --- the author-path gate ----------------------------------------------------------------------------------------

def test_author_path_gate_finds_a_planted_path(tmp_path):
    factory = repo(tmp_path / "factory", {"src/app.py": "DATA = '/Users/someone/media'\n", "DEBT.md": "the vault\n"})
    postiz = repo(tmp_path / "postiz", {"deploy/x.sh": "echo ok\n"})
    result = run("--gate-paths", f"factory={factory}", f"postiz={postiz}")
    assert result.returncode == 1
    assert result.stdout.strip() == "1 author paths, first factory:src/app.py:1: /Users/"


def test_author_path_gate_finds_the_home_of_any_user_not_only_the_caller(tmp_path):
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    other = "somebody-else" if me != "somebody-else" else "someone-else"
    factory = repo(tmp_path / "factory", {"src/a.py": f"P = '/home/{other}/media'\n",
                                          "src/b.py": f"P = '/home/{me}/media'\n",
                                          "src/c.py": "P = '/home/'\nQ = '/homeless/x/y'\n"})
    postiz = repo(tmp_path / "postiz", {"deploy/x.sh": "echo /Users/pavel/www\n"})
    result = run("--gate-paths", f"factory={factory}", f"postiz={postiz}")
    assert result.returncode == 1
    assert result.stdout.startswith("3 author paths, first ")
    assert f"factory:src/a.py:1: /home/{other}/" in result.stderr
    assert f"factory:src/b.py:1: /home/{me}/" in result.stderr
    assert "postiz:deploy/x.sh:1: /Users/" in result.stderr and "src/c.py" not in result.stderr


def test_author_path_gate_keeps_line_exceptions_to_their_line(tmp_path):
    storage = "# mint and spend in one step\ntoken = 'mint it'\n"
    factory = repo(tmp_path / "factory", {"src/content_factory/storage.py": storage})
    postiz = repo(tmp_path / "postiz", {"pnpm-lock.yaml": "vault: 1.0\n", "deploy/run.sh": "heavy docker ps\n"})
    result = run("--gate-paths", f"factory={factory}", f"postiz={postiz}")
    assert result.returncode == 1
    assert "factory:src/content_factory/storage.py:2: mint " in result.stderr
    assert "postiz:deploy/run.sh:1: heavy " in result.stderr
    assert "storage.py:1:" not in result.stderr and "pnpm-lock" not in result.stderr


def test_author_path_gate_passes_on_this_factory_and_a_clean_fork(tmp_path):
    if not (ROOT / ".git").exists():
        pytest.skip("the gate reads `git ls-files`: this copy of the factory is not a git work tree (S3 mirror)")
    postiz = repo(tmp_path / "postiz", {"README.md": "Postiz\n"})
    result = run("--gate-paths", f"factory={ROOT}", f"postiz={postiz}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("no author path in ")


# --- preflight ----------------------------------------------------------------------------------------------------

def test_shabbat_window_holds_and_starts_nothing(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    inside = run("--postiz-src", "/none.bundle", "--root-parent", str(parent), now="2026-12-18T15:00:00+00:00")
    assert inside.returncode == 10, inside.stdout + inside.stderr
    assert inside.stdout.startswith("HOLD shabbat in_window ") and RESULT.match(inside.stdout.strip())
    near = run("--postiz-src", "/none.bundle", "--root-parent", str(parent), now="2026-12-18T11:00:00+00:00")
    assert near.returncode == 10 and near.stdout.startswith("HOLD shabbat send_deadline ")
    short = run("--postiz-src", "/none.bundle", "--root-parent", str(parent), "--horizon", "30", "--port", "4017",
                now="2026-12-18T11:00:00+00:00")
    assert short.returncode == 1 and short.stdout.startswith("FAIL preflight port 4017")
    assert list(parent.iterdir()) == []


def test_the_preflight_takes_the_places_of_the_checkout_and_not_of_the_host(tmp_path):
    """Saturday 17:00 UTC: Shabbat is over in Kyiv, the place of examples/platform/places.json."""
    result = run("--postiz-src", "/none.bundle", "--root-parent", str(tmp_path), "--port", "4017",
                 now="2026-12-19T17:00:00+00:00", CF_PLATFORM_PLACES=str(tmp_path / "none.json"))
    assert result.returncode == 1 and result.stdout.startswith("FAIL preflight port 4017"), result.stdout


def test_a_broken_clock_fails_closed(tmp_path):
    result = run("--postiz-src", "/none.bundle", "--root-parent", str(tmp_path), now="2026-12-15T10:00:00")
    assert result.returncode == 1 and result.stdout.startswith("FAIL preflight shabbat check failed closed")
    assert list(tmp_path.iterdir()) == []


def test_ports_of_other_projects_and_busy_ports_are_refused(tmp_path):
    for port in ("4007", "4017", "4027", "4047"):
        result = run("--postiz-src", "/none.bundle", "--root-parent", str(tmp_path), "--port", port)
        assert result.returncode == 1
        assert result.stdout == f"FAIL preflight port {port} belongs to another project (4007 4017 4027 4047 are refused)\n"
    assert run("--postiz-src", "/none.bundle", "--port", "80").stdout == "FAIL preflight port 80 is not 1024-65535\n"
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        result = run("--postiz-src", "/none.bundle", "--root-parent", str(tmp_path), "--port", str(port))
    assert result.returncode == 1 and result.stdout == f"FAIL preflight port {port} is in use on 127.0.0.1\n"
    assert list(tmp_path.iterdir()) == []


def test_usage_needs_the_fork_source():
    result = run()
    assert result.returncode == 2 and "--postiz-src is required" in result.stderr and result.stdout == ""


class Host:
    """A fake host for host_problem: stubs of the tools in one directory that is also the blocks' PATH."""

    def __init__(self, tmp_path, sock_dir):
        self.dir = tmp_path / "host"
        self.bin = self.dir / "bin"
        self.sock_path = sock_dir / "d.sock"
        self.system_python = self.dir / "system-python"
        self.uname = ("Linux", "x86_64")
        self.bin.mkdir(parents=True)
        for name in ("git", "curl", "ss", "openssl"):
            executable(self.bin / name, "exit 0")
        self.docker()
        executable(self.bin / "python3", f'exec {sys.executable} "$@"')
        self.bwrap()
        self.system_python_tool()
        self._sock = socket.socket(socket.AF_UNIX)
        self._sock.bind(str(self.sock_path))

    def docker(self, info="/var/lib/docker|name=seccomp,profile=builtin", info_rc=0, compose=True, buildx=True):
        executable(self.bin / "docker", f"""case "$1" in
  info) echo '{info}'; exit {info_rc} ;;
  compose) {'echo v2' if compose else 'exit 1'} ;;
  buildx) {'echo v0.17' if buildx else 'exit 1'} ;;
esac""")

    def bwrap(self, fails=False):
        body = ('echo "bwrap: No permissions to create new namespace" >&2; exit 1' if fails
                else 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"')
        executable(self.bin / "bwrap", body)

    def system_python_tool(self, tzdata=True):
        # The jail's python: it only has to say whether the zone loads.
        executable(self.system_python, "" if tzdata else 'case "$*" in *zoneinfo*) exit 1 ;; esac')

    def problem(self, sock=None):
        script = ('source "$1"; CLEAN_PATH=$2; DOCKER_SOCK=$3; SYSTEM_PYTHON=$4\n'
                  f'uname() {{ case "$1" in -s) echo "{self.uname[0]}" ;; -m) echo "{self.uname[1]}" ;; esac; }}\n'
                  "host_problem")
        done = subprocess.run(["bash", "-c", script, "_", str(SCRIPT), str(self.bin), str(sock or self.sock_path),
                               str(self.system_python)], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def close(self):
        self._sock.close()


@pytest.fixture
def host(tmp_path):
    # An AF_UNIX path holds about 107 bytes; tmp_path and TMPDIR of an xdist worker can be longer, /tmp is not.
    with tempfile.TemporaryDirectory(prefix="cf-sock-", dir="/tmp") as sock_dir:
        fake = Host(tmp_path, Path(sock_dir))
        yield fake
        fake.close()


def test_a_host_with_everything_has_no_problem(host):
    assert host.problem() == ""


def test_the_preflight_names_the_missing_tool(host):
    for tool in ("git", "curl", "ss", "openssl", "docker", "python3", "bwrap"):
        saved = (host.bin / tool).read_text()
        (host.bin / tool).unlink()
        assert host.problem().startswith(f"{tool} is missing from PATH="), tool
        executable(host.bin / tool, saved.split("\n", 1)[1])
    assert host.problem() == ""


def test_the_preflight_names_the_platform(host):
    host.uname = ("Darwin", "arm64")
    assert host.problem() == "Linux is required, this host is Darwin"
    host.uname = ("Linux", "aarch64")
    assert host.problem().startswith("amd64 is required") and "aarch64" in host.problem()
    host.uname = ("Linux", "amd64")
    assert host.problem() == ""


def test_the_preflight_names_the_docker_problem(host):
    absent = host.problem(sock=host.dir / "none.sock")
    assert absent.startswith("no Docker socket at ") and "rootful" in absent
    host.docker(info="Cannot connect to the Docker daemon", info_rc=1)
    assert "does not answer: Cannot connect" in host.problem()
    host.docker(info="/home/u/.local/share/docker|name=seccomp,name=rootless")
    assert "is rootless, the install needs rootful Docker" in host.problem()
    host.docker(info="/srv/rootless-migration/docker|name=seccomp,profile=builtin")
    assert "rootless" not in host.problem()
    host.docker(info="/srv/data|volume/docker|name=rootless")
    assert "is rootless, the install needs rootful Docker" in host.problem()
    host.docker(compose=False)
    assert host.problem() == "docker compose v2 is missing"
    host.docker(buildx=False)
    assert host.problem() == "docker buildx is missing"


def test_the_preflight_names_python_bubblewrap_and_tzdata(host):
    executable(host.bin / "python3", "exit 1")
    assert host.problem().startswith("python3 3.12 or newer with venv is missing")
    executable(host.bin / "python3", f'exec {sys.executable} "$@"')
    host.system_python.unlink()
    assert "is missing (the offline curator of kolos runs it)" in host.problem()
    host.system_python_tool(tzdata=False)
    assert "has no system tzdata for Europe/Kyiv" in host.problem()
    host.bwrap(fails=True)
    problem = host.problem()
    assert problem.startswith("bubblewrap cannot start a jail") and "user namespaces" in problem
    assert "No permissions to create new namespace" in problem


# --- relative sources, the dist cache ---------------------------------------------------------------------------

def test_relative_sources_are_resolved_against_the_callers_directory(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/postiz-cf.bundle").write_text("x")
    (tmp_path / "factory-dir").mkdir()
    cases = {
        "sub/postiz-cf.bundle": f"{os.path.realpath(tmp_path)}/sub/postiz-cf.bundle",
        "./factory-dir": f"{os.path.realpath(tmp_path)}/factory-dir",
        "https://example.org/r.git": "https://example.org/r.git",
        "git@example.org:org/r.git": "git@example.org:org/r.git",
        "/abs/none.bundle": "/abs/none.bundle",
        "missing.bundle": "missing.bundle",
    }
    for given, expected in cases.items():
        assert call("abs_source", given, cwd=tmp_path).stdout == expected, given
    assert call("abs_dir", "cache/dist", cwd=tmp_path).stdout == f"{tmp_path}/cache/dist"
    assert call("abs_dir", "/var/tmp/cache", cwd=tmp_path).stdout == "/var/tmp/cache"
    assert call("abs_dir", "", cwd=tmp_path).stdout == ""


def test_dist_is_cache_only_when_build_sh_says_so(tmp_path):
    def used(text):
        log = tmp_path / "build.log"
        log.write_text(text, encoding="utf-8")
        return call("dist_used", str(log)).stdout.strip()

    assert used("node t=3s\nimage sha256:abc t=2s\ntotal t=5s\ndist=cache\n") == "cache"
    assert used("node t=900s\nimage sha256:abc t=2s\ntotal t=905s\ndist=build\n") == "build"
    assert used("a new cache: nothing printed\n") == "build"
    assert used("dist=cache\nbroken later\ndist=build\n") == "build"
    assert call("dist_used", str(tmp_path / "missing.log")).stdout.strip() == "build"


# --- gates after the run and the result line --------------------------------------------------------------------

def test_bind_gate_and_home_gate(tmp_path):
    root = tmp_path / "root"
    (root / "home/.docker").mkdir(parents=True)
    binds = tmp_path / "binds.json"
    inside = {"service": "cft-bot", "source": str(root / "state/tls/ca.pem")}
    binds.write_text(json.dumps([inside]))
    ok = call("gate_binds", str(root), str(binds))
    assert ok.returncode == 0 and ok.stdout.strip() == "1 binds, all under the root"
    binds.write_text(json.dumps([inside, {"service": "cft-bot", "source": "/srv/data"}]))
    refused = call("gate_binds", str(root), str(binds))
    assert refused.returncode == 1 and refused.stdout.strip() == "1 binds outside the root, first cft-bot:/srv/data"
    binds.write_text("[]")
    assert call("gate_binds", str(root), str(binds)).returncode == 1
    (root / "home/.docker/config.json").write_text('{"currentContext": "default"}')
    assert call("gate_home", str(root / "home")).returncode == 0
    (root / "home/.git-credentials").write_text("https://user:token@example.org\n")
    found = call("gate_home", str(root / "home"))
    assert found.returncode == 1 and found.stdout.strip() == "credential files in home: .git-credentials"


def test_the_bind_snippet_keeps_the_bind_list_and_none_of_the_secrets(tmp_path):
    root = tmp_path / "root"
    (root / "check").mkdir(parents=True)
    (root / "home").mkdir()
    config = {"services": {
        "cft-factory": {"environment": {"FACTORY_JWT_SECRET": "JWT-SECRET-VALUE"},
                        "volumes": [{"type": "bind", "source": str(root / "state/factory-data"), "target": "/data"},
                                    {"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql"}]},
        "cft-bot": {"environment": {"CFT_DEMO_BOT_TOKEN": "7001:BOT-TOKEN-VALUE"},
                    "volumes": [{"type": "bind", "source": str(root / "state/tls/ca.pem"), "target": "/run/ca.pem"}]},
        "cft-fake": {"environment": ["CFT_SIM_WEBHOOK_SECRET=WEBHOOK-SECRET-VALUE"]},
    }}
    (root / "config.json").write_text(json.dumps(config))
    (root / "cf-clean.rc").write_text('clean() { cat "$root/config.json"; }\nroot=%s\n' % root)
    snippet = root / "check/gate-binds.sh"
    log = root / "check/logs.log"
    done = subprocess.run(["bash", "-c", 'source "$1"; write_config "$2"; run_clean "$3" "$4" "$2"', "_", str(SCRIPT),
                           str(snippet), str(root), str(log)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr + (log.read_text() if log.exists() else "")
    binds = json.loads((root / "check/binds.json").read_text())
    assert binds == [{"service": "cft-bot", "source": str(root / "state/tls/ca.pem")},
                     {"service": "cft-factory", "source": str(root / "state/factory-data")}]
    assert not (root / "check/compose-config.json").exists()
    for path in (root / "check").rglob("*"):
        if path.is_file():
            text = path.read_text(errors="replace")
            assert not any(secret in text for secret in ("JWT-SECRET-VALUE", "BOT-TOKEN-VALUE", "WEBHOOK-SECRET-VALUE")), path
    assert call("gate_binds", str(root), str(root / "check/binds.json")).returncode == 0


def evidence(path, receipts=1, release="1", via="admin", demo=0, message_id=True, status=None, version=2, approved=2,
             approval_version=2, method="sendPhoto", transcript=SPOKEN, notes=None, voices=1,
             batch="b1", job_batch="b1", jobs=1):
    path.mkdir()
    (path / "voice-words.txt").write_text("bread bakery morning\n")
    (path / "receipts.json").write_text(json.dumps({"provider_posts": receipts, "receipts": [
        {"chat_id": -100, "method": method,
         **({"message_id": n + 1 if message_id is True else message_id} if message_id else {})}
        for n in range(receipts)]}))
    (path / "slot.txt").write_text("slot1\n")
    ids = {"post_id": "p1", **({"release_id": release} if release is not None else {})}
    (path / "status.txt").write_text(status if status is not None else (
        f"slot1 2026-12-15T10:05:00+00:00 post v{version} approved={approved} cancelled=False missed=False "
        f"cft-telegram=published\n  cft-telegram: external_ids={json.dumps(ids, separators=(',', ':'))} (+1 not shown)\n"))
    (path / "db.json").write_text(json.dumps({
        "slot": [[version, approved]], "approvals": [[via, approval_version]],
        "deliveries": [["published", json.dumps(ids)]],
        "kolos_drafts": [["p1"]], "demo_postiz": [[demo]], "voices": [[transcript, None, batch]] * voices,
        "curator_jobs": [[job_batch, f"caption\n\n{transcript}" if notes is None else notes]] * jobs,
    }))
    return path


def test_checks_of_the_receipt_status_audit_and_demo(tmp_path):
    good = call("check_result", str(evidence(tmp_path / "good")))
    assert good.returncode == 0 and good.stdout.strip() == (
        "receipt message 1, published, via=admin, demo untouched, voice in the curator's notes")
    for name, kwargs, step in (("two", {"receipts": 2}, "check-receipts"), ("text", {"method": "sendMessage"}, "check-receipts"), ("digit", {"release": "\u00b2", "message_id": "\u00b2"}, "check-receipts"), ("release", {"release": "7"}, "check-status"),
                               ("via", {"via": "cli"}, "check-audit"), ("demo", {"demo": 1}, "check-demo")):
        failed = call("check_result", str(evidence(tmp_path / name, **kwargs)))
        assert failed.returncode == 1 and failed.stdout.split()[0] == step, (name, failed.stdout)


@pytest.mark.parametrize("kwargs, message", [
    ({"transcript": None}, "no transcript"),
    ({"transcript": "Thank you for watching."}, "fewer than two of the words"),
    ({"notes": "caption"}, "not in the notes of the curator job"),
    ({"voices": 0}, "0 voice notes"),
    ({"jobs": 0}, "0 curator jobs made slot slot1"),
    ({"job_batch": "b2"}, "the voice note is in batch b1, slot slot1 was made from batch b2"),  # the text is equal
    ({"batch": None, "job_batch": None}, "the voice note is in batch None"),
    ({"job_batch": None}, "slot slot1 was made from batch None"),  # the job's key is not a batch key
])
def test_voice_ok_needs_the_transcript_in_the_curators_notes(tmp_path, kwargs, message):
    failed = call("check_result", str(evidence(tmp_path / "x", **kwargs)))
    assert failed.returncode == 1 and failed.stdout.startswith("check-voice ") and message in failed.stdout, failed.stdout


def test_the_evidence_snippet_reads_the_voice_and_the_notes_of_the_slots_own_job(tmp_path):
    """write_checks on the factory's real schema: a wrong column or JSON path fails here, not in the live run."""
    from content_factory.storage import Store
    db = tmp_path / "state/factory-data/factory.sqlite3"
    db.parent.mkdir(parents=True)
    (tmp_path / "check").mkdir()
    store = Store(db)
    store.migrate()
    con = store.db
    con.execute("PRAGMA foreign_keys=OFF")

    def insert(table, **known):
        """A row with the given values; every other required column gets a filler."""
        for _, name, kind, notnull, default, _ in con.execute(f"PRAGMA table_info({table})").fetchall():
            if notnull and default is None and name not in known:
                known[name] = 1 if "INT" in kind.upper() else "x"
        con.execute(f"INSERT INTO {table}({','.join(known)}) VALUES({','.join('?' * len(known))})", list(known.values()))

    insert("asset", id="a1", tenant_slug="kolos", data=json.dumps({"transcript": SPOKEN}))
    for update, batch in ((2, "b0"), (3, "b1")):  # the same text twice: block 8 sent update 2
        insert("ingress_update", bot_id="7001", update_id=update, tenant_slug="kolos", kind="voice", asset_id="a1",
               batch_id=batch, ts="2026-12-15T10:00:00+00:00")
    for number, (slot, key) in enumerate((("slot1", "bot:b0:attempt:2"), ("slot2", "bot:b1"), ("slot3", "b0"))):
        insert("curator_job", id=f"j{number}", tenant_slug="kolos", batch_key=key, state="done", finished_at="2026-12-15T10:01:00+00:00", output="{}",
               input=json.dumps({"notes": f"notes of {slot}"}), result=json.dumps({"slots": [{"slot_id": slot}]}))
    con.commit()
    con.close()
    executable(tmp_path / "venv/bin/python", f'exec "{sys.executable}" "$@"')
    (tmp_path / "cf-clean.rc").write_text(f"""state={tmp_path}/state; venv={tmp_path}/venv; slot=slot1; voice_update=2
voice_words="bread bakery morning"
clean() {{ cat > /dev/null; echo '{{}}'; }}
cf() {{ :; }}
""")
    snippet = tmp_path / "checks.sh"
    assert call("write_checks", str(snippet)).returncode == 0
    done = run_block(snippet, tmp_path, {"PYTHONPATH": str(ROOT / "src")})
    assert done.returncode == 0, done.stderr
    got = json.loads((tmp_path / "check/db.json").read_text())
    assert got["voices"] == [[SPOKEN, None, "b0"]] and got["curator_jobs"] == [["b0", "notes of slot1"]]
    assert (tmp_path / "check/voice-words.txt").read_text() == "bread bakery morning\n"
    # A key without "bot:" is not a batch key, even when it equals the batch of the voice note.
    rc = tmp_path / "cf-clean.rc"
    rc.write_text(rc.read_text().replace("slot=slot1", "slot=slot3"))
    bare = run_block(snippet, tmp_path, {"PYTHONPATH": str(ROOT / "src")})
    assert bare.returncode == 0, bare.stderr
    assert json.loads((tmp_path / "check/db.json").read_text())["curator_jobs"] == [[None, "notes of slot3"]]


def test_an_id_that_is_missing_never_matches(tmp_path):
    # Before: str(None) == str(None), a receipt and a delivery without IDs passed as equal.
    both = evidence(tmp_path / "both", message_id=False, release=None)
    failed = call("check_result", str(both))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-receipts" and "no message_id" in failed.stdout
    no_release = evidence(tmp_path / "no-release", release=None)
    failed = call("check_result", str(no_release))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout
    (tmp_path / "blank").mkdir()
    blank = evidence(tmp_path / "blank/x", release="")
    failed = call("check_result", str(blank))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout
    # The status of an unrelated line must not rescue a delivery without a release ID either.
    no_status_id = evidence(tmp_path / "no-status-id", status=(
        "slot1 2026-12-15T10:05:00+00:00 post v2 approved=2 cancelled=False missed=False cft-telegram=published\n"
        '  cft-telegram: external_ids={"post_id":"p1"}\n'))
    failed = call("check_result", str(no_status_id))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout


def test_the_status_line_is_the_one_under_the_slots_own_head_line(tmp_path):
    head = "{} 2026-12-15T10:05:00+00:00 post v2 approved=2 cancelled=False missed=False cft-telegram=published\n"
    ids = '  cft-telegram: external_ids={{"post_id":"{}","release_id":"{}"}}\n'
    neighbour_after = head.format("slot1") + head.format("slot2") + ids.format("p2", "1")
    failed = call("check_result", str(evidence(tmp_path / "after", status=neighbour_after)))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout
    neighbour_before = head.format("slot0") + ids.format("p0", "9") + head.format("slot1") + ids.format("p1", "1")
    good = call("check_result", str(evidence(tmp_path / "before", status=neighbour_before)))
    assert good.returncode == 0, good.stdout
    other_slot_only = head.format("slot9") + ids.format("p9", "1")
    failed = call("check_result", str(evidence(tmp_path / "other", status=other_slot_only)))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout
    similar = head.format("slot10") + ids.format("p10", "1")  # "slot1" is a prefix of "slot10" only without the space
    failed = call("check_result", str(evidence(tmp_path / "similar", status=similar)))
    assert failed.returncode == 1 and failed.stdout.split()[0] == "check-status", failed.stdout


def test_the_admin_approval_must_be_of_the_slots_current_version(tmp_path):
    old = call("check_result", str(evidence(tmp_path / "old", version=2, approved=2, approval_version=1)))
    assert old.returncode == 1 and old.stdout.split()[0] == "check-audit" and "current version 2" in old.stdout
    moved = call("check_result", str(evidence(tmp_path / "moved", version=3, approved=2, approval_version=2)))
    assert moved.returncode == 1 and moved.stdout.split()[0] == "check-audit", moved.stdout
    unapproved = call("check_result", str(evidence(tmp_path / "none", version=2, approved=None, approval_version=2)))
    assert unapproved.returncode == 1 and unapproved.stdout.split()[0] == "check-audit", unapproved.stdout
    current = call("check_result", str(evidence(tmp_path / "current", version=3, approved=3, approval_version=3)))
    assert current.returncode == 0, current.stdout


def test_result_lines_are_one_line_each():
    passed = call("result_pass", "offline", "ok", "build", "1834")
    assert passed.stdout == "PASS curator=offline voice=ok dist=build t=1834s\n"
    failed = call("result_fail", "check-receipts", "2 receipts\n\tin the stub")
    assert failed.stdout == "FAIL check-receipts 2 receipts in the stub\n"
    long = call("result_fail", "reset", "x" * 500)
    assert len(long.stdout.splitlines()) == 1 and len(long.stdout) < 260
    for line in (passed.stdout, failed.stdout, call("result_fail", "gate-home", "").stdout):
        assert RESULT.match(line.strip()), line
