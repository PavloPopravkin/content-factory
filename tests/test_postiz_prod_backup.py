#!/usr/bin/env python3
"""Run with python3 tests/test_postiz_prod_backup.py. Docker is always a stub."""

import ctypes
import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "ops/postiz_prod_backup.sh"
START = "2026-12-16T10:00:00+00:00"
PROD = {
    "postiz": ("a" * 64, "postiz:fixture"),
    "postiz-postgres": ("b" * 64, "postgres:17-alpine"),
    "temporal-postgresql": ("c" * 64, "postgres:16"),
}
LABEL = "io.content-factory.postiz-backup.job"
RESTORE_DATA = "/var/lib/postgresql/data"
SECRET = "postgresql://test:never-print-this@production.invalid/test"
CHECKOUT = SCRIPT.parents[1]


def write_tenant(path, location):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name("policy.md").write_text("Synthetic policy\n")
    path.write_text(f"""\
schema_version: 1
slug: {path.parent.name}
name: Synthetic
kind: ministry
timezone: Europe/Kyiv
shabbat_locations:
  - {location}
languages: {{content: [en], ops: en, contributors: [en]}}
brand: {{logo: fixture, font: fixture, subtitle_style: fixture}}
policy_file: policy.md
schedule: {{daily_caps: {{post: 1, story: 1, reel: 1}}, min_gap_minutes: 1, hours: ["00:00", "24:00"]}}
approval: {{mode: auto}}
channels:
  - id: synthetic
    type: tg_channel
    publisher: dry
    external_id: synthetic
    secret_ref: SYNTHETIC
    capabilities: [post]
    active_publisher: factory
""")


KYIV = "{name: kyiv, lat: 50.4501, lon: 30.5234, tz: Europe/Kyiv}"
CHICAGO = "{name: chicago, lat: 41.8781, lon: -87.6298, tz: America/Chicago}"
LOS_ANGELES = "{name: los-angeles, lat: 34.05, lon: -118.24, tz: America/Los_Angeles}"


def migrate_factory(path):
    sys.path.insert(0, str(CHECKOUT / "src"))
    try:
        from content_factory.storage import Store
    finally:
        sys.path.pop(0)
    with Store(path) as store:
        store.migrate()


