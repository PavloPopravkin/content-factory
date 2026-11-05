"""File-system jail for the curator subprocess: bubblewrap (PLAN-PLATFORM 3 "куратор в песочнице", F3 T3.3).

The runner alone gives the curator a scrubbed environment and its own directory, but the process keeps the
rights of the runner's user: it could open the factory database by its absolute path, read another tenant's
files or the operator's credentials (DEBT, T3.8 review). With `sandbox: bwrap` the command runs in fresh
namespaces where the only writable path is its own sandbox directory and the only other visible paths are
the system (`/usr`, read-only), the few `/etc` files DNS and TLS need, and the read-only directories named in
the config (the curator binary). Nothing else of the host file system exists inside.

The network stays shared: a headless LLM CLI has to reach its API. The curator holds no key of ours (the
runner refuses channel, Postiz and bot secrets in `env_allow`), so the network gives it nothing to publish with.

`--die-with-parent` ties the jailed process to bwrap: when the runner kills bwrap's process group at the
Shabbat boundary or on timeout, the kernel kills the curator as well, even though it sits in its own session.

`verify()` proves the jail before the first run: a probe inside the same jail looks for the paths that must
stay out of reach (the database, the tenant directory, the facts file, the runner's home). A visible path, or a
bwrap that cannot start, is a configuration error: the runner then refuses to run the curator at all.
"""
from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

# Read-only system paths. Missing ones are skipped (`--ro-bind-try`), so the list works on other distributions.
SYSTEM_RO = ("/usr", "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl", "/etc/ca-certificates",
             "/etc/pki", "/etc/ld.so.cache", "/etc/localtime", "/run/systemd/resolve")
# Merged-/usr systems link these into /usr; older ones keep real directories.
TOP_LEVEL = ("bin", "lib", "lib64", "sbin")
PROBE_TIMEOUT_S = 20


class SandboxError(RuntimeError):
    """The jail cannot be built or does not hide what it must hide."""


def _top_level() -> list[str]:
    args: list[str] = []
    for name in TOP_LEVEL:
        path = Path("/") / name
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            args += ["--ro-bind", str(path), str(path)]
    return args


class Bwrap:
    def __init__(self, ro_paths: Sequence[str | Path] = (), *, executable: str | None = None):
        found = executable or shutil.which("bwrap")
        if found is None:
            raise SandboxError("bwrap is not installed; the curator cannot run without its jail")
        self.executable = found
        paths = []
        for raw in ro_paths:
            path = Path(raw)
            if not path.is_absolute():
                raise SandboxError(f"sandbox path must be absolute: {raw}")
            paths.append(str(path.resolve()))
        self.ro_paths = tuple(dict.fromkeys(paths))

    def argv(self, command: Sequence[str], box: Path) -> list[str]:
        """The bwrap command line that runs `command` with `box` as its only writable directory and cwd."""
        box = Path(box).resolve()
        args = [self.executable, "--die-with-parent", "--new-session", "--unshare-all", "--share-net",
                "--ro-bind", "/usr", "/usr", *_top_level()]
        for path in SYSTEM_RO[1:]:
            args += ["--ro-bind-try", path, path]
        args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for path in self.ro_paths:
            args += ["--ro-bind", path, path]
        args += ["--bind", str(box), str(box), "--chdir", str(box), "--", *command]
        return args

    def verify(self, forbidden: Sequence[str | Path], *, workdir: Path) -> None:
        """Run a probe in the jail; raise SandboxError if any forbidden path is visible or the jail fails."""
        targets = [str(Path(p).resolve()) for p in forbidden]
        workdir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="cf-sandbox-probe-", dir=workdir) as box:
            probe = ["/bin/sh", "-c", 'for p in "$@"; do [ -e "$p" ] && echo "$p"; done; echo probe-ok', "sh",
                     *targets]
            try:
                done = subprocess.run(self.argv(probe, Path(box)), env={"PATH": "/usr/bin:/bin"}, cwd=box,
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_TIMEOUT_S)
            except (OSError, subprocess.SubprocessError) as exc:
                raise SandboxError(f"bwrap probe did not run: {exc}") from exc
        lines = done.stdout.decode("utf-8", "replace").splitlines()
        if done.returncode != 0 or not lines or lines[-1] != "probe-ok":
            tail = done.stderr.decode("utf-8", "replace").strip()[-300:]
            raise SandboxError(f"bwrap probe failed with code {done.returncode}: {tail}")
        visible = lines[:-1]
        if visible:
            raise SandboxError(f"the jail shows paths it must hide: {visible}")
