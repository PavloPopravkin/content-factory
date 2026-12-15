"""The single queue through which anything is said to a person (PLAN 7.1; automation-inventory CF-6, invariant I1).

Nothing else in the factory calls Telegram's send methods (tests/test_outbound_choke_point.py scans for it).
Contract, class GATE+HOLD:

* `enqueue()` only writes a row. Sending happens in `flush()`.
* Before EVERY external call the Shabbat gate is asked again with a fresh clock. Closed (or unreadable, which is
  the same) means the row becomes `held` with `not_before` = the end of the window, and nothing leaves.
* After the window the held rows of one chat that are plain text go out as ONE message, in arrival order.
  A row whose `expires_at` passed while it waited (a card, a callback answer) is never sent.
* The row is journaled as `sending` BEFORE the call. Telegram refusing it is `failed` (no effect, no resend); a
  timeout or reset is `unknown` and is never sent again blindly (MANIFEST). A 429 is a refusal with no effect, so
  the row goes back to `queued` after `retry_after`.
* A decision taken on an old copy of a row (hold it, expire it) only applies while the row is still `queued` or
  `held` in the database; a row another process already sent or journaled stays as it is.
* No text is cut: a long plain text is split into several rows when it is queued, a card longer than one message
  is refused.
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3

from ..models import new_id
from ..shabbat import Code, Verdict
from ..storage import Store
from .dbutil import immediate, parse_stamp, stamp
from .telegram_io import MAX_TEXT, Button, Rejected, TelegramIO

log = logging.getLogger(__name__)

MERGEABLE = ("reply", "summary", "alert")  # plain text, no buttons: these may be joined after a window
WAITING = ("queued", "held")               # the only states in which a row has not been claimed by any sender
Gate = Callable[[str, datetime], Verdict]  # (bot_id, at) -> may a message leave now?


@dataclass(frozen=True)
class OutboxRow:
    id: str
    bot_id: str
    chat_id: int
    dedupe_key: str
    kind: str
    text: str
    buttons: tuple[tuple[Button, ...], ...]
    callback_query_id: str | None
    state: str
    not_before: datetime | None
    expires_at: datetime | None
    tg_message_id: int | None
    error: str | None


@dataclass
class FlushReport:
    sent: int = 0          # Telegram calls that succeeded
    held: int = 0          # rows the window kept back
    expired: int = 0
    failed: int = 0
    unknown: int = 0
    merged: int = 0        # rows that left inside another row's message
    requeued: int = 0
    held_ids: list[str] = field(default_factory=list)


def split_text(text: str) -> list[str]:
    """Pieces of at most MAX_TEXT characters, cut at a line break or a space when there is one in the second half."""
    parts: list[str] = []
    while len(text) > MAX_TEXT:
        cut = max(text.rfind("\n", 0, MAX_TEXT), text.rfind(" ", 0, MAX_TEXT)) + 1
        cut = cut if cut > MAX_TEXT // 2 else MAX_TEXT
        parts.append(text[:cut])
        text = text[cut:]
    return [*parts, text]


def _row(r: sqlite3.Row) -> OutboxRow:
    buttons = tuple(tuple(Button(b["text"], b["data"]) for b in line) for line in json.loads(r["buttons"] or "[]"))
    return OutboxRow(r["id"], r["bot_id"], r["chat_id"], r["dedupe_key"], r["kind"], r["text"], buttons,
                     r["callback_query_id"], r["state"],
                     parse_stamp(r["not_before"]) if r["not_before"] else None,
                     parse_stamp(r["expires_at"]) if r["expires_at"] else None,
                     r["tg_message_id"], r["error"])


class Outbox:
    def __init__(self, store: Store, io: TelegramIO, gate: Gate,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.store, self.io, self.gate, self.clock = store, io, gate, clock

    # --- writing ---------------------------------------------------------------------------------------------

    def enqueue(self, *, bot_id: str, chat_id: int, kind: str, text: str, dedupe_key: str,
                buttons: Sequence[Sequence[Button]] = (), callback_query_id: str | None = None,
                expires_at: datetime | None = None) -> bool:
        """Queue a message. False when this dedupe_key was queued before (the first one stands, nothing changes).
        A plain text longer than one Telegram message becomes several rows (`key`, `key#1`, ...) in one transaction."""
        if kind in MERGEABLE:
            parts = split_text(text)
        elif len(text) > MAX_TEXT:
            raise ValueError(f"a {kind} of {len(text)} characters does not fit one Telegram message ({MAX_TEXT})")
        else:
            parts = [text]
        at = self.clock()
        state, not_before = "queued", None
        verdict = self._ask(bot_id, at)
        if not verdict.allowed:
            state, not_before = "held", verdict.resume_at
        payload = json.dumps([[{"text": b.text, "data": b.data} for b in line] for line in buttons]) if buttons else None
        with immediate(self.store.db):
            added = [self.store.db.execute(
                """INSERT INTO bot_outbox(id,bot_id,chat_id,dedupe_key,kind,text,buttons,callback_query_id,state,
                       not_before,expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(bot_id,dedupe_key) DO NOTHING""",
                (new_id(), bot_id, chat_id, dedupe_key if n == 0 else f"{dedupe_key}#{n}", kind, part, payload,
                 callback_query_id, state, stamp(not_before) if not_before else None,
                 stamp(expires_at) if expires_at else None, stamp(at), stamp(at))).rowcount
                for n, part in enumerate(parts)]
        return bool(added[0])

    def _ask(self, bot_id: str, at: datetime) -> Verdict:
        """The gate, with one more guarantee: a gate that raises is a closed gate."""
        try:
            return self.gate(bot_id, at)
        except Exception as exc:  # fail closed (PLAN 7.1: error = deny)
            log.error("outbox gate failed for bot %s: %s", bot_id, type(exc).__name__)
            return Verdict(False, Code.ERR_INTERNAL, f"gate raised {type(exc).__name__}")

    def _mark(self, ids: Sequence[str], state: str, at: datetime, *, message_id: int | None = None,
              error: str | None = None, only_from: Sequence[str] = ()) -> None:
        """`only_from`: change a row only while it is in one of these states (see the module docstring)."""
        guard = f" AND state IN ({','.join('?' * len(only_from))})" if only_from else ""
        with immediate(self.store.db):
            self.store.db.executemany(f"UPDATE bot_outbox SET state=?,tg_message_id=?,error=?,updated_at=? WHERE id=?{guard}",
                                      [(state, message_id, error, stamp(at), i, *only_from) for i in ids])

    def _claim(self, ids: Sequence[str], at: datetime) -> bool:
        """queued/held -> sending, all or none. False if another process took any of these rows first."""
        with immediate(self.store.db):
            for row_id in ids:
                taken = self.store.db.execute(
                    "UPDATE bot_outbox SET state='sending',error=NULL,updated_at=? WHERE id=? AND state IN ('queued','held')",
                    (stamp(at), row_id)).rowcount
                if not taken:
                    self.store.db.rollback()
                    return False
        return True

    def _defer(self, ids: Sequence[str], state: str, at: datetime, not_before: datetime | None,
               error: str | None = None, *, only_from: Sequence[str]) -> None:
        """held or queued again: same as _mark, plus the earliest moment the row may be tried."""
        guard = f" AND state IN ({','.join('?' * len(only_from))})"
        with immediate(self.store.db):
            self.store.db.executemany(f"UPDATE bot_outbox SET state=?,not_before=?,error=?,updated_at=? WHERE id=?{guard}",
                                      [(state, stamp(not_before) if not_before else None, error, stamp(at), i, *only_from)
                                       for i in ids])

    def expire(self, bot_id: str, dedupe_keys: Sequence[str]) -> int:
        """Withdraw messages that nobody should receive any more (a card whose question was answered). Only rows
        that have not left; one that was already sent stays as the journal says."""
        if not dedupe_keys:
            return 0
        with immediate(self.store.db):
            return self.store.db.execute(
                f"UPDATE bot_outbox SET state='expired',updated_at=? WHERE bot_id=? AND state IN ('queued','held') "
                f"AND dedupe_key IN ({','.join('?' * len(dedupe_keys))})",
                (stamp(self.clock()), bot_id, *dedupe_keys)).rowcount

    # --- reading ---------------------------------------------------------------------------------------------

    def rows(self, *states: str, bot_id: str | None = None) -> list[OutboxRow]:
        query, params = "SELECT * FROM bot_outbox WHERE 1=1", []
        if states:
            query += f" AND state IN ({','.join('?' * len(states))})"
            params += list(states)
        if bot_id:
            query, params = query + " AND bot_id=?", [*params, bot_id]
        return [_row(r) for r in self.store.db.execute(query + " ORDER BY rowid", params)]

    # --- sending ---------------------------------------------------------------------------------------------

    def recover(self) -> int:
        """After a crash a row left `sending` has an unknown outcome. It is not resent, only reported."""
        with immediate(self.store.db):
            n = self.store.db.execute(
                "UPDATE bot_outbox SET state='unknown',error='interrupted while sending',updated_at=? WHERE state='sending'",
                (stamp(self.clock()),)).rowcount
        if n:
            log.warning("outbox: %d message(s) were mid-send at restart, outcome unknown, not resent", n)
        return n

    def flush(self, report: FlushReport | None = None) -> FlushReport:
        if report is None:
            report = FlushReport()
        runs: dict[tuple[str, int], list[OutboxRow]] = {}  # open runs of mergeable rows, per chat

        def close(key: tuple[str, int]) -> None:
            for chunk in self._chunks(runs.pop(key, [])):
                self._deliver(chunk, report, lambda c=chunk: self.io.send_message(
                    c[0].bot_id, c[0].chat_id, "\n\n".join(r.text for r in c)))

        for row in self.rows("queued", "held"):
            now = self.clock()
            if row.expires_at and now >= row.expires_at:
                self._mark([row.id], "expired", now, error=row.error, only_from=WAITING)
                report.expired += 1
            elif row.not_before and now < row.not_before:
                continue  # a window end or a rate-limit pause that has not come yet: waiting, not a new decision
            elif row.kind in MERGEABLE:
                runs.setdefault((row.bot_id, row.chat_id), []).append(row)
            else:
                close((row.bot_id, row.chat_id))  # keep arrival order: text queued before a card leaves before it
                if row.kind == "callback_answer":
                    self._deliver([row], report, lambda r=row: self.io.answer_callback(
                        r.bot_id, r.callback_query_id or "", r.text))
                else:
                    self._deliver([row], report, lambda r=row: self.io.send_message(
                        r.bot_id, r.chat_id, r.text, r.buttons))
        for key in list(runs):
            close(key)
        return report

    def _chunks(self, rows: list[OutboxRow]) -> list[list[OutboxRow]]:
        chunks: list[list[OutboxRow]] = []
        size = 0
        for row in rows:
            if chunks and size + 2 + len(row.text) <= MAX_TEXT:
                chunks[-1].append(row)
                size += 2 + len(row.text)
            else:
                chunks.append([row])
                size = len(row.text)
        return chunks

    def _deliver(self, rows: list[OutboxRow], report: FlushReport, call: Callable[[], object]) -> None:
        """The choke point: the gate is asked here, right before the call, then the journal, then Telegram."""
        ids, now = [r.id for r in rows], self.clock()
        verdict = self._ask(rows[0].bot_id, now)
        if not verdict.allowed:
            self._defer(ids, "held", now, verdict.resume_at, error=verdict.code.value, only_from=WAITING)
            report.held += len(ids)
            report.held_ids += ids
            return
        if not self._claim(ids, now):  # written BEFORE the external call; and only one process can write it
            return
        try:
            result = call()
        except Rejected as exc:
            now = self.clock()
            if exc.retry_after is not None:  # rate limited: refused, nothing was sent, ask again later
                self._defer(ids, "queued", now, now + timedelta(seconds=exc.retry_after + 1), error=str(exc),
                            only_from=("sending",))
                report.requeued += len(ids)
            else:
                self._mark(ids, "failed", now, error=str(exc))
                report.failed += len(ids)
            return
        except Exception as exc:  # outcome unknown: never resend blindly
            self._mark(ids, "unknown", self.clock(), error=f"{type(exc).__name__}: {exc}"[:300])
            report.unknown += len(ids)
            return
        self._mark(ids, "sent", self.clock(), message_id=result if isinstance(result, int) else None)
        report.sent += 1
        report.merged += len(ids) - 1
