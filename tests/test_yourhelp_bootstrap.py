"""Offline checks for preparing the working YourHelp database. Every source here is synthetic."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import errno
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
import sys

import pytest
from typer.testing import CliRunner

from content_factory import cli, storage
from content_factory.shadow_evidence import LEGACY_DIRECTORY
from content_factory.storage import Store, existing_lock, lock_file

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
try:
    import postiz_backup_checks
    import yourhelp_bootstrap as bootstrap
finally:
    sys.path.pop(0)

COUNTS = {"slots": 5, "planned": 2, "history": 3, "receipts_public": 1, "receipts_sparse": 1, "receipts_unknown": 1,
          "skipped": 2, "migration": 19}


def write_plan(directory):
    now = datetime.now(timezone.utc)
    old, future = ((now + timedelta(days=days)).isoformat() for days in (-1, 1))

    def row(name, at, channels, **extra):
        return {"id": name, "at": at, "kind": "post", "channels": channels, "caption": "secret-caption",
                "urls": ["https://example.invalid/photo.jpg"], **extra}

    plan = [row("partly-sent", old, ["fb", "ig", "tgcamp"]), row("state-only", old, ["ig"]),
            row("uncertain", old, ["tgcamp"]), row("upcoming", future, ["fb", "ig", "tgcamp"]),
            row("upcoming-reel", future, ["tgcamp"], kind="reel", file="reels/new.mp4"),
            row("held", future, ["fb"], ask=True), row("overdue", old, ["fb"])]
    state = {"state-only": {"status": "posted", "ts": old},
             "uncertain": {"delivery": {"anchor": old, "channels": {
                 "tgcamp": {"status": "unknown", "ts": old, "progress": {}}}}}}
    journal = {"id": "partly-sent", "ts": old, "result": {"tgcamp": {
        "message_id": 123, "url": "https://t.me/SecretName/123"}}}
    for name, data in (("slots.json", plan), ("slots-state.json", state), ("posted.jsonl", journal)):
        (directory / name).write_text(json.dumps(data) + "\n")


class Site:
    """A synthetic volume with a private import, a private working directory and helpers to look at both."""

    def __init__(self, root, capsys):
        self.capsys = capsys
        self.secure = root / "secure"
        self.home, self.vault = self.secure / "working", self.secure / "import"
        for directory in (self.home, self.vault):
            directory.mkdir(parents=True)
            directory.chmod(0o700)
        self.db, self.source = self.home / "yourhelp.sqlite3", self.vault / "yourhelp.sqlite3"
        self.receipt = self.home / "yourhelp.sqlite3.receipt.json"
        self.lock = self.home / "yourhelp.sqlite3.lock"

    def run(self, *command):
        code = bootstrap.main(list(command))
        out, err = self.capsys.readouterr()
        assert "secret" not in (out + err).casefold()
        return code, (out + err).strip()

    def load(self, *options):
        """Import the copied plan into a new source database."""
        for entry in self.vault.iterdir():
            entry.unlink()
        result = CliRunner().invoke(cli.app, [
            "--tenants-root", str(ROOT / "tenants"), "import", "yourhelp", "--tenant", "yourhelp",
            "--source", str(self.plan / "slots.json"), "--db", str(self.source), "--apply", *options])
        assert result.exit_code == 0, result.output

    def prepare(self):
        return self.run("prepare", str(self.source))

    def check(self):
        return self.run("check")

    def names(self):
        return {entry.name for entry in self.home.iterdir()}


@pytest.fixture
def site(tmp_path, monkeypatch, capsys):
    site = Site(tmp_path, capsys)
    device = os.stat(tmp_path).st_dev
    device = f"{os.major(device)}:{os.minor(device)}"
    uuid = tmp_path / "sysfs" / device / "dm" / "uuid"
    uuid.parent.mkdir(parents=True)
    uuid.write_text("CRYPT-LUKS2-synthetic")
    answers = {"findmnt": f"{device} ext4 / {site.secure}", "lsblk": "crypt"}
    site.answers, site.uuid = answers, uuid
    monkeypatch.setattr(bootstrap, "SECURE", site.secure)
    monkeypatch.setattr(bootstrap, "SYS_DEV_BLOCK", tmp_path / "sysfs")
    monkeypatch.setattr(bootstrap, "metadata", lambda command, *_: answers[command])
    monkeypatch.setattr(postiz_backup_checks, "guard", lambda *_: 0)
    monkeypatch.setenv("CF_DB", str(site.db))
    monkeypatch.setenv("CF_TENANTS_ROOT", str(ROOT / "tenants"))

    site.plan = tmp_path / "plan"
    site.plan.mkdir()
    write_plan(site.plan)
    site.load("--media-root", str(LEGACY_DIRECTORY))
    return site


def rows(path, query):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return db.execute(query).fetchall()


def dump(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return list(db.iterdump())


def identity(path):
    return path.stat().st_ino, path.read_bytes()


def fail_sync(monkeypatch, when, before=lambda: None):
    """Raise EIO from the first fsync that `when(fd)` selects and from every later one."""
    sync = os.fsync
    failed = []

    def fsync(fd):
        if failed or when(fd):
            if not failed:
                before()
            failed.append(fd)
            raise OSError(errno.EIO, "secret device error")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return failed


def test_import_becomes_a_checked_working_database(site):
    source = identity(site.source)
    code, output = site.prepare()
    assert code == 0, output
    receipt = json.loads(site.receipt.read_text())
    assert {key: receipt[key] for key in COUNTS} == COUNTS
    assert (receipt["publisher"], receipt["owner"], receipt["completed_on_repeat"]) == ("dry", "legacy_yourhelp", False)
    assert (receipt["inode"], receipt["size"]) == (site.db.stat().st_ino, site.db.stat().st_size)
    assert "secret" not in site.receipt.read_text().casefold()

    assert dump(site.db) == dump(site.source)
    assert identity(site.source) == source and {p.name for p in site.vault.iterdir()} == {
        "yourhelp.sqlite3", "yourhelp.sqlite3.lock"}
    assert site.names() == {site.db.name, site.receipt.name, site.lock.name}
    assert {stat.S_IMODE(path.stat().st_mode) for path in site.home.iterdir()} == {0o600}
    assert rows(site.db, "SELECT DISTINCT active_publisher, json_extract(config,'$.publisher') FROM channel") == [
        ("legacy_yourhelp", "dry")]
    # The partly sent post keeps its one receipt and gains no sendable remainder.
    assert rows(site.db, """SELECT sc.channel_id, d.state, json_extract(d.external_ids,'$.message_id')
        FROM event_log e JOIN slot_channel sc USING (slot_id) LEFT JOIN delivery d USING (slot_id, channel_id)
        WHERE json_extract(e.details,'$.legacy_id')='partly-sent'""") == [("yourhelp-tgcamp", "published", 123)]

    prepared = identity(site.db), identity(site.receipt)
    assert site.check() == (0, output)
    assert site.prepare() == (0, output)
    assert (identity(site.db), identity(site.receipt)) == prepared


def test_prepared_file_is_ready_for_the_handoff_consumer(site):
    assert site.prepare()[0] == 0
    with existing_lock(lock_file(site.db)), Store(site.db, existing=True) as store:
        store.migrate()  # nothing is pending, otherwise this would need the held lock
        assert store.db.execute("SELECT count(*) FROM publisher_handoff_excluded").fetchone()[0] == 0
        assert store.active_publisher("yourhelp", "yourhelp-tgcamp") == "legacy_yourhelp"


def hold_live_wal(source, ready, done):
    """A separate process with one commit that stays in the WAL and one open transaction."""
    with Store(source) as writer:
        writer.db.execute("PRAGMA wal_autocheckpoint=0")
        with writer.db:
            writer.db.execute("""UPDATE delivery SET external_ids=json_set(external_ids,'$.message_id',456)
                WHERE state='published' AND external_ids<>'{}'""")
        writer.db.execute("UPDATE slot SET caption='uncommitted'")
        ready.set()
        done.wait(60)
        os._exit(0)  # like a crash: SQLite gets no chance to fold the WAL into the main file


@contextmanager
def live_wal(site):
    fork = multiprocessing.get_context("fork")
    ready, done = fork.Event(), fork.Event()
    writer = fork.Process(target=hold_live_wal, args=(site.source, ready, done))
    writer.start()
    try:
        assert ready.wait(60)
        yield writer
    finally:
        done.set()
        writer.join(60)


def test_commit_that_exists_only_in_the_live_wal_is_kept(site):
    with live_wal(site) as writer:
        query = "SELECT json_extract(external_ids,'$.message_id') FROM delivery WHERE external_ids<>'{}'"
        assert rows(site.source, query) == [(123,)]  # immutable mode reads the main file only
        wal = site.vault / (site.source.name + "-wal")
        before = identity(site.source), identity(wal)
        code, output = site.prepare()
        assert code == 0, output
        assert (identity(site.source), identity(wal)) == before
        assert writer.is_alive()
    assert rows(site.db, query) == [(456,)]
    assert rows(site.db, "SELECT count(*) FROM slot WHERE caption='uncommitted'") == [(0,)]
    assert site.names() == {site.db.name, site.receipt.name, site.lock.name}
    assert site.db.read_bytes()[18:20] == b"\1\1"
    assert site.check()[0] == 0


def test_source_wal_must_be_the_one_sqlite_reads(site, monkeypatch):
    """The path leads SQLite to the same main file in a directory without the WAL, then the extra name goes away."""
    connect, digest = sqlite3.connect, bootstrap.content_digest

    def redirect(path, **kwargs):
        if str(path).startswith("file:"):
            site.vault.rename(site.secure / "moved")
            site.vault.mkdir(0o700)
            site.source.hardlink_to(site.secure / "moved" / site.source.name)
        return connect(path, **kwargs)

    def read_then_unlink(db):
        result = digest(db)
        site.source.unlink(missing_ok=True)
        return result

    with live_wal(site):
        monkeypatch.setattr(sqlite3, "connect", redirect)
        monkeypatch.setattr(bootstrap, "content_digest", read_then_unlink)
        assert site.prepare() == (1, "state=refused reason=source_changed")
    assert not site.db.exists()


def test_source_that_gains_a_second_name_while_read_refuses(site, monkeypatch):
    digest, second = bootstrap.content_digest, site.vault / "second-name"

    def link_and_read(db):
        if not second.exists():
            second.hardlink_to(site.source)
        return digest(db)

    with live_wal(site):
        monkeypatch.setattr(bootstrap, "content_digest", link_and_read)
        assert site.prepare() == (1, "state=refused reason=source_changed")
    assert not site.db.exists()


def test_planned_media_must_be_in_the_legacy_directory(site):
    query = "SELECT json_extract(data,'$.source') FROM asset WHERE json_extract(data,'$.source') LIKE '%.mp4'"
    site.load()  # the relative reel resolves against the copied plan
    assert rows(site.source, query) == [(str(site.plan / "reels/new.mp4"),)]
    assert site.prepare() == (1, "state=refused reason=planned_media_outside_legacy")
    assert not site.db.exists()
    site.load("--media-root", str(LEGACY_DIRECTORY))
    code, output = site.prepare()
    assert code == 0, output
    assert rows(site.db, query) == [(f"{LEGACY_DIRECTORY}/reels/new.mp4",)]


def test_planned_slot_that_came_due_after_the_import_refuses(site, monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, "datetime", Later)
        assert site.prepare() == (1, "state=refused reason=planned_slot_due_since_import")
    assert not site.db.exists()
    assert site.prepare()[0] == 0


def test_repeat_confirms_the_published_file_after_a_planned_slot_came_due(site, monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with monkeypatch.context() as patch:
        fail_sync(patch, lambda fd: site.db.exists())
        assert site.prepare() == (3, "state=unconfirmed reason=OSError")
    published = identity(site.db)
    monkeypatch.setattr(bootstrap, "datetime", Later)
    code, output = site.prepare()
    assert code == 0, output
    assert identity(site.db) == published and json.loads(site.receipt.read_text())["completed_on_repeat"] is True


def test_planned_slot_overdue_before_the_import_is_accepted(site):
    edit_source(site, """UPDATE slot SET at='2026-01-01T10:00:00+00:00' WHERE id=(
        SELECT slot_id FROM event_log WHERE json_extract(details,'$.legacy_id')='upcoming')""")
    code, output = site.prepare()
    assert code == 0, output


def test_staging_never_has_a_name_or_a_path_for_sqlite(site, monkeypatch):
    names, opened = [], []
    connect, link, sync = sqlite3.connect, os.link, os.fsync
    monkeypatch.setattr(sqlite3, "connect", lambda path, **kw: opened.append(str(path)) or connect(path, **kw))
    monkeypatch.setattr(os, "fsync", lambda fd: names.append(site.names()) or sync(fd))
    monkeypatch.setattr(os, "link", lambda *a, **kw: names.append(site.names()) or link(*a, **kw))
    assert site.prepare()[0] == 0
    assert names[0] == names[1] == names[2] == {site.lock.name}  # file sync, directory sync, publication
    assert set(opened) == {":memory:", site.source.as_uri() + "?mode=ro&immutable=1"}


@pytest.mark.parametrize("swap", ["bytes", "name"])
def test_replacement_at_publication_gets_no_receipt(site, monkeypatch, swap):
    link = os.link

    def replace(source, name, **kwargs):
        if swap == "bytes":
            with open(source, "r+b") as staged:
                staged.write(b"replaced")
        link(source, name, **kwargs)
        if swap == "name":
            site.db.rename(site.home / "moved")
            site.db.write_bytes(b"foreign")

    monkeypatch.setattr(os, "link", replace)
    reason = {"bytes": "published_file_changed", "name": "published_name_changed"}[swap]
    assert site.prepare() == (3, f"state=unconfirmed reason={reason}")
    assert not site.receipt.exists()
    assert site.db.read_bytes().startswith({"bytes": b"replaced", "name": b"foreign"}[swap])
    assert site.check() == (3, "state=unconfirmed reason=no_receipt")


@pytest.mark.parametrize("suffix", bootstrap.SIDECARS)
def test_target_sidecar_refuses_before_publication(site, suffix):
    sidecar = site.home / (site.db.name + suffix)
    sidecar.symlink_to("missing")
    assert site.prepare() == (1, "state=refused reason=database_sidecars_exist")
    assert sidecar.is_symlink() and site.names() == {site.lock.name, sidecar.name}
    assert site.check() == (4, "state=absent reason=no_database")


@pytest.mark.parametrize("suffix", bootstrap.SIDECARS)
def test_target_sidecar_during_publication_is_unconfirmed_until_a_clean_repeat(site, monkeypatch, suffix):
    link = os.link
    sidecar = site.home / (site.db.name + suffix)

    def plant(*args, **kwargs):
        sidecar.write_bytes(b"foreign")
        link(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", plant)
        assert site.prepare() == (3, "state=unconfirmed reason=database_sidecars_exist")
    published = identity(site.db)
    assert site.prepare() == (3, "state=unconfirmed reason=database_sidecars_exist")
    assert sidecar.read_bytes() == b"foreign" and not site.receipt.exists()
    sidecar.unlink()
    assert site.prepare()[0] == 0
    assert identity(site.db) == published and json.loads(site.receipt.read_text())["completed_on_repeat"] is True


def test_installer_that_ignores_the_lock_wins_the_race(site, monkeypatch):
    link = os.link

    def other_first(*args, **kwargs):
        site.db.write_bytes(b"other installer")
        link(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", other_first)
        assert site.prepare() == (3, "state=unconfirmed reason=name_already_exists")
    winner = identity(site.db)
    assert winner[1] == b"other installer" and not site.receipt.exists()
    assert site.check() == (3, "state=unconfirmed reason=no_receipt")
    assert site.prepare()[0] == 3
    assert identity(site.db) == winner


def test_parallel_installers_publish_once(site):
    fork = multiprocessing.get_context("fork")
    barrier = fork.Barrier(4)

    def install():
        barrier.wait()
        os._exit(bootstrap.main(["prepare", str(site.source)]))

    installers = [fork.Process(target=install) for _ in range(4)]
    for installer in installers:
        installer.start()
    for installer in installers:
        installer.join(60)
    codes = [installer.exitcode for installer in installers]
    assert 0 in codes and set(codes) <= {0, 1, 3}  # a loser reports 3 once the winner's name exists
    assert site.names() == {site.db.name, site.receipt.name, site.lock.name}
    assert site.check()[0] == 0


def test_busy_or_replaced_lock_refuses(site, monkeypatch):
    site.lock.touch(0o600)
    with existing_lock(site.lock):
        assert site.prepare() == (1, "state=refused reason=lock_busy")
    monkeypatch.setattr(bootstrap, "inspect", lambda image, check=bootstrap.inspect, **kwargs: (
        site.lock.unlink(), site.lock.touch(), check(image, **kwargs))[-1])
    assert site.prepare() == (1, "state=refused reason=lock_changed")
    assert site.names() == {site.lock.name}


def test_file_sync_error_publishes_nothing_and_can_be_repeated(site, monkeypatch):
    with monkeypatch.context() as patch:
        failed = fail_sync(patch, lambda fd: stat.S_ISREG(os.fstat(fd).st_mode))
        assert site.prepare() == (1, "state=refused reason=OSError")
        assert failed
    assert site.names() == {site.lock.name}
    assert site.check() == (4, "state=absent reason=no_database")
    assert site.prepare()[0] == 0


@pytest.mark.parametrize("foreign", [False, True])
def test_directory_sync_error_after_publication_never_removes_the_name(site, monkeypatch, foreign):
    def take_name():
        if foreign:
            other = site.secure / "other"
            other.write_bytes(b"another process")
            other.replace(site.db)

    with monkeypatch.context() as patch:
        failed = fail_sync(patch, lambda fd: site.db.exists(), take_name)
        assert site.prepare() == (3, "state=unconfirmed reason=OSError")
        assert failed
    published = identity(site.db)
    assert not site.receipt.exists()
    assert (published[1] == b"another process") is foreign
    assert site.check() == (3, "state=unconfirmed reason=no_receipt")

    code, _ = site.prepare()
    assert code == (3 if foreign else 0)
    assert identity(site.db) == published and site.receipt.exists() is not foreign


def test_receipt_sync_error_is_unconfirmed_until_the_directory_syncs(site, monkeypatch):
    with monkeypatch.context() as patch:
        assert not fail_sync(patch, lambda fd: site.receipt.exists())
        assert site.prepare() == (3, "state=unconfirmed reason=OSError")
        assert site.check() == (3, "state=unconfirmed reason=OSError")
    before = identity(site.db), identity(site.receipt)
    assert site.check()[0] == site.prepare()[0] == 0
    assert (identity(site.db), identity(site.receipt)) == before


def test_unclear_link_result_is_reported_by_our_inode(site, monkeypatch):
    link = os.link

    def lost_answer(*args, **kwargs):
        link(*args, **kwargs)
        raise OSError(errno.EIO, "lost")

    def refused(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", refused)
        assert site.prepare() == (1, "state=refused reason=link_failed_OSError")
        assert not site.db.exists()
        patch.setattr(os, "link", lost_answer)
        assert site.prepare() == (3, "state=unconfirmed reason=link_result_unclear")
    assert site.db.exists()
    assert site.prepare()[0] == 0


def test_moved_working_directory_is_unconfirmed(site, monkeypatch):
    link = os.link

    def move(*args, **kwargs):
        link(*args, **kwargs)
        site.home.rename(site.secure / "moved")
        site.home.mkdir(0o700)

    monkeypatch.setattr(os, "link", move)
    assert site.prepare() == (3, "state=unconfirmed reason=directory_changed")
    assert site.names() == set()


def test_consumer_opens_only_after_the_receipt(site, monkeypatch):
    with monkeypatch.context() as patch:
        fail_sync(patch, lambda fd: site.db.exists())
        assert site.prepare()[0] == 3
    opened = []

    class Consumer(Store):
        def __init__(self, path, **kwargs):
            assert site.receipt.exists()
            opened.append(kwargs)
            super().__init__(path, **kwargs)

    monkeypatch.setattr(storage, "Store", Consumer)
    assert site.check()[0] == 3 and not opened
    assert site.prepare()[0] == 0 and not opened
    assert site.check()[0] == 0 and opened == [{"read_only": True}]


@pytest.mark.parametrize("receipt", ["confirmed", "missing", "damaged"])
def test_every_refusal_with_an_existing_database_is_unconfirmed(site, monkeypatch, receipt):
    assert site.prepare()[0] == 0
    original = site.receipt.read_bytes()
    if receipt == "missing":
        site.receipt.unlink()
    elif receipt == "damaged":
        site.receipt.write_bytes(b"{")
        assert site.prepare() == site.check() == (3, "state=unconfirmed reason=JSONDecodeError")
    published = identity(site.db)

    with existing_lock(site.lock):
        assert site.prepare() == (3, "state=unconfirmed reason=lock_busy")
    site.home.chmod(0o750)
    assert site.prepare() == site.check() == (3, "state=unconfirmed reason=nonprivate_directory")
    site.home.chmod(0o700)
    with monkeypatch.context() as patch:
        patch.setitem(site.answers, "lsblk", "disk")
        assert site.prepare() == site.check() == (3, "state=unconfirmed reason=secure_mount_mismatch")
    with monkeypatch.context() as patch:
        patch.setattr(postiz_backup_checks, "guard", lambda *_: 10)
        assert site.prepare() == (3, "state=unconfirmed reason=shabbat_closed")
    assert site.run("prepare", "relative.sqlite3") == (3, "state=unconfirmed reason=invalid_path")

    assert identity(site.db) == published
    if receipt == "damaged":
        site.receipt.write_bytes(original)
    assert site.prepare()[0] == site.check()[0] == 0
    assert identity(site.db) == published


def test_check_proves_that_the_consumer_opened_the_confirmed_file(site, monkeypatch):
    assert site.prepare()[0] == 0
    connect = sqlite3.connect

    def swap_and_return(path, **kwargs):
        if not str(path).startswith("file:"):
            return connect(path, **kwargs)
        aside = site.home / "aside"
        site.db.rename(aside)
        site.db.write_bytes(aside.read_bytes())
        try:
            return connect(path, **kwargs)
        finally:
            aside.replace(site.db)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", swap_and_return)
        assert site.check() == (3, "state=unconfirmed reason=file_changed")
    assert site.check()[0] == 0


def test_receipt_covers_only_the_prepared_bytes(site):
    assert site.prepare()[0] == 0
    content = site.db.read_bytes()
    with closing(sqlite3.connect(site.db)) as consumer, consumer:
        consumer.execute("UPDATE slot SET caption='edited'")
    used = identity(site.db)
    for run in (site.check, site.prepare):
        assert run() == (3, "state=unconfirmed reason=database_changed_since_receipt")
    assert identity(site.db) == used
    site.db.rename(site.home / "moved")
    assert site.check() == site.prepare() == (1, "state=refused reason=receipt_without_database")
    site.db.write_bytes(content)
    site.db.chmod(0o600)
    assert site.check() == (3, "state=unconfirmed reason=receipt_for_another_database")


def edit_source(site, *statements):
    with closing(sqlite3.connect(site.source)) as db, db:
        for statement in statements:
            db.execute(statement)


@pytest.mark.parametrize("statement, reason", [
    ("UPDATE channel SET active_publisher='factory' WHERE id='yourhelp-tgcamp'", "unexpected_channels"),
    ("UPDATE channel SET config=json_set(config,'$.publisher','telegram') WHERE id='yourhelp-tgcamp'",
     "unexpected_channels"),
    ("UPDATE slot SET cancelled=1", "slot_changed_after_import"),
    ("UPDATE delivery SET state='failed' WHERE state='unknown'", "unexpected_delivery_state"),
    ("UPDATE delivery SET delivery_key='sent-by-factory' WHERE state='unknown'", "delivery_outside_import"),
    ("DELETE FROM event_log WHERE event='legacy_import_run'", "not_one_fresh_import"),
    ("DELETE FROM event_log WHERE event='legacy_slot_imported'", "slot_without_import_record"),
    ("DELETE FROM slot_channel WHERE channel_id='yourhelp-ig'", "foreign_key_check_failed"),
    ("DELETE FROM schema_migrations WHERE version=19", "migrations_differ"),
    ("DROP TABLE publisher_handoff_excluded", "schema_differs"),
    ("""INSERT INTO slot_channel SELECT tenant_slug, slot_id, 'yourhelp-fb' FROM delivery WHERE state='unknown'""",
     "history_has_pending_channel"),
    ("""INSERT INTO publisher_handoff_excluded VALUES('yourhelp','any','yourhelp-tgcamp')""", "publisher_activity"),
    ("""INSERT INTO event_log VALUES('x','yourhelp',NULL,NULL,'2026-12-23','shadow_yourhelp_capture_v2','{}')""",
     "shadow_import"),
])
def test_source_must_be_one_untouched_import(site, statement, reason):
    edit_source(site, statement)
    before = identity(site.source)
    assert site.prepare() == (1, f"state=refused reason={reason}")
    assert not site.db.exists() and identity(site.source) == before


def test_damaged_source_refuses(site):
    data = bytearray(site.source.read_bytes())
    data[4096 * 3:4096 * 6] = b"\xff" * (4096 * 3)
    site.source.write_bytes(data)
    code, output = site.prepare()
    assert code == 1 and output.startswith("state=refused reason=")
    assert site.names() == {site.lock.name}


def test_source_name_replaced_before_sqlite_opens_it(site, monkeypatch):
    connect = sqlite3.connect

    def swap(path, **kwargs):
        if str(path).startswith("file:"):
            site.source.rename(site.vault / "original")
            site.source.write_bytes((site.vault / "original").read_bytes())
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", swap)
    assert site.prepare() == (1, "state=refused reason=source_changed")
    assert not site.db.exists()


@pytest.mark.parametrize("suffix", bootstrap.SIDECARS)
def test_incomplete_source_sidecars_refuse(site, suffix):
    sidecar = site.vault / (site.source.name + suffix)
    sidecar.write_bytes(b"")
    assert site.prepare() == (1, "state=refused reason=source_sidecars_incomplete")
    assert sidecar.exists() and not site.db.exists()


def test_private_directories_and_files_are_required(site, monkeypatch):
    for directory in (site.home, site.vault):
        directory.chmod(0o750)
        assert site.prepare() == (1, "state=refused reason=nonprivate_directory")
        directory.chmod(0o700)
    hardlink = site.vault / "second-name"
    hardlink.hardlink_to(site.source)
    assert site.prepare() == (1, "state=refused reason=unsafe_file")
    hardlink.unlink()
    assert site.run("prepare", str(site.home / "import.sqlite3")) == (
        1, "state=refused reason=source_needs_its_own_directory_on_the_volume")
    for path in ("relative.sqlite3", f"{site.home}/../working/db", str(site.secure / "db"), "/outside/dir/db",
                 str(site.home / "x-wal")):
        monkeypatch.setenv("CF_DB", path)
        assert site.check() == (1, "state=refused reason=invalid_path")
    monkeypatch.setenv("CF_DB", str(site.secure / "shadow" / "db"))
    assert site.check() == (1, "state=refused reason=invalid_working_path")
    assert not site.db.exists()


def test_volume_must_be_the_mounted_luks_device(site):
    good = dict(site.answers)
    mount = good["findmnt"]
    for change in ({"findmnt": ""}, {"findmnt": "1:1" + mount[mount.index(" "):]},
                   {"findmnt": mount.replace("ext4", "nfs4")}, {"lsblk": "disk"}):
        site.answers.update(good | change)
        assert site.prepare() == (1, "state=refused reason=secure_mount_mismatch")
    site.answers.update(good)
    site.uuid.write_text("CRYPT-PLAIN-synthetic")
    assert site.prepare() == (1, "state=refused reason=secure_mount_mismatch")
    assert site.names() == set()


@pytest.mark.parametrize("verdict, reason", [(10, "shabbat_closed"), (1, "shabbat_unknown")])
def test_closed_or_unknown_window_refuses(site, monkeypatch, verdict, reason):
    monkeypatch.setattr(postiz_backup_checks, "guard", lambda *_: verdict)
    assert site.prepare() == (1, f"state=refused reason={reason}")
    assert site.names() == set()
