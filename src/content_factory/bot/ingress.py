"""Durable intake of Telegram updates (PLAN 5 "Вход надёжный", changelog H14, T2.7).

Two phases, so that nothing Telegram sent can be lost to a bug or a crash after the ACK:

1. `persist()`: the update and its raw body are written in one transaction, then the webhook answers 2xx. A repeated
   delivery (same bot_id + update_id) is recognised by the primary key and does nothing else.
2. `assign()` (called by the gateway, once per row, in one transaction with the replies it causes): the item joins a
   batch of its person. `processed_at` marks it done; a row without it is picked up again after a restart.

Joining a batch (the rules that make an album, a late note and a late voice one batch):
* an album part (same `media_group_id`) follows the batch of the first part, even after a tenant switch or closure
  by silence, until the person explicitly finishes the batch or the curator takes it;
* anything else joins the person's current batch while the silence (45 min, Shabbat shifted) has not ended,
  otherwise it opens a new batch, which asks for the tenant again if the person has several;
* never a batch of a tenant the person may no longer send to (role lowered to viewer, membership removed): such a
  batch is closed for the current item and a late album part starts a batch of its own.

Media download is a third, later step (`materialize`): it needs the network, so it never runs inside the Shabbat
window, and one update produces at most one Asset (the Asset id is derived from bot_id + update_id).
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from ..config import ShabbatLocation
from ..curator import BOT_BATCH_MEDIA_LIMIT
from ..media.qa import Lease, Transcriber, WindowClosed as LeaseWindowClosed
from ..models import Asset, AssetOrigin, IngressKind, Member
from ..shabbat import Verdict
from ..storage import Store
from .dbutil import immediate, parse_stamp, stamp
from .sessions import OPEN, Batch, BatchState, Choice, Sessions
from .telegram_io import MAX_DOWNLOAD_BYTES, DownloadRejected, FileTooLarge, Rejected, TelegramIO, WindowClosed
from .voice import InvalidAudio, VOICE_RUNTIME

log = logging.getLogger(__name__)

RETRY_AFTER_S = 60  # a media download that failed for an unknown reason is tried again no sooner than this
MEDIA_NOT_FOUND_LIMIT = 3
MEDIA_DOWNLOAD_UNAVAILABLE = "media_download_unavailable"
VOICE_MAX_ATTEMPTS = 3
VOICE_RETRY_STEP = timedelta(seconds=60)
EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/heic": ".heic", "image/webp": ".webp",
              "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
              "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/mpeg": ".mp3",
              "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/flac": ".flac", "audio/webm": ".webm"}
DEFAULT_EXTENSIONS = {"photo": ".jpg", "video": ".mp4", "voice": ".ogg"}


@dataclass(frozen=True)
class FileRef:
    file_id: str
    kind: str                 # photo | video | voice
    size: int | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    mime: str | None = None


@dataclass(frozen=True)
class Parsed:
    update_id: int
    kind: IngressKind
    tg_user_id: int
    chat_id: int
    message_id: int | None = None
    media_group_id: str | None = None
    text: str = ""                    # message text, or the caption of a file
    file: FileRef | None = None
    callback_id: str | None = None
    callback_data: str | None = None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _file(message: dict[str, Any]) -> FileRef | None:
    """The one file of a message that the factory can use. Unsupported attachments are not files (None)."""
    def ref(obj: Any, kind: str) -> FileRef | None:
        if not isinstance(obj, dict) or not isinstance(obj.get("file_id"), str) or not obj["file_id"]:
            return None
        duration = obj.get("duration")
        return FileRef(obj["file_id"], kind, _int(obj.get("file_size")), _int(obj.get("width")), _int(obj.get("height")),
                       float(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
                       obj.get("mime_type") if isinstance(obj.get("mime_type"), str) else None)

    photos = [p for p in message.get("photo") or [] if isinstance(p, dict)]
    if photos:  # Telegram sends the same picture in several sizes; the biggest is the original
        return ref(max(photos, key=lambda p: (_int(p.get("file_size")) or 0, (_int(p.get("width")) or 0) * (_int(p.get("height")) or 0))), "photo")
    for field_name, kind in (("video", "video"), ("video_note", "video"), ("animation", "video"),
                             ("voice", "voice"), ("audio", "voice")):
        if field_name in message:
            return ref(message[field_name], kind)
    document = message.get("document")
    mime = document.get("mime_type") if isinstance(document, dict) else None
    if isinstance(mime, str) and mime.startswith(("image/", "video/")):
        return ref(document, "photo" if mime.startswith("image/") else "video")
    return None


def parse_update(update: Any) -> Parsed | None:
    """Read what the factory needs from a Telegram update. None = not for us (group chat, edit, bot, unsupported)."""
    if not isinstance(update, dict) or _int(update.get("update_id")) is None:
        return None
    update_id = update["update_id"]
    query = update.get("callback_query")
    if isinstance(query, dict):
        sender, message = query.get("from"), query.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        user = _int(sender.get("id")) if isinstance(sender, dict) and not sender.get("is_bot") else None
        data = query.get("data")
        if user is None or not isinstance(query.get("id"), str) or not isinstance(data, str):
            return None
        if isinstance(chat, dict) and chat.get("type") != "private":
            return None
        chat_id = _int(chat.get("id")) if isinstance(chat, dict) else None
        return Parsed(update_id, IngressKind.CALLBACK, user, chat_id if chat_id is not None else user,
                      message_id=_int(message.get("message_id")) if isinstance(message, dict) else None,
                      callback_id=query["id"], callback_data=data)
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender, chat = message.get("from"), message.get("chat")
    if not isinstance(sender, dict) or sender.get("is_bot") or not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    user, chat_id = _int(sender.get("id")), _int(chat.get("id"))
    if user is None or chat_id is None:
        return None
    text = message.get("text") or message.get("caption") or ""
    text = text if isinstance(text, str) else ""
    file = _file(message)
    group = message.get("media_group_id")
    common = dict(update_id=update_id, tg_user_id=user, chat_id=chat_id, message_id=_int(message.get("message_id")),
                  text=text, file=file, media_group_id=str(group) if isinstance(group, (str, int)) and group else None)
    if file is not None:
        return Parsed(kind=IngressKind.VOICE if file.kind == "voice" else IngressKind.MEDIA, **common)
    if text.strip():
        return Parsed(kind=IngressKind.TEXT, **common)
    return None


@dataclass(frozen=True)
class IngressRow:
    bot_id: str
    update_id: int
    tenant_slug: str | None
    tg_user_id: int
    kind: str
    batch_id: str | None
    ts: datetime
    processed_at: datetime | None
    media_error: str | None


def _ingress(r: sqlite3.Row) -> IngressRow:
    return IngressRow(r["bot_id"], r["update_id"], r["tenant_slug"], r["tg_user_id"], r["kind"], r["batch_id"],
                      parse_stamp(r["ts"]), parse_stamp(r["processed_at"]) if r["processed_at"] else None,
                      r["media_error"])


@dataclass(frozen=True)
class Assignment:
    batch: Batch
    opened: bool = False          # this item opened a new batch
    choices: list[Choice] = field(default_factory=list)  # tenant buttons to show (empty: no question needed now)


@dataclass
class MaterializeReport:
    created: list[str] = field(default_factory=list)                   # asset ids
    rejected: list[tuple[IngressRow, str]] = field(default_factory=list)  # (row, reason): permanent, person is told
    blocked: bool = False                                                # the Shabbat gate closed during the run


def asset_id(bot_id: str, update_id: int) -> str:
    """Same update, same Asset id: a second download attempt can never make a second Asset."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"cf-tg:{bot_id}:{update_id}"))


