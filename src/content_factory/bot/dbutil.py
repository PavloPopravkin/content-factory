"""Two small helpers shared by the bot modules: atomic writes and one timestamp format."""
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3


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
