"""Webhook gateway of the platform bot (PLAN 5, T2.1; contracts BOT-1, BOT-2, BOT-5 of docs/automation-inventory.md).

`POST /cf/tg/{bot_id}` is a PASSIVE endpoint: it checks Telegram's secret header, writes the update to the journal
(bot/ingress.py) and answers 2xx. It never calls Telegram. Everything that speaks to a person goes through
`bot/outbox.py`; everything that reads a file from Telegram happens in `pump()`. Both stop in the Shabbat window of
the bot's tenants (union of their locations plus the platform baseline, `shabbat.check`); a window that cannot be
computed counts as closed. Time comes only from the `clock` argument, never from a request.

Threading: one `Gateway` belongs to the thread that made its `Store` (sqlite3). Run the route and `pump()` on the
same event loop, or build one Gateway per thread. The route does only local SQLite work, so it may run on the loop.
"""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any

from .. import shabbat
from ..config import ShabbatLocation, Tenant
from ..curator import BOT_BATCH_MEDIA_LIMIT
from ..media.qa import Transcriber
from ..models import BotBinding, IngressKind, Member, Role
from ..shabbat import Code, Verdict
from ..storage import Store
from .dbutil import immediate
from .ingress import MEDIA_DOWNLOAD_UNAVAILABLE, Ingress, IngressRow, Parsed, batch_media_issue, parse_update
from .outbox import FlushReport, Outbox
from .sessions import SILENCE, Batch, BatchState, Choice, Sessions
from .telegram_io import MAX_DOWNLOAD_BYTES, Button, TelegramIO
from .texts import text

log = logging.getLogger(__name__)

MAX_BODY = 1 << 20                      # a Telegram update is a few KB; anything near 1 MiB is not from Telegram
SECRET_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,256}")
CALLBACK_TTL = timedelta(seconds=30)    # a button answer older than this is useless, so it is never sent late
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class WebhookResult:
    status: int
    detail: str


@dataclass
class PumpReport:
    processed: int = 0
    windowed: list[str] = field(default_factory=list)  # bots that did no network work because their window is closed
    assets: int = 0
    flush: FlushReport = field(default_factory=FlushReport)


@dataclass(frozen=True)
class CallbackContext:
    """What a card handler (T2.2) gets for a tap on a button whose callback_data starts with its prefix."""
    gateway: "Gateway"
    bot_id: str
    update_id: int
    tg_user_id: int
    chat_id: int
    data: str                  # callback_data after "<prefix>:"
    at: datetime               # arrival time of the tap
    members: list[Member]      # the person's memberships on the tenants of this bot


CallbackHandler = Callable[[CallbackContext], None]


def _command(message: str) -> str | None:
    word = message.strip().split(maxsplit=1)[0].lower() if message.strip() else ""
    return word.split("@")[0] if word.startswith("/") else None