def batch_notes(db: sqlite3.Connection, tenant_slug: str, batch_id: str) -> str | None:
    """Return notes in arrival order, or None while a voice transcript is pending."""
    rows = db.execute("""SELECT r.body, json_extract(a.data, '$.transcript') AS transcript,
        u.kind='voice' AND u.asset_id IS NULL AND u.media_error IS NULL AS pending_voice
        FROM ingress_update u JOIN ingress_raw r USING (bot_id, update_id)
        LEFT JOIN asset a ON a.id=u.asset_id AND a.tenant_slug=u.tenant_slug
        WHERE u.tenant_slug=? AND u.batch_id=? ORDER BY u.ts,u.update_id""",
                           (tenant_slug, batch_id))
    notes: list[str] = []
    for row in rows:
        if row["pending_voice"]:
            return None
        parsed = parse_update(json.loads(row["body"]))
        if parsed and parsed.text.strip():
            notes.append(parsed.text.strip())
        if row["transcript"]:
            notes.append(row["transcript"])
    return "\n\n".join(notes)


def batch_media_issue(db: sqlite3.Connection, batch_id: str) -> str | None:
    """The bot and curator agree which attachments may form one draft."""
    submitted, refused = db.execute("""SELECT count(*), count(media_error) FROM ingress_update
        WHERE batch_id=? AND kind='media'""", (batch_id,)).fetchone()
    # Count the author's whole collection. A later refusal cannot undo the split notice.
    if submitted > BOT_BATCH_MEDIA_LIMIT:
        return "batch_media_limit"
    if refused:
        return "batch_media_failed"
    if not submitted:
        return "batch_needs_media"
    return None