def docker_stub(args):
    with open(os.environ["STUB_LOG"], "a") as log:
        print(json.dumps(args), file=log)
    # Error output from Docker can contain a DSN. It must stay out of the logs.
    print(SECRET, file=sys.stderr)
    state = Path(os.environ["STUB_STATE"])

    if args[:2] == ["container", "ls"]:
        assert {"--all", "--quiet", "--no-trunc", "--filter"} <= set(args)
        label = args[-1].removeprefix(f"label={LABEL}=")
        for entry in state.iterdir():
            descriptor = json.loads(entry.read_text())
            if descriptor["label"] == label:
                print(entry.name)
    elif args[0] == "inspect":
        name = args[-1]
        if (state / name).is_file():
            assert LABEL in args[args.index("--format") + 1]
            descriptor = json.loads((state / name).read_text())
            print(f'/{descriptor["name"]} {descriptor["label"]}')
            return 0
        if name == os.environ.get("STUB_MISSING"):
            return 1
        if name == PROD["postiz"][0]:
            print(os.environ.get("STUB_UPLOADS", "volume\npostiz_postiz-uploads"))
        else:
            container_id, image = PROD[name]
            print(container_id, "true", "postiz", image)
    elif args[:2] == ["volume", "inspect"]:
        assert args[2] == "postiz_postiz-uploads"
    elif args[:2] == ["info", "--format"]:
        print(state.parent)
    elif args[0] == "run":
        assert args[args.index("--network") + 1] == "none"
        assert args[args.index("--pull") + 1] == "never"
        assert args[args.index("--log-driver") + 1] == "none"
        assert "--rm" in args
        name = args[args.index("--name") + 1]
        label = args[args.index("--label") + 1].removeprefix(f"{LABEL}=")
        assert label in name
        assert "--read-only" in args
        image_index = args.index("--entrypoint") + 2
        image = args[image_index]
        entry = args[image_index + 1:]
        assert args[image_index - 1] == "timeout"
        assert entry[:2] == ["-k", "2"] and 0 < int(entry[2]) < 1800
        container_id = hashlib.sha256(name.encode()).hexdigest()
        if entry[3] == "tar":
            assert name.startswith("cf-postiz-archive-")
            assert image == "postgres:17-alpine"
            assert entry[4:] == ["-cf", "-", "-C", "/u", "."]
            if "-v" in args:
                assert args[args.index("-v") + 1] == "postiz_postiz-uploads:/u:ro,nocopy"
            else:
                assert args[args.index("--mount") + 1] == (
                    f"type=bind,source={os.environ['STUB_BIND']},target=/u,readonly,bind-recursive=readonly"
                )
            mounts = [args[i + 1] for i, flag in enumerate(args) if flag == "--mount"]
            archive_mount, = (mount for mount in mounts if f"target={RESTORE_DATA}," in mount)
            assert archive_mount.endswith(f"/scratch/archive,target={RESTORE_DATA},readonly,bind-recursive=disabled")
            if os.environ.get("STUB_HANG_ARCHIVE"):
                (state / container_id).write_text(json.dumps({"name": name, "image": image, "label": label}))
                time.sleep(60)
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                content = b"fixture\n"
                kind = os.environ.get("STUB_UNSAFE_TAR", "")
                member = tarfile.TarInfo("../outside.txt" if kind == "traversal" else "media.txt")
                if kind == "symlink":
                    member.type = tarfile.SYMTYPE
                    member.linkname = "/etc"
                    archive.addfile(member)
                elif kind == "hardlink":
                    member.type = tarfile.LNKTYPE
                    member.linkname = "/etc/passwd"
                    archive.addfile(member)
                else:
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
            data = raw.getvalue()
            if kind == "truncated":
                data = data[:1024]
            sys.stdout.buffer.write(data)
        else:
            assert entry[3:5] == ["sh", "-ec"]
            assert 'initdb -D "$1/db" --username=postgres --auth=trust' in entry[5]
            assert "listen_addresses=127.0.0.1" in entry[5]
            assert "dynamic_shared_memory_type=mmap" in entry[5]
            assert entry[6:] == ["sh", RESTORE_DATA]
            assert name.startswith("cf-postiz-restore-")
            assert "--detach" in args
            assert args[args.index("--ipc") + 1] == "none"
            assert args[args.index("--user") + 1] != "0:0"
            assert args[args.index("--ulimit") + 1] == "core=0"
            mounts = [args[i + 1] for i, flag in enumerate(args) if flag == "--mount"]
            assert len(mounts) == 3
            for mount, suffix in zip(mounts, (
                f"data,target={RESTORE_DATA},bind-recursive=disabled",
                "passwd,target=/etc/passwd,readonly,bind-recursive=disabled",
                "group,target=/etc/group,readonly,bind-recursive=disabled",
            )):
                assert mount.startswith(f"type=bind,source={os.environ['STUB_ROOT']}/backups/.postiz-backup-work.")
                assert mount.endswith(suffix)
                assert "/scratch/" in mount
            assert not {"--tmpfs", "-v", "-p", "--publish"} & set(args)
            assert image in {"postgres:17-alpine", "postgres:16"}
            (state / container_id).write_text(json.dumps({"name": name, "image": image, "label": label}))
            print(container_id)
    elif args[:2] == ["rm", "-fv"]:
        descriptor = json.loads((state / args[2]).read_text())
        assert descriptor["name"].startswith(("cf-postiz-archive-", "cf-postiz-restore-"))
        (state / args[2]).unlink()
    elif args[0] == "exec":
        interactive = args[1] == "-i"
        container, command, *params = args[2:] if interactive else args[1:]
        if container in {PROD["postiz-postgres"][0], PROD["temporal-postgresql"][0]}:
            assert command == "sh" and interactive
            assert params[0] == "-ec" and params[2] == "sh"
            assert "default_transaction_read_only=on" in params[4]
            assert 'pg_dump -w -h /var/run/postgresql -U "$user" -d "$db" -Fc' in params[4]
            source = "postiz" if container == PROD["postiz-postgres"][0] else "temporal"
            assert params[6:] == ([] if source == "postiz" else ["temporal"])
            # The daemon-side exec runs in a separate session. Killing this
            # mock CLI leaves the remote shell and its pg_dump alive.
            remote_env = {**os.environ, "POSTGRES_DB": source}
            shell = [command]
            if source == "postiz" and (busybox := os.environ.get("STUB_BUSYBOX")):
                shell = [busybox, "ash"]
                remote_env["PATH"] = f"{state.parent / 'alpine-bin'}:{remote_env['PATH']}"
            options = dict(
                start_new_session=True, env=remote_env,
                stderr=subprocess.DEVNULL if os.environ.get("STUB_NO_STOP_PROOF") == source else None,
            )
            (state.parent / f"cli-{source}").write_text(str(os.getpid()))
            if os.environ.get("STUB_KEEP_REMOTE_STDIN") == source:
                # Model a daemon that keeps remote stdin open after client
                # disconnect. Extend the remote timer to exercise lease expiry.
                params[5] = "15"
                read_fd, write_fd = os.pipe()
                proc = subprocess.Popen([*shell, *params], stdin=read_fd, pass_fds=(write_fd,), **options)
                os.close(read_fd)
                with os.fdopen(write_fd, "wb", buffering=0) as remote_stdin:
                    try:
                        while pulse := sys.stdin.buffer.readline():
                            remote_stdin.write(pulse)
                    except BrokenPipeError:
                        pass
            else:
                proc = subprocess.Popen([*shell, *params], **options)
            status = proc.wait()
            if os.environ.get("STUB_HOLD_EXEC_OPEN") == source:
                (state.parent / f"exec-exited-{source}").write_text(str(status))
                time.sleep(60)
            return status
        else:
            assert container.startswith("cf-postiz-restore-")
            image = next(
                desc["image"]
                for path in state.iterdir()
                if (desc := json.loads(path.read_text()))["name"] == container
            )
            postiz = image == "postgres:17-alpine"
            if command == "pg_isready":
                assert params[:2] == ["-h", "127.0.0.1"]
                assert params[-1] == "postgres"
            elif command == "createdb":
                assert params == ["-h", "127.0.0.1", "-U", "postgres", "restore_check"]
            elif command == "sh":
                assert interactive and params[-1] == f"{RESTORE_DATA}/backup.dump"
                assert "umask 077" in params[1]
                payload = sys.stdin.read()
                assert payload.startswith("PGDMP postiz" if postiz else "PGDMP temporal")
            elif command == "pg_restore":
                assert params[-1] == f"{RESTORE_DATA}/backup.dump"
                if params[0] == "--list":
                    major = 17 if postiz else 16
                    print(f";     Dumped from database version: {major}.7 (fixture)")
                    if not postiz and os.environ.get("STUB_EMPTY_SCHEMA"):
                        return 0
                    print("1; 1259 42 TABLE public Example postgres")
                    print("2; 0 42 TABLE DATA public Example postgres")
                    if postiz:
                        print("3; 1259 43 TABLE public Post postgres")
                        print("4; 0 43 TABLE DATA public Post postgres")
                elif params[0] == "--data-only":
                    assert postiz and "--table=Post" in params
                    print('COPY public."Post" (id, body) FROM stdin;')
                    if not os.environ.get("STUB_EMPTY_POST"):
                        print(r"1	hello\nworld")
                        print(r"2	\N")
                    print(r"\.")
                else:
                    assert {"--exit-on-error", "--single-transaction", "--no-owner", "restore_check"} <= set(params)
                    if os.environ.get("STUB_FAIL_RESTORE"):
                        return 1
            elif command == "psql":
                assert "restore_check" in params
                if params[-1] == 'SELECT count(*) FROM public."Post"':
                    assert postiz
                    default_count = "0" if os.environ.get("STUB_EMPTY_POST") else "2"
                    print(os.environ.get("STUB_POST_COUNT", default_count))
                else:
                    assert "FROM pg_class" in params[-1]
                    print(os.environ.get("STUB_TABLE_COUNT", "2" if postiz else "1"))
            else:
                raise AssertionError(args)
    else:
        raise AssertionError(args)
    return 0


