"""Sessions, batches and the tenant choice (PLAN section 5 general rules, T2.1).

The session key is (bot_id, tg_user_id). A person who belongs to several tenants of one bot is asked once PER BATCH
which tenant the files are for; the answer lasts until `SILENCE` passes without a new item, never forever.
Everything is in SQLite, so a restart loses nothing. Time comes from the caller (the arrival time of an item),
never from a timer, so a replay after a restart or after Shabbat decides exactly as the live run would have.

Batch states: choosing (tenant not chosen yet) -> collecting -> ready (handed to the curator) | abandoned.
"""
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from enum import StrEnum
import secrets
import sqlite3
from typing import Literal

from pydantic import AwareDatetime

from ..models import Member, Model, new_id
from ..storage import Store
from .dbutil import immediate, parse_stamp, stamp

SILENCE = timedelta(minutes=45)       # a batch closes after this long without a new item (PLAN 5)
ALBUM_GRACE = timedelta(seconds=60)   # a batch someone walked away from still takes late parts of its albums
ACK_QUIET = timedelta(seconds=10)     # one acknowledgement per burst, not one per album part

Deadline = Callable[[str, datetime], datetime]  # (bot_id, arrival time) -> when the silence ends, Shabbat shifted


class BatchState(StrEnum):
    CHOOSING = "choosing"
    COLLECTING = "collecting"
    READY = "ready"
    ABANDONED = "abandoned"


OPEN = (BatchState.CHOOSING, BatchState.COLLECTING)


class Batch(Model):
    batch_id: str
    bot_id: str
    tg_user_id: int
    tenant_slug: str | None
    member_id: str | None
    state: BatchState
    opened_at: AwareDatetime
    last_at: AwareDatetime
    expires_at: AwareDatetime
    closed_at: AwareDatetime | None = None
    claimed_at: AwareDatetime | None = None  # set by the curator; a claimed batch is never reopened
    acked_media: int = 0
    acked_text: int = 0
    acked_voice: int = 0
    finish_requested: bool = False


class BotSession(Model):
    bot_id: str
    tg_user_id: int
    tg_chat_id: int
    batch_id: str | None
    updated_at: AwareDatetime


class Choice(Model):
    nonce: str
    tenant_slug: str
    expires_at: AwareDatetime


class Redeemed(Model):
    """Outcome of a tap on a tenant button. Only `chosen` changes anything."""
    outcome: Literal["chosen", "already", "expired", "unknown"]
    batch: Batch | None = None
    member: Member | None = None


def _batch(r: sqlite3.Row) -> Batch:
    data = {key: r[key] for key in r.keys() if key in Batch.model_fields}
    for key in ("opened_at", "last_at", "expires_at", "closed_at", "claimed_at"):
        data[key] = parse_stamp(data[key]) if data[key] else None
    return Batch.model_validate(data)


