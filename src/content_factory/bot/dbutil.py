"""SQLite transactions, timestamp format, and the bot pump's process lock."""
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from pathlib import Path
import sqlite3

from ..storage import LockedError


@contextmanager
def pump_lock(db_path: Path) -> Iterator[None]:
    path = db_path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".bot-pump.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockedError(f"bot pump already running for database {path}") from exc
        yield  # closing the file releases the lock, including on startup or shutdown errors


@contextmanager
def immediate(db: sqlite3.Connection) -> Iterator[None]:
    """One atomic write: BEGIN IMMEDIATE .. COMMIT, rolled back on any error.

    Reentrant: inside an open transaction the outer caller owns the commit, so a function that is a whole write by
    itself can also be one step of a bigger one. Never call a `with store.db:` method of Store from inside, it commits.
    """
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    db.commit()


def stamp(at: datetime) -> str:
    """Fixed-width UTC text (microseconds always present), so `<`, `<=` and ORDER BY in SQL agree with time order."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_stamp(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)