class Ingress:
    def __init__(self, store: Store, sessions: Sessions,
                 on_reject: Callable[[IngressRow, str], None] | None = None) -> None:
        self.store, self.db, self.sessions = store, store.db, sessions
        self.on_reject = on_reject
        self._retry_at: dict[tuple[str, int], datetime] = {}

    # --- phase one: before the ACK ---------------------------------------------------------------------------

    def persist(self, bot_id: str, parsed: Parsed, body: str, ts: datetime) -> bool:
        """Write the update. False if this (bot, update_id) was already stored: a repeated webhook delivery."""
        with immediate(self.db):
            added = self.db.execute("""INSERT INTO ingress_update(bot_id,update_id,tg_user_id,message_id,media_group_id,
                    kind,raw_ref,ts) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(bot_id,update_id) DO NOTHING""",
                                    (bot_id, parsed.update_id, parsed.tg_user_id, parsed.message_id, parsed.media_group_id,
                                     parsed.kind.value, f"ingress_raw:{bot_id}:{parsed.update_id}", stamp(ts))).rowcount
            if added:
                self.db.execute("INSERT INTO ingress_raw(bot_id,update_id,body) VALUES(?,?,?)",
                                (bot_id, parsed.update_id, body))
        return bool(added)

    # --- phase two: batches ----------------------------------------------------------------------------------

    def pending(self) -> list[IngressRow]:
        """Stored but not yet processed, in the order Telegram numbered them."""
        return [_ingress(r) for r in self.db.execute(
            "SELECT * FROM ingress_update WHERE processed_at IS NULL ORDER BY bot_id,update_id")]

    def row(self, bot_id: str, update_id: int) -> IngressRow:
        r = self.db.execute("SELECT * FROM ingress_update WHERE bot_id=? AND update_id=?", (bot_id, update_id)).fetchone()
        if r is None:
            raise ValueError(f"update {bot_id}/{update_id} not found")
        return _ingress(r)

    def raw(self, row: IngressRow) -> Any:
        r = self.db.execute("SELECT body FROM ingress_raw WHERE bot_id=? AND update_id=?",
                            (row.bot_id, row.update_id)).fetchone()
        return json.loads(r[0]) if r else None

    def finish(self, row: IngressRow, *, at: datetime, error: str | None = None) -> None:
        with immediate(self.db):
            self.db.execute("UPDATE ingress_update SET processed_at=?,process_error=? WHERE bot_id=? AND update_id=?",
                            (stamp(at), error, row.bot_id, row.update_id))

    def assign(self, row: IngressRow, parsed: Parsed, eligible: Sequence[Member]) -> Assignment:
        """Put the item into a batch (see the module docstring). The time is the item's own arrival time."""
        at, bot_id, user = row.ts, row.bot_id, row.tg_user_id
        s = self.sessions
        with immediate(self.db):
            s.touch_chat(bot_id, user, parsed.chat_id, at)
            allowed = {m.tenant_slug for m in eligible}
            current = s.current(bot_id, user)
            if current is not None and (at >= current.expires_at  # the silence ended before this item arrived
                                        or (current.tenant_slug is not None and current.tenant_slug not in allowed)):
                s.close(current, at)
                current = None
            # Pending updates are processed in Telegram order. A newer photo still starts a new batch
            # when its webhook reached us before the finish command.
            if current is not None and current.finish_requested and parsed.kind == IngressKind.MEDIA:
                current = None
            batch = None
            if parsed.media_group_id:
                group = s.batch_of_group(bot_id, user, parsed.media_group_id)
                if group is not None and group.tenant_slug is not None and group.tenant_slug not in allowed:
                    group = None
                if group is not None and group.state in OPEN:
                    batch = group
                elif group is not None and group.state == BatchState.READY:
                    batch = s.reopen(group, at)  # None if the curator already took it: then it is a new batch
            opened = False
            if batch is None:
                batch = current if current is not None else s.open_batch(bot_id, user, parsed.chat_id, eligible, at)
                opened = current is None
            takes_next = opened or (current is not None and batch.batch_id == current.batch_id)
            batch = s.slide(batch, at, current=takes_next)
            choices = s.issue_choices(batch, eligible) if batch.state == BatchState.CHOOSING and not s.live_choices(batch, at) else []
            self.db.execute("UPDATE ingress_update SET batch_id=?,tenant_slug=? WHERE bot_id=? AND update_id=?",
                            (batch.batch_id, batch.tenant_slug, bot_id, row.update_id))
        return Assignment(batch, opened, choices)

    # --- phase three: files ----------------------------------------------------------------------------------

    def batch_notes(self, tenant_slug: str, batch_id: str) -> str | None:
        return batch_notes(self.db, tenant_slug, batch_id)

    def materialize(self, bot_id: str, *, io: TelegramIO, media_dir: Path, gate: Callable[[str, datetime], Verdict],
                    clock: Callable[[], datetime], transcriber: Transcriber | None = None,
                    locations: Sequence[ShabbatLocation] = ()) -> MaterializeReport:
        """Download the files of processed media updates whose tenant is known and make one Asset of each.

        Never starts a download while the gate is closed or unreadable (PASSIVE contract: file_id stays stored,
        getFile happens after the window). One pump per database owns downloads and transcription attempts."""
        report = MaterializeReport()
        rows = self.db.execute("""SELECT * FROM ingress_update WHERE bot_id=?
            AND (kind='media' OR (kind='voice' AND ?)) AND tenant_slug IS NOT NULL
            AND processed_at IS NOT NULL AND media_error IS NULL AND asset_id IS NULL ORDER BY ts,update_id""",
                               (bot_id, transcriber is not None)).fetchall()
        for r in rows:
            row = _ingress(r)
            if self._restore_link(row):
                continue
            now = clock()
            if self._retry_at.get((bot_id, row.update_id), now) > now:
                continue
            # The historical column name predates persistent retries of photo/video downloads.
            if r["voice_retry_at"] and parse_stamp(r["voice_retry_at"]) > now:
                continue
            if not self._allowed(gate, bot_id, now):
                report.blocked = True
                break
            self._fetch(row, io, media_dir, report, now, allow=lambda: self._allowed(gate, bot_id, clock()),
                        transcriber=transcriber, clock=clock, locations=locations, voice_attempts=r["voice_attempts"])
            if report.blocked:
                break
        return report

    @staticmethod
    def _allowed(gate: Callable[[str, datetime], Verdict], bot_id: str, now: datetime) -> bool:
        try:
            return gate(bot_id, now).allowed
        except Exception:  # fail closed
            return False

    def _fetch(self, row: IngressRow, io: TelegramIO, media_dir: Path, report: MaterializeReport, now: datetime,
               *, allow: Callable[[], bool], transcriber: Transcriber | None, clock: Callable[[], datetime],
               locations: Sequence[ShabbatLocation], voice_attempts: int) -> None:
        parsed = parse_update(self.raw(row))
        file = parsed.file if parsed else None
        if file is None or row.tenant_slug is None:
            self._reject(row, "no file in the update", report)
            return
        if file.size is not None and file.size > MAX_DOWNLOAD_BYTES:
            self._reject(row, "too_large", report)
            return
        suffix = EXTENSIONS.get(file.mime or "", DEFAULT_EXTENSIONS[file.kind])
        dest = media_dir / row.tenant_slug / f"{row.bot_id}-{row.update_id}{suffix}"
        voice = file.kind == "voice"
        if voice and voice_attempts >= VOICE_MAX_ATTEMPTS:
            self._reject(row, "transcription_failed", report, discard=dest)
            return
        try:
            if not (voice and dest.is_file()):  # download renames a complete file to dest; STT may be retried
                io.download(row.bot_id, file.file_id, dest, allow=allow)
        except WindowClosed:
            report.blocked = True
            return
        except FileTooLarge:
            self._reject(row, "too_large", report)
            return
        except Rejected as exc:
            if not voice and isinstance(exc, DownloadRejected) and exc.code == 404:
                self._retry_missing_media(row, report, clock())
                return
            # Keep refreshing refused photo/video URLs as before. A rate limit is temporary for any file.
            if exc.retry_after is not None or exc.code == 429 or (isinstance(exc, DownloadRejected) and not voice):
                retry_at = clock() + timedelta(seconds=(exc.retry_after or RETRY_AFTER_S) + 1)
                if voice:
                    self._save_voice_attempt(row, voice_attempts, retry_at)
                else:
                    self._retry_at[(row.bot_id, row.update_id)] = retry_at
                return
            self._reject(row, "voice_download_failed" if voice else f"rejected: {exc}"[:200], report)
            return
        except Exception as exc:  # unknown: try again later, not in a tight loop
            log.warning("media intake %s/%s failed: %s", row.bot_id, row.update_id, type(exc).__name__)
            self._retry_at[(row.bot_id, row.update_id)] = now + timedelta(seconds=RETRY_AFTER_S)
            return
        transcript = None
        if voice and transcriber is not None:
            transcript = self._transcribe(row, dest, transcriber, voice_attempts, allow, clock, locations, report)
            if transcript is None:
                return
        asset = Asset(id=asset_id(row.bot_id, row.update_id), tenant_slug=row.tenant_slug, source=str(dest), kind=file.kind,
                      width=file.width, height=file.height, duration=file.duration,
                      origin=AssetOrigin.BOT, transcript=transcript or None)
        try:
            self.store.add_asset(asset)
            report.created.append(asset.id)
        except sqlite3.IntegrityError:
            # Asset IDs are global. A duplicate key alone does not establish ownership.
            if self._restore_link(row):
                return
            if not self.db.execute("SELECT 1 FROM asset WHERE id=?", (asset.id,)).fetchone():
                raise
            self._reject(row, "asset_id_conflict", report, discard=dest)
            return
        self._link(row, asset.id)
        self._retry_at.pop((row.bot_id, row.update_id), None)

    def _retry_missing_media(self, row: IngressRow, report: MaterializeReport, now: datetime) -> None:
        # A fresh getFile link still returned 404. Count those replies in the tenant journal so
        # restarting the pump cannot reset this budget. Only definite file refusals spend it.
        assert row.tenant_slug is not None
        with immediate(self.db):
            self.store._event(row.tenant_slug, "bot_media_not_found",
                              details={"bot_id": row.bot_id, "update_id": row.update_id})
            attempts = self.db.execute("""SELECT count(*) FROM event_log WHERE tenant_slug=?
                AND event='bot_media_not_found' AND json_extract(details, '$.bot_id')=?
                AND json_extract(details, '$.update_id')=?""",
                                       (row.tenant_slug, row.bot_id, row.update_id)).fetchone()[0]
            if attempts >= MEDIA_NOT_FOUND_LIMIT:
                self._reject(row, MEDIA_DOWNLOAD_UNAVAILABLE, report)
                return
            retry_at = stamp(now + timedelta(seconds=RETRY_AFTER_S + 1))
            self.db.execute("""UPDATE ingress_update SET voice_retry_at=MAX(COALESCE(voice_retry_at, ?), ?)
                WHERE bot_id=? AND update_id=? AND tenant_slug=? AND kind='media'
                AND media_error IS NULL AND asset_id IS NULL""",
                            (retry_at, retry_at, row.bot_id, row.update_id, row.tenant_slug))

    def _transcribe(self, row: IngressRow, dest: Path, transcriber: Transcriber, previous_attempts: int,
                    allow: Callable[[], bool], clock: Callable[[], datetime],
                    locations: Sequence[ShabbatLocation], report: MaterializeReport) -> str | None:
        if not allow():
            report.blocked = True
            return None
        try:
            lease = Lease.acquire(clock=clock, locations=locations, max_runtime=VOICE_RUNTIME)
        except LeaseWindowClosed:
            report.blocked = True
            return None
        attempt = previous_attempts + 1
        backoff = VOICE_RETRY_STEP * attempt
        # Reserve before calling Whisper so restarting a crashed pump cannot reset its attempt budget.
        self._save_voice_attempt(row, attempt, clock() + backoff)
        try:
            transcript = transcriber.transcribe(dest, lease).text
            lease.remaining()
            return transcript
        except LeaseWindowClosed:
            self._save_voice_attempt(row, previous_attempts, None)
            report.blocked = True
        except InvalidAudio:
            self._reject(row, "invalid_audio", report, discard=dest)
        except Exception as exc:
            log.warning("voice transcription %s/%s attempt %d failed: %s",
                        row.bot_id, row.update_id, attempt, type(exc).__name__)
            if attempt >= VOICE_MAX_ATTEMPTS:
                self._reject(row, "transcription_failed", report, discard=dest)
            else:
                self._save_voice_attempt(row, attempt, clock() + backoff)
        return None

    def _save_voice_attempt(self, row: IngressRow, attempts: int, retry_at: datetime | None) -> None:
        with immediate(self.db):
            self.db.execute("""UPDATE ingress_update SET voice_attempts=?,voice_retry_at=?
                WHERE bot_id=? AND update_id=?""",
                (attempts, stamp(retry_at) if retry_at else None, row.bot_id, row.update_id))

    def _link(self, row: IngressRow, made: str) -> None:
        with immediate(self.db):
            self.db.execute("UPDATE ingress_update SET asset_id=?,voice_retry_at=NULL WHERE bot_id=? AND update_id=?",
                            (made, row.bot_id, row.update_id))

    def _restore_link(self, row: IngressRow) -> bool:
        """A crash between add_asset and _link must not cost us a successful download."""
        made = asset_id(row.bot_id, row.update_id)
        if not self.db.execute("SELECT 1 FROM asset WHERE tenant_slug=? AND id=?", (row.tenant_slug, made)).fetchone():
            return False
        self._link(row, made)
        return True

    def _reject(self, row: IngressRow, reason: str, report: MaterializeReport, *, discard: Path | None = None) -> None:
        with immediate(self.db):
            # Recheck under the write lock: the failure can be older than a successful transcription.
            if self._restore_link(row):
                return
            if not self.db.execute("""UPDATE ingress_update SET media_error=?,voice_retry_at=NULL
                    WHERE bot_id=? AND update_id=? AND media_error IS NULL AND asset_id IS NULL""",
                    (reason, row.bot_id, row.update_id)).rowcount:
                return
            if self.on_reject is not None:
                self.on_reject(row, reason)
            # A separately registered asset can reference the same file under another ID.
            if discard is not None and not self.db.execute(
                    "SELECT 1 FROM asset WHERE json_extract(data,'$.source')=? LIMIT 1", (str(discard),)).fetchone():
                try:
                    discard.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("cannot remove rejected voice %s/%s: %s", row.bot_id, row.update_id, type(exc).__name__)
        self._retry_at.pop((row.bot_id, row.update_id), None)
        report.rejected.append((row, reason))
