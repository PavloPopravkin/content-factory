"""Offline checks for the one-time YourHelp working database."""

from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
try:
    import postiz_backup_checks
    import yourhelp_bootstrap as bootstrap
finally:
    sys.path.pop(0)


class PathTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.secure = root / "secure"
        self.db = self.secure / "working" / "yourhelp.sqlite3"
        self.db.parent.mkdir(mode=0o700, parents=True)
        self.enterContext(patch.object(bootstrap, "SECURE", self.secure))
        self.enterContext(patch.dict(os.environ, CF_DB=str(self.db), CF_TENANTS_ROOT=str(root)))

    def test_requires_canonical_paths_and_a_private_existing_parent(self):
        with patch.object(bootstrap, "secure_mount") as mount:
            self.assertEqual(bootstrap.operator_paths(existing=False)[0], self.db)
            for path in (str(self.db.parent / "shadow.sqlite3"),
                         str(self.secure / "backups" / "db"),
                         str(self.secure / "legacy" / "db"),
                         str(self.db.parent) + "/../working/db",
                         "relative.sqlite3"):
                with self.subTest(path=path), patch.dict(os.environ, CF_DB=path):
                    with self.assertRaises(bootstrap.Refused):
                        bootstrap.operator_paths(existing=False)
            absent = self.secure / "missing"
            with patch.dict(os.environ, CF_DB=str(absent / "db")), self.assertRaises(FileNotFoundError):
                bootstrap.operator_paths(existing=False)
            self.assertFalse(absent.exists())
            self.db.parent.chmod(0o755)
            with self.assertRaisesRegex(bootstrap.Refused, "nonprivate_database_directory"):
                bootstrap.operator_paths(existing=False)
            mount.assert_called_once_with(self.db.parent)

    def test_secure_mount_checks_device_and_mount_id(self):
        root = f"71 253:0 ext4 / {self.secure}"
        sysfs = self.secure.parent / "sysfs"
        uuid = sysfs / "253:0" / "dm" / "uuid"
        uuid.parent.mkdir(parents=True)
        self.enterContext(patch.object(bootstrap, "SYS_DEV_BLOCK", sysfs))
        for value in ("CRYPT-LUKS1-opaque", "CRYPT-LUKS2-opaque"):
            uuid.write_text(value + "\n")
            with patch.object(bootstrap, "metadata", side_effect=[root, "crypt", "71"]):
                self.assertEqual(bootstrap.secure_mount(self.db.parent), "71")
        for responses in ([root, "crypt", "72"], [root, "disk"], [""]):
            with self.subTest(responses=responses), patch.object(bootstrap, "metadata", side_effect=responses):
                with self.assertRaises(bootstrap.Refused):
                    bootstrap.secure_mount(self.db.parent)
        for value in ("CRYPT-PLAIN-opaque", "prefix-CRYPT-LUKS2-opaque"):
            uuid.write_text(value + "\n")
            with patch.object(bootstrap, "metadata", side_effect=[root, "crypt", "71"]):
                with self.assertRaisesRegex(bootstrap.Refused, "^secure_mount_mismatch$"):
                    bootstrap.secure_mount(self.db.parent)

    def test_existing_database_and_dangling_sidecar_each_refuse_seed(self):
        sidecar = self.db.with_name(self.db.name + "-wal")
        for path in (self.db, sidecar):
            path.symlink_to(self.db.parent / "absent")
            with self.assertRaisesRegex(bootstrap.Refused, "database_or_sidecar_exists"):
                bootstrap.require_fresh(self.db)
            path.unlink()

    def test_closed_and_unknown_windows_refuse(self):
        with patch.dict(sys.modules, postiz_backup_checks=postiz_backup_checks):
            for code, error in ((10, "shabbat_closed"), (1, "shabbat_unknown")):
                with self.subTest(code=code), patch.object(postiz_backup_checks, "guard", return_value=code):
                    with self.assertRaisesRegex(bootstrap.Refused, error):
                        bootstrap.check_window(self.secure)

    def test_read_only_status_requires_an_existing_file(self):
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(bootstrap.main(["status"]), 1)
        self.assertIn("status_failed=1", stderr.getvalue())
        self.assertEqual(list(self.db.parent.iterdir()), [])


