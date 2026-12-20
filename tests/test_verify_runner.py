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
    ],
)
def test_verify_requires_a_successful_pytest_summary(tmp_path, report, remote_status, expected):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    package = project / "src/content_factory"
    package.mkdir(parents=True)
    (package / "cli.py").touch()
    home = tmp_path / "home"
    remote = home / "bin/s3"
    remote.parent.mkdir(parents=True)
    remote.write_text('#!/bin/sh\nprintf "%s\\n" "$PYTEST_REPORT"\nexit "$S3_STATUS"\n')
    remote.chmod(0o700)

    result = subprocess.run(
        ["bash", str(RUNNER), "tests"],
        cwd=project,
        env={**os.environ, "HOME": str(home), "PYTEST_REPORT": report, "S3_STATUS": str(remote_status)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stdout + result.stderr