def pg_lease_fixture(shell, scenario, root):
    """Run in a dedicated subreaper process with no unrelated children."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    scripts = runpy.run_path(str(SCRIPT.with_name("postiz_backup_checks.py")))
    env = {
        "PATH": f"{root / 'bin'}:{Path(sys.executable).parent}:{os.environ['PATH']}",
        "STUB_ROOT": str(root),
        "STUB_BUSYBOX": shutil.which("busybox") or "",
        "POSTGRES_DB": "postiz",
    }
    argv = [shell]
    if Path(shell).name == "busybox":
        argv.append("ash")
        env["PATH"] = f"{root / 'alpine-bin'}:{env['PATH']}"
    if scenario == "failed":
        env["STUB_FAIL_DUMP"] = "postiz"
    elif scenario != "success":
        env["STUB_HANG_DUMP"] = "postiz"
    runtime = "2" if scenario == "deadline" else "12"
    with subprocess.Popen(
        [*argv, "-ec", scripts["PG_EXEC"], "sh", "fixture", scripts["PG_SESSION"], runtime],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        bufsize=0, start_new_session=True,
    ) as process:
        until = time.monotonic() + 10
        dump_started = False
        while process.poll() is None and time.monotonic() < until:
            if not dump_started and (root / "dump-postiz").exists():
                if scenario == "term":
                    process.terminate()
                if scenario == "stdin":
                    process.stdin.close()
                dump_started = True
            if not process.stdin.closed and (scenario != "expiry" or not dump_started):
                expires = int(time.clock_gettime(time.CLOCK_BOOTTIME)) + 4
                try:
                    process.stdin.write(f"{expires}\n".encode())
                except BrokenPipeError:
                    pass
            time.sleep(0.1)
        process.wait(timeout=1)
        adopted_statuses = []
        while time.monotonic() < until:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid:
                adopted_statuses.append(os.waitstatus_to_exitcode(status))
            else:
                time.sleep(0.01)
        else:
            raise RuntimeError("an adopted fixture process did not exit")
        if scenario in {"success", "failed"}:
            assert process.stdout.read() == b"PGDMP postiz\n"
        else:
            assert dump_started, "fixture dump did not start"
        reply = process.stderr.read().splitlines()
        print(json.dumps({
            "exec_status": process.returncode,
            "dump_success": b"fixture dumped" in reply,
            "stopped": b"fixture stopped" in reply,
            "adopted_statuses": adopted_statuses,
        }))


class PostizBackupTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=SCRIPT.parents[1], prefix=".postiz-backup-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        # A synthetic checkout means the window check reads only synthetic tenant metadata.
        checkout = self.checkout = self.root / "checkout"
        self.script = checkout / "ops" / SCRIPT.name
        self.script.parent.mkdir(parents=True)
        for name in (SCRIPT.name, "postiz_backup_checks.py"):
            shutil.copyfile(SCRIPT.parent / name, self.script.parent / name)
        shutil.copytree(CHECKOUT / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(CHECKOUT / "migrations", checkout / "migrations")
        shutil.copyfile(CHECKOUT / "pyproject.toml", checkout / "pyproject.toml")
        self.tenant = checkout / "tenants" / "synthetic" / "tenant.yaml"
        write_tenant(self.tenant, KYIV)
        self.target = self.root / "backups"
        self.bind = self.root / "upload files"
        self.bind.mkdir()
        self.log = self.root / "docker.jsonl"
        self.state = self.root / "docker-state"
        self.state.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name in ("docker", "date", "df", "findmnt", "lsblk", "pg_dump", "sync"):
            executable = bin_dir / name
            executable.symlink_to(Path(__file__).resolve())
        if busybox := shutil.which("busybox"):
            alpine = self.root / "alpine-bin"
            alpine.mkdir()
            (alpine / "bash").symlink_to(Path(__file__).resolve())
            (alpine / "setsid").symlink_to(busybox)
        places = self.root / "places.json"
        places.write_text(json.dumps({"schema": 1, "places": [
            {"name": "kyiv", "lat": 50.4501, "lon": 30.5234, "tz": "Europe/Kyiv"}]}))
        self.env = {
            "PATH": f"{bin_dir}:{Path(sys.executable).parent}:{os.environ['PATH']}",
            "CF_PLATFORM_PLACES": str(places),
            "STUB_NOW": START,
            "STUB_BIND": str(self.bind),
            "STUB_ROOT": str(self.root),
            "STUB_LOG": str(self.log),
            "STUB_STATE": str(self.state),
            "STUB_DATE": shutil.which("date"),
            "STUB_TIMEOUT": shutil.which("timeout"),
            "STUB_SYNC": shutil.which("sync"),
            "STUB_BUSYBOX": busybox or "",
        }

    def run_script(self, *args, **overrides):
        (self.root / "run-clock").unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", str(self.script), *args],
            env={**self.env, **overrides},
            cwd=self.checkout,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        return result

    def apply(self, *args, **overrides):
        return self.run_script("--apply", "--target", str(self.target), *args, **overrides)

    def backup(self, *args, **overrides):
        result = self.apply(*args, **overrides)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.target / result.stdout.splitlines()[0]

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_dry_run_prints_plan_without_running_docker_or_creating_target(self):
        result = self.run_script("--target", str(self.target))
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("docker inspect", "pg_dump", "--network none", "/u:ro", "sha256sum", "verified_partial"):
            self.assertIn(command, result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.target.exists())

    def test_saturday_shabbat_window_and_insufficient_time(self):
        for now, reason in (
            ("2026-12-19T20:30:00+00:00", "Shabbat window"),
            ("2026-12-18T17:00:00+00:00", "Shabbat window"),
            ("2026-12-18T13:07:00+00:00", "Shabbat window"),
        ):
            with self.subTest(now=now):
                result = self.apply(STUB_NOW=now)
                self.assertEqual(result.returncode, 10, result.stderr)
                self.assertIn(reason, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.target.exists())
        saturday = self.run_script("--target", str(self.target), STUB_NOW="2026-12-19T23:58:00+00:00")
        self.assertEqual(saturday.returncode, 0, saturday.stderr)
        allowed = self.run_script("--target", str(self.target), STUB_NOW="2026-12-18T12:23:00+00:00")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_low_disk_refuses_before_docker(self):
        result = self.apply(STUB_FREE_KIB="12582911")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("under 12 GiB", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.target.exists())

    def test_extra_tenant_window_and_invalid_config_fail_closed(self):
        override = self.root / "factory-tenants"
        chicago = override / "chicago" / "tenant.yaml"
        write_tenant(chicago, CHICAGO)
        # Chicago still holds the gate here after the Kyiv window.
        result = self.apply(CF_TENANTS_ROOT=str(override), STUB_NOW="2026-12-19T23:00:00+00:00")
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("Shabbat window", result.stderr)
        chicago_clear = "2026-12-20T00:30:00+00:00"
        result = self.run_script("--target", str(self.target), CF_TENANTS_ROOT=str(override), STUB_NOW=chicago_clear)
        self.assertEqual(result.returncode, 0, result.stderr)
        extra = override / "extra" / "tenant.yaml"
        write_tenant(extra, LOS_ANGELES)
        result = self.apply(CF_TENANTS_ROOT="../factory-tenants", STUB_NOW=chicago_clear)
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("Shabbat window", result.stderr)

        extra.write_text(extra.read_text().replace(f"shabbat_locations:\n  - {LOS_ANGELES}", "shabbat_locations: []"))
        empty = self.root / "empty-tenants"
        empty.mkdir()
        for root in ("", "missing-directory", str(empty), str(extra), str(override)):
            result = self.apply(CF_TENANTS_ROOT=root)
            self.assertEqual(result.returncode, 10, result.stderr)
            self.assertIn("Shabbat check failed", result.stderr)
        extra.unlink()
        extra.hardlink_to(chicago)
        result = self.apply(CF_TENANTS_ROOT=str(override))
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertFalse(self.calls())

    def test_publication_gate_rereads_override_after_start(self):
        override = self.root / "factory-tenants"
        chicago = override / "chicago" / "tenant.yaml"
        write_tenant(chicago, CHICAGO)
        extra = override / "extra" / "tenant.yaml"
        result = self.apply(
            CF_TENANTS_ROOT="../factory-tenants", STUB_NOW="2026-12-20T00:30:00+00:00",
            STUB_ADD_EXTRA_AT_CUTOFF=str(extra),
        )
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("Shabbat window", result.stderr)
        self.assertTrue(extra.exists())
        self.assertTrue(any(call[0] == "run" for call in self.calls()))
        self.assertFalse(list(self.target.iterdir()))

    def test_encrypted_mount_and_canonical_path_required_before_docker(self):
        for overrides, explanation in (
            ({"STUB_UNMOUNTED": "1"}, "mounted encrypted filesystem"),
            ({"STUB_DEVICE_TYPE": "disk"}, "dm-crypt"),
            ({"STUB_WRONG_MOUNT": "1"}, "stay on the encrypted"),
            ({"STUB_MOUNT_PATH": "/elsewhere"}, "filesystem identity"),
        ):
            with self.subTest(overrides=overrides):
                result = self.apply(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(explanation, result.stderr)
        link = self.root / "backup-link"
        link.symlink_to(self.target, target_is_directory=True)
        result = self.run_script("--apply", "--target", str(link))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("noncanonical", result.stderr)
        self.assertFalse(self.calls())
        self.assertFalse(self.target.exists())

    def test_missing_production_container_refuses_before_dump(self):
        for name in PROD:
            with self.subTest(name=name):
                result = self.apply(STUB_MISSING=name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"missing production container {name}", result.stderr)
        self.assertTrue(all(call[0] == "inspect" for call in self.calls()))
        self.assertFalse(self.target.exists())

    def test_readable_sqlite_on_another_mount_stops_before_docker(self):
        source = self.root / "factory.sqlite3"
        migrate_factory(source)
        with sqlite3.connect(source) as valid:
            self.assertEqual(valid.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        result = self.apply("--factory-db", str(source), STUB_UNTRUSTED_PATH=str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("factory SQLite source and sidecars must stay", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.target.exists())

    def test_apply_permissions_checksums_receipts_and_no_complete_rotation(self):
        backup = self.backup(STUB_FREE_KIB="12582912")
        self.assertEqual(backup.name, "20261216T100000Z")
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        self.assertEqual(
            {file.name for file in backup.iterdir()},
            {"postiz.dump", "temporal-temporal.dump", "uploads.tar", "SHA256SUMS", "receipt.json"},
        )
        for file in backup.iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        subprocess.run(["sha256sum", "--check", "--status", "SHA256SUMS"], cwd=backup, check=True)
        with tarfile.open(backup / "uploads.tar") as archive:
            self.assertEqual(archive.getnames(), ["media.txt"])
        receipt = json.loads((backup / "receipt.json").read_text())
        self.assertEqual(receipt["status"], "verified_partial")
        self.assertIs(receipt["complete_restore"], False)
        self.assertEqual(receipt["capture_consistency"], "independent_capture_intervals")
        components = receipt["components"]
        captures = []
        for name in ("postiz_sql", "temporal_history", "postiz_uploads"):
            component = components[name]
            self.assertTrue(component["scope"])
            start = component["capture"]["started_at"]
            end = component["capture"]["finished_at"]
            captures.append((start, end))
            self.assertLess(start, end)
            self.assertLess(end, component["verification"]["started_at"])
            self.assertEqual(component["verification"]["status"], "verified")
            artifact, = component["artifacts"]
            self.assertEqual(artifact["sha256"], hashlib.sha256((backup / artifact["path"]).read_bytes()).hexdigest())
        self.assertEqual(captures, sorted(captures))
        self.assertEqual(len(set(captures)), 3)
        for name in ("factory_sqlite", "temporal_visibility"):
            self.assertEqual(components[name]["capture"]["status"], "absent")
            self.assertEqual(components[name]["verification"]["status"], "absent")
            self.assertEqual(components[name]["artifacts"], [])
        self.assertIn("Elasticsearch", components["temporal_visibility"]["scope"])

        for day in range(1, 9):
            old = self.target / f"202612{day:02d}T010000Z"
            old.mkdir()
            (old / "SHA256SUMS").write_text("legacy generation")
        prior = set(self.target.iterdir())
        newest = self.backup(STUB_NOW="2026-12-17T10:00:00+00:00")
        self.assertEqual(set(self.target.iterdir()), prior | {newest})

    def test_bind_mount_and_one_temporal_database(self):
        backup = self.backup(STUB_UPLOADS=f"bind\n{self.bind}")
        self.assertEqual([path.name for path in backup.glob("temporal-*.dump")], ["temporal-temporal.dump"])
        run = next(call for call in self.calls() if call[0] == "run")
        self.assertIn(f"type=bind,source={self.bind},target=/u,readonly,bind-recursive=readonly", run)

    def test_failed_or_timed_out_dump_never_publishes_or_prunes(self):
        good = self.backup()
        result = self.apply(STUB_NOW="2026-12-17T10:00:00+00:00", STUB_FAIL_DUMP="temporal")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pg_dump failed", result.stderr)
        self.assertEqual(list(self.target.iterdir()), [good])

    def test_restore_failure_and_deadline_keep_prior_generation(self):
        good = self.backup()
        for overrides, explanation in (
            ({"STUB_FAIL_RESTORE": "1"}, "restore failed"),
            ({"STUB_END_NOW": "2026-12-17T10:30:00+00:00"}, "deadline reached"),
        ):
            with self.subTest(overrides=overrides):
                result = self.apply(STUB_NOW="2026-12-17T10:00:00+00:00", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(explanation, result.stderr)
                self.assertEqual(list(self.target.iterdir()), [good])
                self.assertFalse(list(self.state.iterdir()))

    def test_post_rename_directory_sync_timeout_preserves_history(self):
        good = self.backup()
        prior = {path.name: path.read_bytes() for path in good.iterdir()}
        (self.root / "bin" / "timeout").symlink_to(Path(__file__).resolve())
        result = self.apply(STUB_NOW="2026-12-17T10:00:00+00:00", STUB_POST_RENAME_TIMEOUT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed to sync the backup directory", result.stderr)
        self.assertEqual((self.root / "pending-seen").read_text(), "unverified")
        self.assertEqual(list(self.target.iterdir()), [good])
        self.assertEqual({path.name: path.read_bytes() for path in good.iterdir()}, prior)
        self.assertFalse(list(self.state.iterdir()))

    def test_unsafe_or_incomplete_upload_archive_is_never_published(self):
        for kind in ("traversal", "symlink", "hardlink", "truncated"):
            with self.subTest(kind=kind):
                result = self.apply(STUB_UNSAFE_TAR=kind)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("uploads archive or safe restore check failed", result.stderr)
                self.assertFalse(list(self.target.iterdir()))
                self.assertFalse(list(self.state.iterdir()))
                self.assertFalse(list(self.root.rglob("outside.txt")))

    def test_selected_sqlite_snapshot_includes_committed_wal_and_excludes_uncommitted_rows(self):
        source = self.root / "factory.sqlite3"
        migrate_factory(source)
        live = sqlite3.connect(source)
        self.addCleanup(live.close)
        self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        live.executescript(
            "PRAGMA wal_autocheckpoint=0;"
            "PRAGMA foreign_keys=ON;"
            "INSERT INTO tenant(tenant_slug,name,config) VALUES('synthetic','Synthetic','{}');"
            "INSERT INTO slot(id,tenant_slug,at,kind,caption,version) "
            "VALUES('committed','synthetic','2026-12-16T08:00:00Z','post','fixture',1);"
        )
        live.execute(
            "INSERT INTO slot(id,tenant_slug,at,kind,caption,version) "
            "VALUES('uncommitted','synthetic','2026-12-16T09:00:00Z','post','fixture',1)"
        )
        self.assertGreater(source.with_name(source.name + "-wal").stat().st_size, 0)
        with sqlite3.connect(source.as_uri() + "?immutable=1", uri=True) as base:
            self.assertEqual(base.execute("SELECT count(*) FROM slot").fetchone(), (0,))

        backup = self.backup("--factory-sqlite", str(source))
        artifact = backup / "factory.sqlite3"
        self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
        with sqlite3.connect(artifact.as_uri() + "?mode=ro", uri=True) as restored:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(restored.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(restored.execute("SELECT id FROM slot").fetchall(), [("committed",)])
        self.assertEqual(live.execute("SELECT id FROM slot ORDER BY id").fetchall(), [("committed",), ("uncommitted",)])
        component = json.loads((backup / "receipt.json").read_text())["components"]["factory_sqlite"]
        self.assertEqual(component["capture"]["status"], "captured")
        self.assertEqual(component["verification"]["status"], "verified")
        self.assertEqual(component["artifacts"], [{
            "path": artifact.name, "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }])
        result = self.run_script("--verify", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified_partial", result.stdout)

    def test_sqlite_placeholders_with_current_migration_versions_are_refused(self):
        source = self.root / "factory.sqlite3"
        reference = self.root / "reference.sqlite3"
        migrate_factory(reference)
        with sqlite3.connect(source) as fake, sqlite3.connect(reference) as expected:
            for name, definition in expected.execute("SELECT name, sql FROM sqlite_schema WHERE type='table'"):
                if name == "schema_migrations":
                    fake.execute(definition)
                    fake.executemany("INSERT INTO schema_migrations VALUES(?,?,?,?)", expected.execute(
                        "SELECT version, tenant_slug, name, checksum FROM schema_migrations"
                    ))
                elif not name.startswith("sqlite_"):
                    fake.execute(f'CREATE TABLE "{name}"(id INTEGER)')
        result = self.apply("--factory-db", str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("factory SQLite restore integrity check failed", result.stderr)
        self.assertFalse(list(self.target.iterdir()))

    def test_explicit_bad_or_shadow_sqlite_is_refused(self):
        source = self.root / "factory.sqlite3"
        for selected, explanation in (
            (source, "missing or unreadable"),
            (self.root / "shadow.sqlite3", "outside backup and shadow paths"),
        ):
            result = self.apply("--factory-sqlite", str(selected))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(explanation, result.stderr)
        self.assertFalse(self.calls())
        source.write_bytes(b"SQLite format 3\0" + b"\x00" * 100)
        result = self.apply("--factory-sqlite", str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("factory SQLite capture failed", result.stderr)
        self.assertFalse(list(self.target.iterdir()))

    def test_stale_cleanup_requires_marker_label_and_target_lock(self):
        self.target.mkdir(mode=0o700)
        meta = self.target.stat()
        stale = "a0000000-0000-0000-0000-000000000001"
        foreign = "a0000000-0000-0000-0000-000000000002"
        for job, identity in ((stale, f"{meta.st_dev}:{meta.st_ino}"), (foreign, "0:0")):
            directory = self.target / f".postiz-backup-work.{job}"
            directory.mkdir(mode=0o700)
            owner = directory / "owner"
            owner.write_text(f"{LABEL}={job} root={identity}\n")
            owner.chmod(0o600)
            container = f"cf-postiz-archive-{job}"
            (self.state / hashlib.sha256(container.encode()).hexdigest()).write_text(
                json.dumps({"name": container, "label": job, "image": "postgres:17-alpine"})
            )
        fd = os.open(self.target, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.apply()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("holds the target lock", result.stderr)
            self.assertEqual(len(list(self.state.iterdir())), 2)
        finally:
            os.close(fd)
        self.backup()
        self.assertFalse((self.target / f".postiz-backup-work.{stale}").exists())
        self.assertTrue((self.target / f".postiz-backup-work.{foreign}").exists())
        remaining, = self.state.iterdir()
        self.assertEqual(json.loads(remaining.read_text())["label"], foreign)

    def test_term_cancels_active_child_and_cleans_owned_work(self):
        with subprocess.Popen(
            ["bash", str(self.script), "--apply", "--target", str(self.target)],
            env={**self.env, "STUB_HANG_ARCHIVE": "1"},
            cwd=self.checkout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                until = time.monotonic() + 10
                while not list(self.state.iterdir()) and process.poll() is None and time.monotonic() < until:
                    time.sleep(0.02)
                self.assertTrue(list(self.state.iterdir()), "archive did not start")
                process.terminate()
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 143, stdout + stderr)
                self.assertNotIn(SECRET, stdout + stderr)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)
        self.assertFalse(list(self.target.iterdir()))
        self.assertFalse(list(self.state.iterdir()))

    def wait_for_dump(self, source, process):
        record = self.root / f"dump-{source}"
        until = time.monotonic() + 10
        while not record.exists() and process.poll() is None and time.monotonic() < until:
            time.sleep(0.02)
        self.assertTrue(record.exists(), "remote pg_dump did not start")
        return int(record.read_text())

    def assert_dump_stopped(self, pid):
        status = Path(f"/proc/{pid}/stat")
        until = time.monotonic() + 5
        while time.monotonic() < until:
            try:
                status.stat()
            except (FileNotFoundError, ProcessLookupError):
                return
            time.sleep(0.02)
        self.fail(f"remote pg_dump {pid} was not reaped")

    @unittest.skipUnless(sys.platform == "linux", "requires a Linux child subreaper")
    def test_remote_dump_supervisor_reaps_every_child(self):
        shells = [shell for name in ("bash", "busybox") if (shell := shutil.which(name))]
        self.assertTrue(shells)
        for shell in shells:
            for scenario in ("success", "failed", "expiry", "deadline", "stdin", "term"):
                with self.subTest(shell=shell, scenario=scenario):
                    (self.root / "dump-postiz").unlink(missing_ok=True)
                    result = subprocess.run(
                        [sys.executable, __file__, "pg-lease-fixture", shell, scenario, str(self.root)],
                        capture_output=True, text=True, timeout=15, check=True,
                    )
                    actual = json.loads(result.stdout)
                    self.assertEqual(actual, {
                        "exec_status": 0,
                        "dump_success": scenario == "success",
                        "stopped": True,
                        "adopted_statuses": [],
                    })

    def test_term_and_logout_stop_owned_remote_dumps_and_leave_unrelated_process(self):
        with subprocess.Popen(
            [str(self.root / "bin" / "pg_dump"), "-w", "-h", "/var/run/postgresql", "-U", "postgres",
             "-d", "postiz", "-Fc", "--lock-wait-timeout=5s"],
            env={**self.env, "STUB_UNRELATED_DUMP": "1"}, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as unrelated:
            try:
                for source, signum in (("postiz", signal.SIGTERM), ("temporal", signal.SIGHUP)):
                    with self.subTest(source=source), subprocess.Popen(
                        ["bash", str(self.script), "--apply", "--target", str(self.target)],
                        env={**self.env, "STUB_HANG_DUMP": source},
                        cwd=self.checkout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ) as process:
                        try:
                            pid = self.wait_for_dump(source, process)
                            process.send_signal(signum)
                            stdout, stderr = process.communicate(timeout=10)
                            self.assertEqual(process.returncode, 128 + signum, stdout + stderr)
                            self.assertNotIn("WARNING", stderr)
                            self.assertNotIn(SECRET, stdout + stderr)
                            self.assert_dump_stopped(pid)
                            self.assertIsNone(unrelated.poll())
                        finally:
                            if process.poll() is None:
                                process.terminate()
                                process.communicate(timeout=10)
                    self.assertFalse(list(self.target.iterdir()))
            finally:
                unrelated.terminate()

    def test_phase_timeout_stops_independently_running_dumps_in_both_containers(self):
        (self.root / "bin" / "timeout").symlink_to(Path(__file__).resolve())
        for source in ("postiz", "temporal"):
            with self.subTest(source=source):
                result = self.apply(
                    STUB_HANG_DUMP=source, STUB_SHORT_PG_RUNTIME=source, STUB_KEEP_REMOTE_STDIN=source,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("pg_dump failed", result.stderr)
                self.assertNotIn("WARNING", result.stderr)
                self.assert_dump_stopped(int((self.root / f"dump-{source}").read_text()))
                self.assertFalse(list(self.target.iterdir()))

    def test_cli_death_stops_remote_dump(self):
        source = "postiz"
        with subprocess.Popen(
            ["bash", str(self.script), "--apply", "--target", str(self.target)],
            env={**self.env, "STUB_HANG_DUMP": source}, cwd=self.checkout,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                pid = self.wait_for_dump(source, process)
                cli = int((self.root / f"cli-{source}").read_text())
                os.kill(cli, signal.SIGKILL)
                # The CLI and remote dump live in separate sessions.
                self.assertTrue(Path(f"/proc/{pid}/stat").is_file())
                stdout, stderr = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0, stdout + stderr)
                self.assert_dump_stopped(pid)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)

    def test_unconfirmed_remote_stop_writes_durable_warning_and_blocks_next_dump(self):
        source = "postiz"
        (self.root / "bin" / "timeout").symlink_to(Path(__file__).resolve())
        result = self.apply(STUB_HANG_DUMP=source, STUB_SHORT_PG_RUNTIME=source, STUB_NO_STOP_PROOF=source)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("WARNING: cannot prove production pg_dump stopped", result.stderr)
        self.assert_dump_stopped(int((self.root / f"dump-{source}").read_text()))
        work, = self.target.iterdir()
        marker = work / "pg-exec-unconfirmed"
        self.assertIn(PROD["postiz-postgres"][0], marker.read_text())
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        self.log.unlink()
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(marker.exists())
        self.assertFalse(any(call[0] == "exec" for call in self.calls()))

    def test_stop_receipt_without_cli_completion_keeps_warning(self):
        source = "postiz"
        (self.root / "bin" / "timeout").symlink_to(Path(__file__).resolve())
        result = self.apply(STUB_SHORT_PG_RUNTIME=source, STUB_HOLD_EXEC_OPEN=source)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("WARNING: cannot prove production pg_dump stopped", result.stderr)
        self.assertEqual((self.root / f"exec-exited-{source}").read_text(), "0")
        work, = self.target.iterdir()
        self.assertTrue((work / "pg-exec-unconfirmed").is_file())

    def test_archive_process_timeout_cleans_owned_work(self):
        (self.root / "bin" / "timeout").symlink_to(Path(__file__).resolve())
        result = self.apply(STUB_HANG_ARCHIVE="1", STUB_SHORT_ARCHIVE_TIMEOUT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tar failed", result.stderr)
        self.assertFalse(list(self.target.iterdir()))
        self.assertFalse(list(self.state.iterdir()))

    def test_verify_uses_only_throwaway_containers_and_compares_counts(self):
        backup = self.backup()
        self.log.unlink()
        result = self.run_script("--verify", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["postiz.dump 2 tables", "postiz.dump 2 Post rows",
             "temporal-temporal.dump 1 tables", "verified_partial"],
        )
        calls = self.calls()
        starts = [call for call in calls if call[0] == "run"]
        self.assertEqual([call[call.index("--entrypoint") + 2] for call in starts], ["postgres:17-alpine", "postgres:16"])
        names = {call[call.index("--name") + 1] for call in starts}
        self.assertEqual(len(names), 2)
        self.assertEqual(
            {call[2] for call in calls if call[:2] == ["rm", "-fv"]},
            {hashlib.sha256(name.encode()).hexdigest() for name in names},
        )
        for call in calls:
            self.assertIn(call[0], {"run", "exec", "rm", "info", "container", "inspect"})
            if call[0] == "exec":
                self.assertIn(call[2] if call[1] == "-i" else call[1], names)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_verify_empty_post_copy(self):
        backup = self.backup()
        result = self.run_script("--verify", str(backup), STUB_EMPTY_POST="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("postiz.dump 0 Post rows", result.stdout)

    def test_verify_refuses_bad_checksum_before_starting_any_container(self):
        backup = self.backup()
        (backup / "postiz.dump").write_bytes(b"corrupted")
        self.log.unlink()
        result = self.run_script("--verify", str(backup))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA256SUMS mismatch", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_verify_count_mismatch_or_restore_error_cleans_up(self):
        backup = self.backup()
        for overrides, error in (
            ({"STUB_TABLE_COUNT": "4"}, "tables: got 4, expected 2"),
            ({"STUB_POST_COUNT": "0"}, "Post rows: got 0, expected 2"),
            ({"STUB_FAIL_RESTORE": "1"}, "restore failed"),
            ({"STUB_EMPTY_SCHEMA": "1"}, "empty schema"),
        ):
            with self.subTest(error=error):
                self.log.unlink()
                result = self.run_script("--verify", str(backup), **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertEqual(list(self.state.iterdir()), [])
                self.assertIn(["rm", "-fv"], [call[:2] for call in self.calls()])


if __name__ == "__main__":
    if sys.argv[1:2] == ["pg-lease-fixture"]:
        pg_lease_fixture(sys.argv[2], sys.argv[3], Path(sys.argv[4]))
        sys.exit(0)
    tool = Path(sys.argv[0]).name
    if tool == "docker":
        sys.exit(docker_stub(sys.argv[1:]))
    if tool == "bash":
        busybox = os.environ["STUB_BUSYBOX"]
        os.execv(busybox, [busybox, "ash", *sys.argv[1:]])
    if tool == "pg_dump":
        args = sys.argv[1:]
        source = args[args.index("-d") + 1]
        unrelated = os.environ.get("STUB_UNRELATED_DUMP")
        if unrelated or source == os.environ.get("STUB_HANG_DUMP"):
            record = Path(os.environ["STUB_ROOT"]) / ("dump-unrelated" if unrelated else f"dump-{source}")
            temporary = record.with_suffix(".tmp")
            temporary.write_text(str(os.getpid()))
            temporary.replace(record)
            time.sleep(60)
        assert os.environ["PGOPTIONS"] == "-c default_transaction_read_only=on"
        print("PGDMP", source)
        sys.exit(124 if source == os.environ.get("STUB_FAIL_DUMP") else 0)
    if tool == "date":
        if sys.argv[1:] == ["+%s"]:
            clock = Path(os.environ["STUB_ROOT"]) / "run-clock"
            if clock.exists() and (extra := os.environ.get("STUB_ADD_EXTRA_AT_CUTOFF")):
                write_tenant(Path(extra), LOS_ANGELES)
            now = os.environ.get("STUB_END_NOW", os.environ["STUB_NOW"]) if clock.exists() else os.environ["STUB_NOW"]
            clock.touch()
            print(int(datetime.datetime.fromisoformat(now).timestamp()))
            sys.exit(0)
        if sys.argv[1:] == ["-u", "+%FT%T.%NZ"]:
            sequence = Path(os.environ["STUB_ROOT"]) / "clock"
            value = int(sequence.read_text()) + 1 if sequence.exists() else 1
            sequence.write_text(str(value))
            now = datetime.datetime.fromisoformat(os.environ["STUB_NOW"])
            print(now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{value:09d}Z")
            sys.exit(0)
        os.execv(os.environ["STUB_DATE"], [os.environ["STUB_DATE"], *sys.argv[1:]])
    if tool == "df":
        print("Filesystem 1024-blocks Used Available Capacity Mounted on")
        print(f"fixture 40000000 10000000 {os.environ.get('STUB_FREE_KIB', '30000000')} 25% /")
        sys.exit(0)
    if tool == "findmnt":
        if "--mountpoint" in sys.argv:
            assert sys.argv[-1] == "/secure"
            if os.environ.get("STUB_UNMOUNTED"):
                sys.exit(1)
            print("84 253:7 ext4 /", os.environ.get("STUB_MOUNT_PATH", "/secure"))
        else:
            assert "--target" in sys.argv
            candidate = Path(sys.argv[-1])
            root = Path(os.environ["STUB_ROOT"])
            untrusted = str(candidate) == os.environ.get("STUB_UNTRUSTED_PATH")
            print("84" if candidate.is_relative_to(root) and not (untrusted or os.environ.get("STUB_WRONG_MOUNT")) else "101")
        sys.exit(0)
    if tool == "lsblk":
        assert sys.argv[-1] == "/dev/block/253:7"
        print(os.environ.get("STUB_DEVICE_TYPE", "crypt"))
        sys.exit(0)
    if tool == "timeout":
        args = sys.argv[1:]
        if os.environ.get("STUB_SHORT_ARCHIVE_TIMEOUT") and args[3:5] == ["docker", "run"] and "tar" in args[5:]:
            args[2] = "0.5"
        if args[3] == "python3" and args[5] == "pg_dump" and os.environ.get("STUB_SHORT_PG_RUNTIME"):
            source = args[10] if len(args) > 10 else "postiz"
            if source == os.environ["STUB_SHORT_PG_RUNTIME"]:
                args[9] = "2"
        if os.environ.get("STUB_POST_RENAME_TIMEOUT") and args[3:5] == ["sync", "--"] and len(args) == 6:
            target = Path(os.environ["STUB_ROOT"]) / "backups"
            if args[5] == str(target) and any(target.glob("*/.pending-receipt")):
                args[2] = "0.5"
        executable = os.environ["STUB_TIMEOUT"]
        os.execv(executable, [executable, *args])
    if tool == "sync":
        root = Path(os.environ["STUB_ROOT"])
        if os.environ.get("STUB_POST_RENAME_TIMEOUT") and sys.argv[1:] == ["--", str(root / "backups")]:
            pending = list((root / "backups").glob("*/.pending-receipt"))
            if pending:
                generation = pending[0].parent
                visibility = "verified" if (generation / "receipt.json").exists() else "unverified"
                (root / "pending-seen").write_text(visibility)
                time.sleep(60)
        executable = os.environ["STUB_SYNC"]
        os.execv(executable, [executable, *sys.argv[1:]])
    unittest.main()