class Gateway:
    def __init__(self, store: Store, tenants: Mapping[str, Tenant], io: TelegramIO, *,
                 secrets: Callable[[str], str], media_dir: Path,
                 clock: Callable[[], datetime] = _utcnow, transcriber: Transcriber | None = None,
                 defer_processing: bool = False) -> None:
        """Fails at construction (not at the first update) when a bot names a tenant that was not loaded or its
        webhook secret is missing or weak. Bots in `steward` mode have no webhook of ours and are not served."""
        self.store, self.tenants, self.io, self.media_dir, self.clock = store, tenants, io, Path(media_dir), clock
        self.transcriber, self.defer_processing = transcriber, defer_processing
        self.callbacks: dict[str, CallbackHandler] = {}
        self._bots: dict[str, BotBinding] = {}
        self._secret: dict[str, bytes] = {}
        self._locations: dict[str, tuple[ShabbatLocation, ...]] = {}
        for (bot_id,) in store.db.execute("SELECT bot_id FROM bot_binding WHERE mode='webhook' ORDER BY bot_id").fetchall():
            binding = store.get_bot(bot_id)
            missing = [slug for slug in binding.tenant_slugs if slug not in tenants]
            if missing:
                raise ValueError(f"bot {bot_id} serves tenants that are not loaded: {missing}")
            try:
                token = secrets(binding.secret_token_ref or "")
            except Exception as exc:
                raise ValueError(f"cannot read webhook secret {binding.secret_token_ref} of bot {bot_id}: "
                                 f"{type(exc).__name__}") from None
            if not isinstance(token, str) or not SECRET_TOKEN.fullmatch(token):
                raise ValueError(f"webhook secret {binding.secret_token_ref} of bot {bot_id} must be 16-256 characters "
                                 "of A-Z a-z 0-9 _ -")
            places = {(p.name, p.lat, p.lon, p.tz): p for slug in binding.tenant_slugs for p in tenants[slug].shabbat_locations}
            self._bots[bot_id], self._secret[bot_id], self._locations[bot_id] = binding, token.encode(), tuple(places.values())
        self.outbox = Outbox(store, io, self._verdict, clock)
        self.sessions = Sessions(store, self._silence_end, on_close=self._batch_closed)
        self.ingress = Ingress(store, self.sessions, on_reject=self._tell_rejected)

    def start(self) -> None:
        """Once at process start: a message that was mid-send when the last process died is `unknown`, not resent."""
        self.outbox.recover()

    def register_callback(self, prefix: str, handler: CallbackHandler) -> None:
        if prefix == "tc" or not re.fullmatch(r"[a-z]{1,8}", prefix) or prefix in self.callbacks:
            raise ValueError(f"callback prefix {prefix!r} is reserved, malformed or taken")
        self.callbacks[prefix] = handler

    # --- Shabbat ---------------------------------------------------------------------------------------------

    def _verdict(self, bot_id: str, at: datetime) -> Verdict:
        """May this bot touch the outside world at `at`? Locations of all its tenants plus the platform baseline."""
        locations = self._locations.get(bot_id)
        if locations is None:
            return Verdict(False, Code.ERR_BAD_LOCATION, f"bot {bot_id} is not served")
        return shabbat.check(at, locations)

    def _open(self, bot_id: str, at: datetime) -> bool:
        try:
            return self._verdict(bot_id, at).allowed
        except Exception:  # fail closed
            return False

    def _silence_end(self, bot_id: str, at: datetime) -> datetime:
        """When 45 minutes of quiet that began at `at` are over. Time inside the window does not count: a batch
        that is opened on Shabbat, or whose 45 minutes would run into the next window, has its full silence after
        the window, so the question is not abandoned before it could be asked."""
        try:
            verdict = self._verdict(bot_id, at)
            window = verdict.window  # when allowed: the next window
            if verdict.allowed and window is not None and window.start < at + SILENCE:
                resume = window.end
            else:
                resume = verdict.resume_at
        except Exception:
            resume = None
        return (resume or at) + SILENCE

    def _finish_at(self, bot_id: str, at: datetime) -> datetime | None:
        """A finish request becomes due on arrival or once the bot's window ends."""
        try:
            verdict = self._verdict(bot_id, at)
        except Exception:
            return None
        return at if verdict.allowed else verdict.resume_at

    # --- phase one: the webhook ------------------------------------------------------------------------------

    def authenticate(self, bot_id: str, secret: str | None) -> WebhookResult | None:
        """None = the header matches the bot's secret. Unknown bot and wrong secret look the same from outside."""
        expected = self._secret.get(bot_id)
        given = (secret or "").encode("utf-8", "replace")
        equal = hmac.compare_digest(given, expected if expected is not None else b"\0")
        return None if expected is not None and equal else WebhookResult(403, "forbidden")

    def ingest(self, bot_id: str, body: bytes) -> WebhookResult:
        """Journal the update, then answer. 2xx is returned only after the commit; a storage error is a 5xx, so
        Telegram sends the update again. Whatever happens after the commit cannot change the answer."""
        if bot_id not in self._secret:
            return WebhookResult(403, "forbidden")
        if len(body) > MAX_BODY:
            return WebhookResult(413, "too_large")
        try:
            update = json.loads(body.decode("utf-8"))
        except ValueError:
            return WebhookResult(400, "bad_json")
        parsed = parse_update(update)
        if parsed is None:
            return WebhookResult(200, "ignored")
        if not self._members(bot_id, parsed.tg_user_id):
            return WebhookResult(200, "unknown_sender")  # nothing of a stranger is stored
        stored = self.ingress.persist(bot_id, parsed, body.decode("utf-8"), self.clock())
        if stored and not self.defer_processing:
            try:
                self.process_pending()
            except Exception:
                log.exception("update %s/%s is stored but could not be processed yet", bot_id, parsed.update_id)
        return WebhookResult(200, "stored" if stored else "duplicate")

    def handle_webhook(self, bot_id: str, secret: str | None, body: bytes) -> WebhookResult:
        return self.authenticate(bot_id, secret) or self.ingest(bot_id, body)

    # --- phase two: sessions, batches, replies ---------------------------------------------------------------

    def _members(self, bot_id: str, tg_user_id: int) -> list[Member]:
        bot = self._bots.get(bot_id)
        found = [self.store.member_by_tg(slug, tg_user_id) for slug in sorted(bot.tenant_slugs)] if bot else []
        return [m for m in found if m is not None]

    def process_pending(self) -> int:
        """Run every stored, unprocessed update through the session logic, in Telegram's order. Each one is a single
        transaction together with the replies it causes, so a crash repeats it whole or not at all."""
        done = 0
        for row in self.ingress.pending():
            try:
                with immediate(self.store.db):
                    fresh = self.ingress.row(row.bot_id, row.update_id)
                    if fresh.processed_at is None:  # another process may have been quicker
                        self._process(fresh)
            except sqlite3.OperationalError:
                raise  # database busy: stop here, order matters, the next run continues
            except Exception as exc:
                log.exception("update %s/%s cannot be processed", row.bot_id, row.update_id)
                self.ingress.finish(row, at=self.clock(), error=f"{type(exc).__name__}: {exc}"[:300])
            done += 1
        return done

    def _reply(self, bot_id: str, chat_id: int, language: str, key: str, dedupe: str, **params: object) -> None:
        self.outbox.enqueue(bot_id=bot_id, chat_id=chat_id, kind="reply", text=text(language, key, **params),
                            dedupe_key=dedupe)

    def _process(self, row: IngressRow) -> None:
        now, parsed = self.clock(), parse_update(self.ingress.raw(row))
        if row.bot_id not in self._bots or parsed is None or parsed.update_id != row.update_id:
            return self.ingress.finish(row, at=now, error="not served by this gateway, or unreadable")
        members = self._members(row.bot_id, row.tg_user_id)
        if not members:
            return self.ingress.finish(row, at=now, error="sender is no longer a member")
        eligible = [m for m in members if m.role != Role.VIEWER]
        language = (eligible or members)[0].language
        command = _command(parsed.text) if parsed.kind == IngressKind.TEXT else None
        if parsed.kind == IngressKind.CALLBACK:
            self._on_callback(row, parsed, eligible, members, language)
        elif not eligible:
            self._reply(row.bot_id, parsed.chat_id, language, "viewer", f"viewer:{row.update_id}")
        elif command == "/start":
            self._reply(row.bot_id, parsed.chat_id, language, "hello", f"hello:{row.update_id}")
        elif command == "/tenant":
            self._on_switch(row, parsed, eligible, language)
        elif parsed.kind == IngressKind.TEXT and parsed.text.strip().casefold() == "готово":
            batch = self.sessions.current(row.bot_id, row.tg_user_id)
            if batch and (batch.tenant_slug is None or batch.tenant_slug in {m.tenant_slug for m in eligible}):
                if batch_media_issue(self.store.db, batch.batch_id) == "batch_needs_media":
                    if row.ts < batch.expires_at:
                        self.sessions.slide(batch, row.ts, current=True)
                    self._reply(row.bot_id, parsed.chat_id, language, "batch_needs_media", f"needs-media:{row.update_id}")
                else:
                    self.sessions.request_close(batch, self._finish_at(row.bot_id, row.ts))
        else:
            assigned = self.ingress.assign(row, parsed, eligible)
            if assigned.choices:
                self._ask_tenant(row.bot_id, parsed.chat_id, assigned.batch, assigned.choices, language)
            if (parsed.kind == IngressKind.MEDIA
                    and batch_media_issue(self.store.db, assigned.batch.batch_id) == "batch_media_limit"):
                self._reply(row.bot_id, parsed.chat_id, language, "batch_media_limit",
                            f"media-limit:{assigned.batch.batch_id}", count=BOT_BATCH_MEDIA_LIMIT)
        self.ingress.finish(row, at=now)

    def _ask_tenant(self, bot_id: str, chat_id: int, batch: Batch, choices: list[Choice], language: str) -> None:
        self.outbox.enqueue(
            bot_id=bot_id, chat_id=chat_id, kind="card", text=text(language, "choose_tenant"),
            dedupe_key=f"choose:{choices[0].nonce}", expires_at=batch.expires_at,
            buttons=[[Button(self.tenants[c.tenant_slug].name, f"tc:{c.nonce}")] for c in choices])

    def _on_switch(self, row: IngressRow, parsed: Parsed, eligible: list[Member], language: str) -> None:
        if len(eligible) < 2:
            self._reply(row.bot_id, parsed.chat_id, language, "only_one_tenant", f"one:{row.update_id}",
                        tenant=self.tenants[eligible[0].tenant_slug].name)
            return
        batch = self.sessions.restart_choice(row.bot_id, row.tg_user_id, parsed.chat_id, eligible, row.ts)
        self._ask_tenant(row.bot_id, parsed.chat_id, batch, self.sessions.issue_choices(batch, eligible), language)

    def _on_callback(self, row: IngressRow, parsed: Parsed, eligible: list[Member], members: list[Member],
                     language: str) -> None:
        prefix, _, payload = (parsed.callback_data or "").partition(":")
        if prefix == "tc":
            self._on_tenant_tap(row, parsed, eligible, payload, language)
        elif prefix in self.callbacks:
            self.callbacks[prefix](CallbackContext(self, row.bot_id, row.update_id, row.tg_user_id, parsed.chat_id,
                                                   payload, row.ts, members))
        # The button's spinner is stopped either way. In the window this row times out unsent (silence).
        self.outbox.enqueue(bot_id=row.bot_id, chat_id=parsed.chat_id, kind="callback_answer", text="",
                            callback_query_id=parsed.callback_id, dedupe_key=f"cb:{row.update_id}",
                            expires_at=row.ts + CALLBACK_TTL)

    def _on_tenant_tap(self, row: IngressRow, parsed: Parsed, eligible: list[Member], nonce: str, language: str) -> None:
        result = self.sessions.redeem(row.bot_id, nonce, row.tg_user_id, row.ts,
                                      {m.tenant_slug: m for m in eligible}, finish_at=self._finish_at(row.bot_id, row.ts))
        if result.outcome == "chosen" and result.batch and result.member:
            batch, member = result.batch, result.member
            counts = self.sessions.counts(batch.batch_id, saved_voice_only=self.transcriber is not None)
            said = "" if batch.finish_requested else self._ack(
                member.language, counts, batch, waiting=batch_media_issue(self.store.db, batch.batch_id) is None)
            reply_key = "chosen_finished" if batch.finish_requested else "chosen"
            self.outbox.enqueue(
                bot_id=row.bot_id, chat_id=parsed.chat_id, kind="reply", dedupe_key=f"{reply_key}:{batch.batch_id}",
                text=" ".join(filter(None, [text(member.language, "tenant_chosen",
                                                 tenant=self.tenants[member.tenant_slug].name), said])))
            self.sessions.mark_acked(batch.batch_id, counts)
            self.outbox.expire(row.bot_id, self.sessions.card_keys(batch.batch_id))  # answered: withdraw the card
        elif result.outcome == "expired" and result.batch and row.ts < result.batch.expires_at:
            # the card timed out but the files still wait: give the person a fresh one
            self._ask_tenant(row.bot_id, parsed.chat_id, result.batch,
                             self.sessions.issue_choices(result.batch, eligible), language)
        # "already" and "unknown" (a second tap, a stale card, somebody else's tap): nothing happens

    @staticmethod
    def _ack(language: str, counts: Mapping[str, int], batch: Batch, *, waiting: bool = True) -> str:
        parts = []
        if counts["media"] > batch.acked_media:
            key = "ack_media" if waiting else "ack_media_closed"
            parts.append(text(language, key, n=counts["media"], minutes=int(SILENCE.total_seconds() // 60)))
        if counts["text"] > batch.acked_text:
            parts.append(text(language, "ack_text"))
        if counts["voice"] > batch.acked_voice:
            parts.append(text(language, "ack_voice"))
        return " ".join(parts)

    def _batch_closed(self, batch: Batch) -> None:
        if batch.state == BatchState.ABANDONED:
            self.outbox.expire(batch.bot_id, self.sessions.card_keys(batch.batch_id))
        if batch.state != BatchState.READY or not batch.finish_requested or batch.tenant_slug is None:
            return
        keys = [r[0] for r in self.store.db.execute(
            """SELECT dedupe_key FROM bot_outbox WHERE bot_id=? AND state IN ('queued','held')
                AND (dedupe_key GLOB ? OR dedupe_key=?)""",
            (batch.bot_id, f"ack:{batch.batch_id}:*", f"chosen:{batch.batch_id}"))]
        self.outbox.expire(batch.bot_id, keys)
        member = self.store.member_by_tg(batch.tenant_slug, batch.tg_user_id)
        session = self.sessions.session(batch.bot_id, batch.tg_user_id)
        if member is not None and session is not None:
            issue = batch_media_issue(self.store.db, batch.batch_id)
            if issue == "batch_needs_media":
                issue = "batch_closed_without_media"
            dedupe = "media-limit" if issue == "batch_media_limit" else "finish"
            self._reply(batch.bot_id, session.tg_chat_id, member.language, issue or "batch_finished",
                        f"{dedupe}:{batch.batch_id}", count=BOT_BATCH_MEDIA_LIMIT)

    # --- phase three: the pump -------------------------------------------------------------------------------

    def pump(self) -> PumpReport:
        """One round of background work, to be called every few seconds by whoever runs the service.

        Inside a bot's Shabbat window (or when it cannot be computed) the network work of that bot is skipped
        entirely: no acknowledgement is made up, no file is fetched, no batch is closed. The outbox still runs to
        mark what the window holds back. After the window the same call catches up: one summary reply, the files,
        the closing of batches whose silence ended."""
        report = PumpReport(processed=self.process_pending())
        for bot_id in self._bots:
            now = self.clock()
            if not self._open(bot_id, now):
                report.windowed.append(bot_id)
                continue
            self._acknowledge(bot_id, now)  # before closing: a pump that ran late still tells the person what arrived
            self.sessions.close_expired(bot_id, now)
        self.outbox.flush(report.flush)  # tell the person the batch closed before transcription can block the pump
        rejected = False
        for bot_id in self._bots:
            if bot_id in report.windowed:
                continue
            made = self.ingress.materialize(bot_id, io=self.io, media_dir=self.media_dir, gate=self._verdict,
                                            clock=self.clock, transcriber=self.transcriber,
                                            locations=self._locations[bot_id])
            report.assets += len(made.created)
            rejected = rejected or bool(made.rejected)
        if rejected:
            self.outbox.flush(report.flush)
        return report

    def _acknowledge(self, bot_id: str, now: datetime) -> None:
        """One acknowledgement per burst: counts everything received since the person was last told."""
        for batch in self.sessions.to_acknowledge(bot_id, now, saved_voice_only=self.transcriber is not None):
            session = self.sessions.session(bot_id, batch.tg_user_id)
            if session is None or batch.tenant_slug is None or batch.member_id is None:
                continue
            member = self.store.get_member(batch.tenant_slug, batch.member_id)
            counts = self.sessions.counts(batch.batch_id, saved_voice_only=self.transcriber is not None)
            with immediate(self.store.db):
                self.outbox.enqueue(bot_id=bot_id, chat_id=session.tg_chat_id, kind="reply",
                                    text=self._ack(member.language, counts, batch,
                                                   waiting=(batch.state == BatchState.COLLECTING and now < batch.expires_at
                                                            and batch_media_issue(self.store.db, batch.batch_id) is None)),
                                    dedupe_key=f"ack:{batch.batch_id}:{counts['media']}:{counts['text']}:{counts['voice']}")
                self.sessions.mark_acked(batch.batch_id, counts)

    def _tell_rejected(self, row: IngressRow, reason: str) -> None:
        log.warning("media %s/%s not accepted: %s", row.bot_id, row.update_id, reason)
        key = {"too_large": "file_too_large", "invalid_audio": "voice_unreadable",
               "transcription_failed": "voice_unreadable", "voice_download_failed": "voice_download_failed",
               MEDIA_DOWNLOAD_UNAVAILABLE: MEDIA_DOWNLOAD_UNAVAILABLE,
               "asset_id_conflict": "file_not_saved"}.get(reason)
        if row.tenant_slug is None or (key is None and row.kind != IngressKind.MEDIA):
            return
        member = self.store.member_by_tg(row.tenant_slug, row.tg_user_id)
        parsed = parse_update(self.ingress.raw(row))
        if member and parsed:
            mb = MAX_DOWNLOAD_BYTES // (1024 * 1024)
            if row.kind == IngressKind.MEDIA:
                reason_text = text(member.language, key or MEDIA_DOWNLOAD_UNAVAILABLE, mb=mb)
                self._reply(row.bot_id, parsed.chat_id, member.language, "media_refused", f"media_error:{row.update_id}",
                            reason=reason_text)
            elif key is not None:
                self._reply(row.bot_id, parsed.chat_id, member.language, key, f"media_error:{row.update_id}", mb=mb)


def build_router(get_gateway: Callable[[], Gateway]) -> Any:
    """The FastAPI route `POST /cf/tg/{bot_id}`. FastAPI is imported here so the gateway core works without it.

    `get_gateway` is called per request (for example `lambda: app.state.gateway`), because a Gateway is tied to the
    thread of its Store. The handler is `async` on purpose: it runs on the event loop thread, never in a thread pool."""
    from fastapi import APIRouter, Header, Request
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.post("/cf/tg/{bot_id}")
    async def telegram_webhook(bot_id: str, request: Request,
                               x_telegram_bot_api_secret_token: str | None = Header(default=None)) -> Any:
        gateway = get_gateway()
        denied = gateway.authenticate(bot_id, x_telegram_bot_api_secret_token)
        if denied is None:
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    break
            result = gateway.ingest(bot_id, bytes(body))
        else:
            result = denied
        return JSONResponse({"ok": result.status == 200, "detail": result.detail}, status_code=result.status)

    return router