@unittest.skipUnless(find_spec("pydantic") and find_spec("yaml"), "requires the project Python environment")
class SyntheticBootstrap(unittest.TestCase):
    def setUp(self):
        from content_factory import shadow_evidence

        self.evidence = shadow_evidence
        root = self.root = Path(self.enterContext(TemporaryDirectory()))
        secure = root / "secure"
        self.db = secure / "working" / "yourhelp.sqlite3"
        self.db.parent.mkdir(mode=0o700, parents=True)
        self.tenants = root / "tenants"
        self.config = self.tenants / "yourhelp" / "tenant.yaml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({
            "schema_version": 1, "slug": "yourhelp", "name": "Synthetic", "kind": "charity",
            "timezone": "UTC", "shabbat_locations": [{"name": "Fixture", "lat": 0, "lon": 0, "tz": "UTC"}],
            "languages": {"content": ["en"], "ops": "en", "contributors": ["en"]},
            "brand": {"logo": "fixture.png", "font": "Fixture", "subtitle_style": "Fixture"},
            "policy_file": "policy.md",
            "schedule": {"daily_caps": {"post": 4, "reel": 4, "story": 4},
                         "min_gap_minutes": 0, "hours": ["00:00", "24:00"]},
            "approval": {"mode": "auto"},
            "channels": [
                {"id": channel, "type": provider, "publisher": "dry", "external_id": "fixture",
                 "secret_ref": "FIXTURE_CHANNEL", "capabilities": ["post"], "active_publisher": "legacy_yourhelp"}
                for channel, provider in bootstrap.CHANNELS.items()
            ],
        }))
        self.config.with_name("policy.md").write_text("Synthetic policy\n")
        self.enterContext(patch.dict(os.environ, CF_DB=str(self.db), CF_TENANTS_ROOT=str(self.tenants)))
        self.enterContext(patch.object(bootstrap, "SECURE", secure))
        self.enterContext(patch.object(bootstrap, "TMPFS", root))
        self.mount = self.enterContext(patch.object(bootstrap, "secure_mount", return_value="71"))
        self.enterContext(patch.object(bootstrap, "metadata", return_value="tmpfs"))
        self.guard = self.enterContext(patch.object(bootstrap, "check_window"))
        self.capture = self.enterContext(patch.object(shadow_evidence, "capture_yourhelp",
                                                    side_effect=self.synthetic_capture))
        self.enterContext(patch.object(shadow_evidence, "_read_canonical",
                                       side_effect=AssertionError("live read")))
        self.enterContext(patch.object(shadow_evidence, "LEGACY_DIRECTORY", root / "synthetic-media"))

    def synthetic_capture(self, directory):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=1)).isoformat()
        future = (now + timedelta(days=1)).isoformat()
        plan = [{"id": name, "at": at, "kind": "post", "channels": ["tgcamp"],
                 "caption": "synthetic-caption", "urls": ["https://example.invalid/synthetic-media.jpg"]}
                for name, at in (("completed", old), ("upcoming", future))]
        journal = {"id": "completed", "ts": old, "result": {"tgcamp": {
            "message_id": 123, "url": "https://t.me/PrivateReceiptName/123", "name": "PrivateReceiptName"}}}
        files = dict(zip(self.evidence.SNAPSHOT_NAMES, (json.dumps(plan).encode(), b"{}",
                                                       (json.dumps(journal) + "\n").encode()), strict=True))
        return ORIGINAL_CAPTURE(directory, read_file=files.__getitem__)

    def invoke(self, command):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = bootstrap.main([command])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_fresh_database_is_restorable_and_repeat_leaves_it_untouched(self):
        self.assertEqual(self.invoke("seed"), (0, "channels=3 plan=1 history=1 imported=2\n", ""))
        with closing(sqlite3.connect(self.db)) as writer, writer:
            writer.execute("UPDATE delivery SET error='private-error-text'")
        before = self.db.stat().st_ino, self.db.read_bytes()
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertEqual(self.invoke("seed"), (1, "", "database_or_sidecar_exists=1\n"))
        self.capture.assert_called_once()
        code, output, error = self.invoke("status")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("  yourhelp-tgcamp pending public_receipt=0\n", output)
        self.assertIn("  yourhelp-tgcamp published public_receipt=1\n", output)
        for secret in ("PrivateReceiptName", "private-error-text", "external_ids", "message_id", "https://"):
            self.assertNotIn(secret, output)
        self.assertEqual((self.db.stat().st_ino, self.db.read_bytes()), before)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

        with (closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as source,
              closing(sqlite3.connect(":memory:")) as restored):
            source.backup(restored)
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(restored.execute("SELECT active_publisher FROM channel").fetchall(),
                             [("legacy_yourhelp",)] * 3)
            self.assertEqual(restored.execute("SELECT count(*) FROM slot").fetchone(), (2,))
            self.assertEqual(restored.execute("SELECT count(*) FROM delivery").fetchone(), (1,))

    def test_stage_swap_in_guard_refuses_before_sqlite_write(self):
        destination = self.root / "wrong-stage"
        destination.mkdir()
        original = self.root / "original-stage"

        def guard(*args, **kwargs):
            if self.guard.call_count == 2:
                stage, = self.db.parent.glob(".yourhelp-seed-*")
                stage.rename(original)
                stage.symlink_to(destination, target_is_directory=True)

        self.guard.side_effect = guard
        self.assertEqual(self.invoke("seed"), (1, "", "stage_directory_changed=1\n"))
        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual(list(original.iterdir()), [])
        stage_link, = self.db.parent.glob(".yourhelp-seed-*")
        self.assertEqual(stage_link.readlink(), destination)
        self.assertFalse(self.db.exists())

    def test_publish_uses_synced_inode_if_its_name_is_replaced(self):
        sync = os.fsync
        synced = []

        def swap_after_sync(fd):
            sync(fd)
            path = bootstrap.fd_path(fd).readlink()
            if path.name == "working.sqlite3":
                synced.append(os.fstat(fd).st_ino)
                path.rename(path.with_suffix(".original"))
                path.write_bytes(b"replacement")

        with patch.object(bootstrap.os, "fsync", side_effect=swap_after_sync):
            self.assertEqual(self.invoke("seed")[0], 0)
        self.assertEqual(synced, [self.db.stat().st_ino])
        self.assertEqual(self.invoke("status")[0], 0)

    def test_mount_id_change_at_publication_refuses_seed(self):
        self.mount.side_effect = ["71", "71", "71", "72"]
        self.assertEqual(self.invoke("seed"), (1, "", "secure_mount_changed=1\n"))
        self.assertEqual(list(self.db.parent.iterdir()), [])

    def test_existing_database_wins_link_race(self):
        link = os.link
        winner = self.root / "winner"
        winner.write_bytes(b"existing database")
        before = winner.stat().st_ino, winner.read_bytes()

        def publish_other_first(*args, **kwargs):
            winner.rename(self.db)
            return link(*args, **kwargs)

        with patch.object(bootstrap.os, "link", side_effect=publish_other_first):
            self.assertEqual(self.invoke("seed"), (1, "", "database_or_sidecar_exists=1\n"))
        self.assertEqual((self.db.stat().st_ino, self.db.read_bytes()), before)

    def test_directory_fsync_failure_rolls_back_only_own_inode(self):
        sync = os.fsync
        neighbor = self.db.parent / "other.sqlite3"
        neighbor.write_bytes(b"previous database")
        old_inode = neighbor.stat().st_ino
        foreign = self.root / "foreign"
        foreign.write_bytes(b"concurrent database")
        foreign_inode = foreign.stat().st_ino
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                def fail_after_link(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode) and self.db.exists():
                        if replaced:
                            foreign.replace(self.db)
                        raise OSError("directory sync failed")
                    sync(fd)

                with patch.object(bootstrap.os, "fsync", side_effect=fail_after_link):
                    self.assertEqual(self.invoke("seed"), (1, "", "publication_sync_failed=1\n"))
                if replaced:
                    self.assertEqual((self.db.stat().st_ino, self.db.read_bytes()),
                                     (foreign_inode, b"concurrent database"))
                else:
                    self.assertFalse(self.db.exists())
                self.assertEqual((neighbor.stat().st_ino, neighbor.read_bytes()), (old_inode, b"previous database"))

    def test_status_refuses_each_sidecar_on_its_own(self):
        self.assertEqual(self.invoke("seed")[0], 0)
        for suffix in bootstrap.SIDECARS:
            with self.subTest(suffix=suffix):
                sidecar = self.db.with_name(self.db.name + suffix)
                sidecar.symlink_to(self.root / "missing")
                self.assertEqual(self.invoke("status"), (1, "", "database_sidecars_exist=1\n"))
                self.assertTrue(sidecar.is_symlink())
                sidecar.unlink()

    def test_status_with_live_wal_leaves_all_bytes_and_inodes_unchanged(self):
        self.assertEqual(self.invoke("seed")[0], 0)
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("UPDATE slot SET caption='committed-in-wal'")
            writer.commit()
            paths = [self.db, *(self.db.with_name(self.db.name + suffix) for suffix in ("-wal", "-shm"))]
            before = {path: (path.stat().st_ino, path.read_bytes()) for path in paths}
            self.assertEqual(self.invoke("status"), (1, "", "database_sidecars_exist=1\n"))
            self.assertEqual({path: (path.stat().st_ino, path.read_bytes()) for path in paths}, before)
            self.assertEqual(set(self.db.parent.iterdir()), set(paths))
        checkpoint = self.db.read_bytes()
        self.assertEqual(checkpoint[18:20], b"\x02\x02")  # WAL format, with all pages checkpointed.
        self.assertEqual(self.invoke("status")[0], 0)
        self.assertEqual(self.db.read_bytes(), checkpoint)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_online_backup_reads_committed_wal_separately_from_status(self):
        self.assertEqual(self.invoke("seed")[0], 0)
        backup = self.root / "snapshot.sqlite3"
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE slot SET caption='committed-in-wal'")
            writer.commit()
            writer.execute("UPDATE slot SET caption='uncommitted'")
            with closing(sqlite3.connect(self.db.as_uri() + "?immutable=1", uri=True)) as base:
                self.assertEqual(base.execute("SELECT DISTINCT caption FROM slot").fetchall(),
                                 [("synthetic-caption",)])
            postiz_backup_checks.snapshot_sqlite(self.db, backup)
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as restored:
            self.assertEqual(restored.execute("SELECT DISTINCT caption FROM slot").fetchall(),
                             [("committed-in-wal",)])
            self.assertEqual(restored.execute("PRAGMA journal_mode").fetchone(), ("delete",))

    def test_unexpected_owner_refuses_before_capture(self):
        self.config.write_text(self.config.read_text().replace("legacy_yourhelp", "factory", 1))
        self.assertEqual(self.invoke("seed"), (1, "", "unexpected_tenant_channels=1\n"))
        self.capture.assert_not_called()
        self.assertEqual(list(self.db.parent.iterdir()), [])

    def test_wrong_capture_directory_refuses_publication(self):
        def wrong_source(directory):
            return replace(self.synthetic_capture(directory), media_root=str(directory.parent))

        self.capture.side_effect = wrong_source
        self.assertEqual(self.invoke("seed"), (1, "", "unexpected_capture_source=1\n"))
        self.assertEqual(list(self.db.parent.iterdir()), [])


if find_spec("pydantic") and find_spec("yaml"):
    from content_factory.shadow_evidence import capture_yourhelp as ORIGINAL_CAPTURE


if __name__ == "__main__":
    unittest.main()