class Sessions:
    def __init__(self, store: Store, deadline: Deadline, on_close: Callable[[Batch], None] | None = None) -> None:
        self.db = store.db
        self.deadline = deadline
        self.on_close = on_close

    # --- reading ---------------------------------------------------------------------------------------------

    def batch(self, batch_id: str) -> Batch:
        row = self.db.execute("SELECT * FROM bot_batch WHERE batch_id=?", (batch_id,)).fetchone()
        if row is None:
            raise ValueError(f"batch {batch_id} not found")
        return _batch(row)

    def session(self, bot_id: str, tg_user_id: int) -> BotSession | None:
        row = self.db.execute("SELECT * FROM bot_session WHERE bot_id=? AND tg_user_id=?", (bot_id, tg_user_id)).fetchone()
        if row is None:
            return None
        return BotSession.model_validate({**dict(row), "updated_at": parse_stamp(row["updated_at"])})

    def current(self, bot_id: str, tg_user_id: int) -> Batch | None:
        """The open batch that takes this person's next item, if any."""
        session = self.session(bot_id, tg_user_id)
        if session is None or session.batch_id is None:
            return None
        batch = self.batch(session.batch_id)
        return batch if batch.state in OPEN else None

    def state(self, bot_id: str, tg_user_id: int) -> Literal["idle", "choosing", "collecting"]:
        batch = self.current(bot_id, tg_user_id)
        return "idle" if batch is None else batch.state.value  # type: ignore[return-value]

    def batch_of_group(self, bot_id: str, tg_user_id: int, group_id: str) -> Batch | None:
        """The batch that took the first part of this album. Later parts follow it, wherever the person is now."""
        row = self.db.execute("""SELECT u.batch_id FROM ingress_update u JOIN bot_batch b ON b.batch_id=u.batch_id
            WHERE u.bot_id=? AND u.tg_user_id=? AND u.media_group_id=?
            AND NOT (b.state='ready' AND b.finish_requested=1) ORDER BY u.update_id LIMIT 1""",
                              (bot_id, tg_user_id, group_id)).fetchone()
        return self.batch(row[0]) if row else None

    def counts(self, batch_id: str, *, saved_voice_only: bool = False) -> dict[str, int]:
        # With transcription enabled the bot can confirm a voice note only after it becomes an Asset.
        found = dict(self.db.execute("""SELECT kind,COUNT(*) FROM ingress_update WHERE batch_id=?
            AND (kind<>'voice' OR (media_error IS NULL AND (NOT ? OR asset_id IS NOT NULL))) GROUP BY kind""",
                                     (batch_id, saved_voice_only)).fetchall())
        return {kind: int(found.get(kind, 0)) for kind in ("media", "text", "voice")}

    # --- writing batches -------------------------------------------------------------------------------------

    def touch_chat(self, bot_id: str, tg_user_id: int, chat_id: int, at: datetime) -> None:
        with immediate(self.db):
            self.db.execute("""INSERT INTO bot_session(bot_id,tg_user_id,tg_chat_id,batch_id,updated_at) VALUES(?,?,?,NULL,?)
                ON CONFLICT(bot_id,tg_user_id) DO UPDATE SET tg_chat_id=excluded.tg_chat_id,updated_at=excluded.updated_at""",
                            (bot_id, tg_user_id, chat_id, stamp(at)))

    def open_batch(self, bot_id: str, tg_user_id: int, chat_id: int, eligible: Sequence[Member], at: datetime) -> Batch:
        """New batch, and the session's current one. One eligible tenant needs no question; several do."""
        if not eligible:
            raise ValueError("a batch needs at least one tenant the person may send to")
        only = eligible[0] if len(eligible) == 1 else None
        batch_id = new_id()
        with immediate(self.db):
            self.db.execute("""INSERT INTO bot_batch(batch_id,bot_id,tg_user_id,tenant_slug,member_id,state,opened_at,
                    last_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                            (batch_id, bot_id, tg_user_id, only.tenant_slug if only else None, only.id if only else None,
                             (BatchState.COLLECTING if only else BatchState.CHOOSING).value,
                             stamp(at), stamp(at), stamp(self.deadline(bot_id, at))))
            self.db.execute("""INSERT INTO bot_session(bot_id,tg_user_id,tg_chat_id,batch_id,updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(bot_id,tg_user_id) DO UPDATE SET tg_chat_id=excluded.tg_chat_id,
                    batch_id=excluded.batch_id,updated_at=excluded.updated_at""",
                            (bot_id, tg_user_id, chat_id, batch_id, stamp(at)))
        return self.batch(batch_id)

    def slide(self, batch: Batch, at: datetime, *, current: bool) -> Batch:
        """An item arrived: the silence timer restarts. A batch the person left (an album part that came late)
        is only kept alive for `ALBUM_GRACE`, so a tenant switch does not hold the old batch open for 45 minutes."""
        until = self.deadline(batch.bot_id, at) if current else at + ALBUM_GRACE
        with immediate(self.db):
            self.db.execute("""UPDATE bot_batch SET last_at=MAX(last_at,?),
                expires_at=CASE WHEN state='collecting' AND finish_requested=1 THEN expires_at
                    ELSE MAX(expires_at,?) END WHERE batch_id=?""",
                            (stamp(at), stamp(until), batch.batch_id))
        return self.batch(batch.batch_id)

    def reopen(self, batch: Batch, at: datetime) -> Batch | None:
        """A late album part can reopen a batch closed by silence while the curator has not taken it."""
        with immediate(self.db):
            changed = self.db.execute("""UPDATE bot_batch SET state='collecting',closed_at=NULL,
                expires_at=MAX(expires_at,?)
                WHERE batch_id=? AND state='ready' AND claimed_at IS NULL AND finish_requested=0""",
                                      (stamp(at + ALBUM_GRACE), batch.batch_id)).rowcount
        return self.batch(batch.batch_id) if changed else None

    def request_close(self, batch: Batch, at: datetime | None) -> None:
        """Close in the pump, after tenant selection if the sender still has to choose."""
        self.db.execute("""UPDATE bot_batch SET finish_requested=1,
            expires_at=CASE WHEN state='collecting' THEN MIN(expires_at,COALESCE(?,expires_at)) ELSE expires_at END
            WHERE batch_id=? AND state IN ('choosing','collecting')""", (stamp(at) if at else None, batch.batch_id))

    def close(self, batch: Batch, at: datetime) -> Batch:
        """Collection ended. Files with a tenant go to the curator; a question nobody answered is abandoned (the files
        stay recorded with no tenant, visible to the admin)."""
        with immediate(self.db):
            # A rejected voice may still have a usable caption, even though we cannot acknowledge the audio.
            items = self.db.execute("SELECT 1 FROM ingress_update WHERE batch_id=? LIMIT 1", (batch.batch_id,)).fetchone()
            state = BatchState.READY if batch.state == BatchState.COLLECTING and items else BatchState.ABANDONED
            changed = self.db.execute(
                "UPDATE bot_batch SET state=?,closed_at=? WHERE batch_id=? AND state IN ('choosing','collecting')",
                (state.value, stamp(at), batch.batch_id)).rowcount
            self.db.execute("UPDATE bot_session SET batch_id=NULL WHERE batch_id=?", (batch.batch_id,))
            closed = self.batch(batch.batch_id)
            if changed and self.on_close is not None:
                self.on_close(closed)
        return closed

    def close_expired(self, bot_id: str, at: datetime) -> list[Batch]:
        ids = [r[0] for r in self.db.execute("""SELECT batch_id FROM bot_batch WHERE bot_id=?
            AND state IN ('choosing','collecting')
            AND (expires_at<=? OR (state='collecting' AND finish_requested=1))""",
            (bot_id, stamp(at)))]
        return [self.close(self.batch(i), at) for i in ids]

    def restart_choice(self, bot_id: str, tg_user_id: int, chat_id: int, eligible: Sequence[Member], at: datetime) -> Batch:
        """/tenant: ask again. Files still waiting for an answer keep waiting in the same batch. A batch that already
        has its tenant is left to finish (only its late album parts), and the next item starts a fresh question."""
        if len(eligible) < 2:
            raise ValueError("restart_choice needs a person with several tenants")
        with immediate(self.db):
            current = self.current(bot_id, tg_user_id)
            if current is not None and current.state == BatchState.CHOOSING and at < current.expires_at:
                return current
            if current is not None:
                self.db.execute("UPDATE bot_batch SET expires_at=MIN(expires_at,?) WHERE batch_id=?",
                                (stamp(at + ALBUM_GRACE), current.batch_id))
            return self.open_batch(bot_id, tg_user_id, chat_id, eligible, at)

    # --- tenant choice ---------------------------------------------------------------------------------------

    def issue_choices(self, batch: Batch, eligible: Sequence[Member]) -> list[Choice]:
        """One button per tenant, valid until the batch itself would expire."""
        choices = [Choice(nonce=secrets.token_urlsafe(9), tenant_slug=m.tenant_slug, expires_at=batch.expires_at)
                   for m in eligible]
        with immediate(self.db):
            self.db.executemany("""INSERT INTO bot_choice(nonce,bot_id,tg_user_id,batch_id,tenant_slug,expires_at)
                VALUES(?,?,?,?,?,?)""", [(c.nonce, batch.bot_id, batch.tg_user_id, batch.batch_id, c.tenant_slug,
                                         stamp(c.expires_at)) for c in choices])
        return choices

    def card_keys(self, batch_id: str) -> list[str]:
        """Outbox dedupe keys of every tenant card ever asked for this batch (see Gateway._ask_tenant)."""
        return [f"choose:{r[0]}" for r in self.db.execute("SELECT nonce FROM bot_choice WHERE batch_id=?", (batch_id,))]

    def live_choices(self, batch: Batch, at: datetime) -> int:
        return self.db.execute("SELECT COUNT(*) FROM bot_choice WHERE batch_id=? AND consumed_at IS NULL AND expires_at>?",
                               (batch.batch_id, stamp(at))).fetchone()[0]

    def redeem(self, bot_id: str, nonce: str, tg_user_id: int, at: datetime, eligible: Mapping[str, Member], *,
               finish_at: datetime | None = None) -> Redeemed:
        """A tap on a tenant button. Works once; a second tap, a stale card, somebody else's tap or a tap that came
        through another bot than the one that asked changes nothing."""
        with immediate(self.db):
            row = self.db.execute("SELECT * FROM bot_choice WHERE nonce=?", (nonce,)).fetchone()
            if row is None or row["tg_user_id"] != tg_user_id or row["bot_id"] != bot_id:
                return Redeemed(outcome="unknown")
            batch = self.batch(row["batch_id"])
            if row["consumed_at"] is not None or batch.state != BatchState.CHOOSING:
                return Redeemed(outcome="already", batch=batch)
            if at >= parse_stamp(row["expires_at"]):
                return Redeemed(outcome="expired", batch=batch)
            member = eligible.get(row["tenant_slug"])
            if member is None:  # no longer allowed to send there
                return Redeemed(outcome="unknown", batch=batch)
            self.db.execute("UPDATE bot_choice SET consumed_at=? WHERE batch_id=? AND consumed_at IS NULL",
                            (stamp(at), batch.batch_id))
            self.db.execute("""UPDATE bot_batch SET tenant_slug=?,member_id=?,state='collecting',
                expires_at=CASE WHEN finish_requested=1 THEN MIN(expires_at,COALESCE(?,expires_at))
                    ELSE expires_at END WHERE batch_id=?""",
                            (member.tenant_slug, member.id, stamp(finish_at) if finish_at else None, batch.batch_id))
            self.db.execute("UPDATE ingress_update SET tenant_slug=? WHERE bot_id=? AND batch_id=?",
                            (member.tenant_slug, batch.bot_id, batch.batch_id))
        return Redeemed(outcome="chosen", batch=self.batch(batch.batch_id), member=member)

    def mark_acked(self, batch_id: str, counts: Mapping[str, int]) -> None:
        with immediate(self.db):
            self.db.execute("UPDATE bot_batch SET acked_media=?,acked_text=?,acked_voice=? WHERE batch_id=?",
                            (counts["media"], counts["text"], counts["voice"], batch_id))

    def to_acknowledge(self, bot_id: str, at: datetime, *, saved_voice_only: bool = False) -> list[Batch]:
        """Find unacknowledged items after ACK_QUIET. An explicit finish has its own reply."""
        return [b for b in (_batch(r) for r in self.db.execute(
            """SELECT * FROM bot_batch WHERE bot_id=? AND state IN ('collecting','ready')
                AND finish_requested=0 AND claimed_at IS NULL AND last_at<=?""",
            (bot_id, stamp(at - ACK_QUIET))))
                if any(n > getattr(b, f"acked_{kind}") for kind, n in
                       self.counts(b.batch_id, saved_voice_only=saved_voice_only).items())]
