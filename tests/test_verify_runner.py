"""Release gate behavior with synthetic output from the S3 runner."""

import os
from pathlib import Path
import subprocess

import pytest


RUNNER = Path(__file__).resolve().parents[1] / ".claude/skills/verify-content-factory/run.sh"


@pytest.mark.parametrize(
    ("report", "remote_status", "expected"),
    [
        ("2597 passed, 9 skipped, 1 warning, 36 subtests passed in 682.73s (0:11:22)", 0, 0),
        ("=== 1837 passed, 8 skipped in 94.39s (0:01:34) ===", 0, 0),
        ("2 passed, 1 subtests failed in 0.13s", 0, 3),
        ("0 passed, 2 skipped in 0.13s", 0, 3),
        ("2 passedextra in 0.13s", 0, 3),
        ("2 passed, 1 subtests passed in 0.13s", 1, 1),
        ("transport ended before the pytest summary", 0, 3),
        ("hq-once: content-factory/full is already green on tree 0123abcd0123, 0.1 h ago", 0, 0),
        ("2 passed in 1.00s\nhq-once: the tree changed during the run, the green result is not recorded", 0, 3),
    ],
)
def test_verify_requires_a_successful_pytest_summary(tmp_path, report, remote_status, expected):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    package = project / "src/content_factory"
    package.mkdir(parents=True)
    (package / "cli.py").touch()
    gate = project / ".claude/skills/content-factory-merge-platform/release-gate-short.sh"
    gate.parent.mkdir(parents=True)
    gate.write_text('#!/bin/sh\n[ "$1" = pytest-cached ] || exit 2\nprintf "%s\\n" "$PYTEST_REPORT"\n'
                    'printf "PYTEST-ONLY rc=%s 2026-12-30T09:00:00Z\\n" "$S3_STATUS"\nexit "$S3_STATUS"\n')

    result = subprocess.run(
        ["bash", str(RUNNER), "tests"],
        cwd=project,
        env={**os.environ, "PYTEST_REPORT": report, "S3_STATUS": str(remote_status)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stdout + result.stderr


@pytest.mark.parametrize(("remote_status", "todo", "expected"), [(0, 0, 0), (124, 0, 1), (2, 1, 3), (2, 0, 1)])
def test_matrix_summary_requires_the_matching_exit_status(tmp_path, remote_status, todo, expected):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    package = tmp_path / "src/content_factory"
    package.mkdir(parents=True)
    (package / "cli.py").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "docker": "echo synthetic-healthy-container",
        "timeout": f'echo "matrix: 17 PASS, 0 FAIL, {todo} TODO (TODO is not a pass)"; exit {remote_status}',
    }.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\n" + body + "\n")
        stub.chmod(0o700)
    result = subprocess.run(
        ["bash", str(RUNNER), "matrix"], cwd=tmp_path, capture_output=True, text=True, timeout=10,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CF_FORK": str(tmp_path)},
    )
    assert result.returncode == expected, result.stdout + result.stderr
