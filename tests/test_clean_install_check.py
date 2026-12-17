"""scripts/clean-install-check.sh without Docker: README blocks, preflight, gates, checks and the result line."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/clean-install-check.sh"
STEPS = ["inputs", "clone", "build-postiz", "build-stt", "reset", "tenants", "overlay", "bot", "curator", "approve",
         "wait", "receipt", "teardown"]
TUESDAY = "2026-12-15T10:00:00+00:00"
RESULT = re.compile(r"^(PASS curator=(offline|custom) voice=(ok|skipped) dist=(build|cache) t=\d+s"
                    r"|FAIL [a-z][a-z0-9-]* \S.*|HOLD shabbat \S+ window=\S+ resume=\S+ horizon=\d+min)$")


def run(*args, now=TUESDAY, **env):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "CF_CLEAN_NOW": now, **env})


def call(function, *args):
    """A function of the script, sourced without running main."""
    return subprocess.run(["bash", "-c", 'source "$1"; shift; "$@"', "_", str(SCRIPT), function, *args],
                          capture_output=True, text=True, timeout=120)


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


# --- README blocks ---------------------------------------------------------------------------------------------

def test_readme_blocks_are_the_thirteen_steps_in_order():
    listed = run("--list-blocks")
    assert listed.returncode == 0, listed.stderr
    rows = [line.split() for line in listed.stdout.splitlines()]
    assert [(int(n), name) for n, name, _ in rows] == list(enumerate(STEPS, 1))
    text = (ROOT / "README.md").read_text(encoding="utf-8")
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
    for name, blocks in cases.items():
        (tmp_path / name).mkdir()
        result = run("--list-blocks", "--readme", str(readme(tmp_path / name, blocks)))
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


# --- the author-path gate ----------------------------------------------------------------------------------------

def test_author_path_gate_finds_a_planted_path(tmp_path):
    factory = repo(tmp_path / "factory", {"src/app.py": "DATA = '/Users/someone/media'\n", "DEBT.md": "the vault\n"})
    postiz = repo(tmp_path / "postiz", {"deploy/x.sh": "echo ok\n"})
    result = run("--gate-paths", f"factory={factory}", f"postiz={postiz}")
    assert result.returncode == 1
    assert result.stdout.strip() == "1 author paths, first factory:src/app.py:1: /Users/"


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


# --- gates after the run and the result line --------------------------------------------------------------------

def test_bind_gate_and_home_gate(tmp_path):
    root = tmp_path / "root"
    (root / "home/.docker").mkdir(parents=True)
    config = tmp_path / "config.json"
    inside = {"type": "bind", "source": str(root / "state/tls/ca.pem"), "target": "/run/ca.pem"}
    config.write_text(json.dumps({"services": {"cft-bot": {"volumes": [inside, {"type": "volume", "source": "x"}]}}}))
    assert call("gate_binds", str(root), str(config)).returncode == 0
    outside = {"type": "bind", "source": "/srv/data", "target": "/data"}
    config.write_text(json.dumps({"services": {"cft-bot": {"volumes": [inside, outside]}}}))
    refused = call("gate_binds", str(root), str(config))
    assert refused.returncode == 1 and refused.stdout.strip() == "1 binds outside the root, first cft-bot:/srv/data"
    (root / "home/.docker/config.json").write_text('{"currentContext": "default"}')
    assert call("gate_home", str(root / "home")).returncode == 0
    (root / "home/.git-credentials").write_text("https://user:token@example.org\n")
    found = call("gate_home", str(root / "home"))
    assert found.returncode == 1 and found.stdout.strip() == "credential files in home: .git-credentials"


def evidence(path, receipts=1, release="1", via="admin", demo=0):
    path.mkdir()
    (path / "receipts.json").write_text(json.dumps(
        {"provider_posts": receipts, "receipts": [{"message_id": n + 1, "chat_id": -100} for n in range(receipts)]}))
    (path / "slot.txt").write_text("slot1\n")
    (path / "status.txt").write_text(
        "slot1 2026-12-15T10:05:00+00:00 post v2 approved=2 cancelled=False missed=False cft-telegram=published\n"
        f'  cft-telegram: external_ids={{"post_id":"p1","release_id":"{release}"}} (+1 not shown)\n')
    (path / "db.json").write_text(json.dumps({
        "slot": [[2, 2]], "approvals": [[via, 2]],
        "deliveries": [["published", json.dumps({"post_id": "p1", "release_id": release})]],
        "kolos_drafts": [["p1"]], "demo_postiz": [[demo]],
    }))
    return path


def test_checks_of_the_receipt_status_audit_and_demo(tmp_path):
    good = call("check_result", str(evidence(tmp_path / "good")))
    assert good.returncode == 0 and good.stdout.strip() == "receipt message 1, published, via=admin, demo untouched"
    for name, kwargs, step in (("two", {"receipts": 2}, "check-receipts"), ("release", {"release": "7"}, "check-status"),
                               ("via", {"via": "cli"}, "check-audit"), ("demo", {"demo": 1}, "check-demo")):
        failed = call("check_result", str(evidence(tmp_path / name, **kwargs)))
        assert failed.returncode == 1 and failed.stdout.split()[0] == step, (name, failed.stdout)


def test_result_lines_are_one_line_each():
    passed = call("result_pass", "offline", "skipped", "build", "1834")
    assert passed.stdout == "PASS curator=offline voice=skipped dist=build t=1834s\n"
    failed = call("result_fail", "check-receipts", "2 receipts\n\tin the stub")
    assert failed.stdout == "FAIL check-receipts 2 receipts in the stub\n"
    long = call("result_fail", "reset", "x" * 500)
    assert len(long.stdout.splitlines()) == 1 and len(long.stdout) < 260
    for line in (passed.stdout, failed.stdout, call("result_fail", "gate-home", "").stdout):
        assert RESULT.match(line.strip()), line
