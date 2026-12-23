"""Approval cards in the Telegram bot (PLAN-PLATFORM 5, 5.1, 7.1, 7.2; T2.2).

A card is what an approver sees before a post goes out: the media previews, the text per channel, and five
buttons (Approve, Edit, Replace, Move, Cancel). The rules, all enforced here and proven in tests/test_bot_cards.py:

* The card carries a nonce from `Store.issue_approval_nonce`: bound to the slot version and the content hash,
  valid until the slot time, spent once by `Store.approve`. Any edit makes the card stale (PLAN 4 п.1).
* A press counts only from a tenant approver (`Store.is_approver`, the same authority `Store.approve` enforces),
  in the chat the card was sent to, through the bot that sent it. Everything else is refused or ignored.
* A second press of a finished card does nothing. The state moves forward under one atomic UPDATE and a trigger
  forbids leaving a final state, so two simultaneous presses cannot both win.
* Edit, Replace and Move never change the slot here. The approver's text goes to the curator as a
  `CuratorRequest`; the curator revises the slot and the caller issues a new card with a new nonce, which
  supersedes the old one.
* One reminder 3 hours before the slot, none if the card itself was sent inside that window or if the reminder
  would fall inside Shabbat (it is neither sent nor moved). No answer by the slot time: the card is `expired`,
  its buttons are removed and the approver gets one line.
* The approver sees everything the approval covers: every media file (albums of 10) and the whole text (a text
  that does not fit the card goes out in full before it). The hash covers exactly that.
* Shabbat (7.1): inside the window the bot says nothing. No card, reminder or notice is sent, and a button press
  is neither acted on nor answered (the gateway keeps it and may replay it after `resume_at`). The window is read
  again right before every outgoing call, not once per handler, so a window that opens halfway stops the next
  step. An error in the Shabbat check is a deny, never an allow.
* Journal before the call: the card row, the reminder flag, the expiry-notice flag and the edit request are
  written before the Telegram or curator call, so a crash can lose a message but never repeat one.
  A failed send is never retried blindly: `send_card` fails loudly and the next call issues a fresh nonce.
  Only a bot that PROVES nothing left (`NotDelivered`) gets its one-shot flag released for another try.

Texts are plain (no parse_mode): a caption full of `<` or `*` cannot change how the card renders.
The strings below stand in for the i18n files of T2.4.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import json
import re
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .. import shabbat
from ..config import Tenant
from ..models import Member, Model, Slot, new_id
from ..storage import ApprovalDenied, ApprovalError, Store, Via, utc_text

REMINDER_BEFORE = timedelta(hours=3)
MAX_PREVIEWS = 10            # Telegram's album limit
MAX_INSTRUCTION = 2000       # characters an approver may send to the curator
TELEGRAM_TEXT_LIMIT = 4096
SPILL_CHUNK = 4000           # a long text goes out in messages of this size, below the limit
CALLBACK = re.compile(r"cf1:([aerMc]):([A-Za-z0-9_-]{8,32})")


class CardState(StrEnum):
    PENDING = "pending"          # row written, Telegram not confirmed yet
    OPEN = "open"
    AWAITING = "awaiting"        # edit/replace/move pressed, the bot waits for the approver's text
    APPROVED = "approved"
    REJECTED = "rejected"
    REQUESTED = "requested"      # the text went to the curator; a new version gets a new card
    SUPERSEDED = "superseded"    # a newer card, another approver's decision, or a changed/cancelled slot
    EXPIRED = "expired"
    SEND_FAILED = "send_failed"


LIVE = (CardState.PENDING, CardState.OPEN, CardState.AWAITING)   # pending counts: its message may exist
FINAL = tuple(s for s in CardState if s not in LIVE)


class Action(StrEnum):
    APPROVE = "approve"
    CANCEL = "cancel"
    EDIT = "edit"
    REPLACE = "replace"
    MOVE = "move"


CODES = {"a": Action.APPROVE, "e": Action.EDIT, "r": Action.REPLACE, "M": Action.MOVE, "c": Action.CANCEL}
CODE_OF = {action: code for code, action in CODES.items()}
INPUT_ACTIONS = (Action.EDIT, Action.REPLACE, Action.MOVE)


class Outcome(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    AWAITING_INPUT = "awaiting_input"
    REQUESTED = "requested"
    ALREADY_HANDLED = "already_handled"   # a repeated press: nothing happened
    EXPIRED = "expired"
    STALE = "stale"                       # the slot moved on; ask for a new card
    NOT_APPROVER = "not_approver"
    UNKNOWN_CARD = "unknown_card"         # forged data, wrong chat or bot: ignored without a reply
    BAD_DATA = "bad_data"                 # not our callback data: ignored without a reply
    NO_CARD = "no_card"                   # handle_input: the message is not an answer to a card
    BAD_INPUT = "bad_input"
    HELD = "held"                         # Shabbat window or a failed Shabbat check: nothing done, nothing sent


class CardError(Exception):
    pass


class CardHeld(CardError):
    """send_card inside the Shabbat window (or with a failed check): the caller retries after `resume_at`."""

    def __init__(self, verdict: shabbat.Verdict):
        super().__init__(f"bot is silent: {verdict.code.value}: {verdict.reason}")
        self.verdict = verdict
        self.resume_at = verdict.resume_at


class CardSendError(CardError):
    """Telegram did not confirm the card. It may still be visible; its row is `send_failed` and never reused."""


class NotDelivered(Exception):
    """A CardBot raises this when it can PROVE the message did not leave (refused before the request, 4xx).
    Any other exception means "unknown": the message may be on the approver's screen and is never repeated."""


class Sent(StrEnum):
    YES = "yes"
    NO = "no"            # proven: nothing left (held by Shabbat, or the bot said NotDelivered)
    UNKNOWN = "unknown"  # the call failed in a way that may still have delivered it


@dataclass(frozen=True)
class MediaPreview:
    kind: str       # "photo" | "video"
    source: str     # local path or URL of the asset the approval hash covers


@dataclass(frozen=True)
class Button:
    text: str
    data: str       # callback_data, at most 64 bytes


Keyboard = tuple[tuple[Button, ...], ...]


class CardBot(Protocol):
    """What the cards need from Telegram. The gateway implements it; tests use a fake."""

    def send_previews(self, chat_id: int, previews: Sequence[MediaPreview]) -> list[int]:
        """Send up to 10 previews as one album (a single item as a single message); return message ids."""

    def send_message(self, chat_id: int, text: str, *, keyboard: Keyboard | None = None,
                     reply_to: int | None = None) -> int:
        """Send plain text (no parse_mode); return the message id."""

    def clear_keyboard(self, chat_id: int, message_id: int) -> None: ...

    def answer_callback(self, query_id: str, text: str, *, alert: bool = False) -> None: ...


@dataclass(frozen=True)
class CuratorRequest:
    """An approver's change request. `key` is the card nonce: the queue must treat a repeat of it as the same
    request, because a request whose submit() raised is submitted again by tick()."""
    key: str
    tenant_slug: str
    slot_id: str
    slot_version: int
    content_hash: str
    action: Action
    instruction: str
    attachments: tuple[str, ...]
    requested_by: str


class CuratorQueue(Protocol):
    def submit(self, request: CuratorRequest) -> None: ...


@dataclass(frozen=True)
class CardCallback:
    query_id: str
    from_id: int
    chat_id: int
    data: str


@dataclass(frozen=True)
class CardInput:
    """A message from an approver that may answer an edit/replace/move prompt."""
    from_id: int
    chat_id: int
    text: str = ""
    attachments: tuple[str, ...] = ()   # opaque references to media the approver sent (ingress raw_ref)


@dataclass(frozen=True)
class Handled:
    outcome: Outcome
    card_id: str | None = None
    state: CardState | None = None
    resume_at: datetime | None = None


@dataclass
class TickReport:
    reminded: int = 0
    expired: int = 0
    notified: int = 0
    resubmitted: int = 0
    superseded: int = 0
    held: int = 0

    def __str__(self) -> str:
        return " ".join(f"{key}={value}" for key, value in vars(self).items())


class Card(Model):
    card_id: str
    tenant_slug: str
    slot_id: str
    slot_version: int
    content_hash: str
    nonce: str
    bot_id: str
    chat_id: int
    recipient_tg_user_id: int
    language: str
    state: CardState
    pending_action: Action | None
    requested_action: Action | None
    expires_at: datetime
    created_at: datetime
    preview_message_ids: list[int]
    card_message_id: int | None
    reminder_claimed_at: datetime | None
    expiry_notice_claimed_at: datetime | None
    resolved_at: datetime | None
    resolved_by: str | None
    instruction: str | None
    attachments: list[str]
    curator_submitted_at: datetime | None

    @property
    def short_id(self) -> str:
        return self.content_hash[:6]


def _card(row: Any) -> Card:
    data = dict(row)
    data["preview_message_ids"] = json.loads(data["preview_message_ids"])
    data["attachments"] = json.loads(data["attachments"])
    return Card.model_validate(data)


# --- texts -------------------------------------------------------------------------------------------------

TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "head": "{tenant} · {kind} · {when}", "channels": "Channels: {names}", "media": "Media: {count}",
        "media_for": "Media {names}: {numbers}",
        "text": "Text:", "text_for": "Text {names}:", "no_text": "(no text)",
        "text_above": "(too long for this card, the whole text is in the messages above, {count} characters)",
        "deadline": "#{id} · answer needed before {when}",
        "kind_post": "post", "kind_carousel": "carousel", "kind_reel": "reel", "kind_story": "story",
        "b_approve": "Approve", "b_edit": "Edit text", "b_replace": "Replace media", "b_move": "Move",
        "b_cancel": "Do not publish",
        "ack_approved": "Approved.", "ack_rejected": "Cancelled.", "ack_awaiting": "Waiting for your text.",
        "ack_requested": "Sent to the curator.", "ack_already": "Already handled.", "ack_expired": "This card has expired.",
        "ack_stale": "This card is outdated, wait for the new one.", "ack_denied": "Only the assigned approver can do this.",
        "ack_bad_input": "Send the text or the media in one message.",
        "approved": "Approved #{id}. It goes out {when} to {names}.",
        "rejected": "Cancelled #{id}. It will not be published.",
        "prompt_edit": "Write what to change.", "prompt_replace": "Send the replacement or say what to replace.",
        "prompt_move": "Write the new time.",
        "requested": "Got it. The curator prepares a new version, a new card will come. #{id}",
        "reminder": "Reminder: the {kind} for {when} still waits for your answer. #{id}",
        "expired": "Not published: no approval before {when}. #{id}",
        "superseded": "Card #{id} is no longer valid.",
    },
    "ru": {
        "head": "{tenant} · {kind} · {when}", "channels": "Каналы: {names}", "media": "Медиа: {count}",
        "media_for": "Медиа {names}: {numbers}",
        "text": "Текст:", "text_for": "Текст {names}:", "no_text": "(без текста)",
        "text_above": "(не влезает в карточку, весь текст в сообщениях выше, {count} знаков)",
        "deadline": "#{id} · ответ нужен до {when}",
        "kind_post": "пост", "kind_carousel": "карусель", "kind_reel": "рилс", "kind_story": "сторис",
        "b_approve": "Одобрить", "b_edit": "Поправить текст", "b_replace": "Заменить медиа", "b_move": "Другое время",
        "b_cancel": "Не публиковать",
        "ack_approved": "Одобрено.", "ack_rejected": "Отменено.", "ack_awaiting": "Жду твой текст.",
        "ack_requested": "Отдал куратору.", "ack_already": "Уже обработано.", "ack_expired": "Срок карточки вышел.",
        "ack_stale": "Карточка устарела, жди новую.", "ack_denied": "Одобрять посты может только назначенный человек.",
        "ack_bad_input": "Пришли текст или медиа одним сообщением.",
        "approved": "Одобрено #{id}. Выйдет {when} в {names}.",
        "rejected": "Отменено #{id}. Не публикую.",
        "prompt_edit": "Напиши, что поменять.", "prompt_replace": "Пришли замену или напиши, что заменить.",
        "prompt_move": "Напиши новое время.",
        "requested": "Принял. Куратор готовит новую версию, придёт новая карточка. #{id}",
        "reminder": "Напоминание: {kind} на {when} ждёт твоего ответа. #{id}",
        "expired": "Не вышло: нет ок до {when}. #{id}",
        "superseded": "Карточка #{id} больше не действует.",
    },
    "uk": {
        "head": "{tenant} · {kind} · {when}", "channels": "Канали: {names}", "media": "Медіа: {count}",
        "media_for": "Медіа {names}: {numbers}",
        "text": "Текст:", "text_for": "Текст {names}:", "no_text": "(без тексту)",
        "text_above": "(не вміщується в картку, весь текст у повідомленнях вище, {count} знаків)",
        "deadline": "#{id} · відповідь потрібна до {when}",
        "kind_post": "пост", "kind_carousel": "карусель", "kind_reel": "рілс", "kind_story": "сторіс",
        "b_approve": "Схвалити", "b_edit": "Виправити текст", "b_replace": "Замінити медіа", "b_move": "Інший час",
        "b_cancel": "Не публікувати",
        "ack_approved": "Схвалено.", "ack_rejected": "Скасовано.", "ack_awaiting": "Чекаю на твій текст.",
        "ack_requested": "Передано куратору.", "ack_already": "Вже оброблено.", "ack_expired": "Термін картки минув.",
        "ack_stale": "Картка застаріла, чекай на нову.", "ack_denied": "Схвалювати пости може лише призначена людина.",
        "ack_bad_input": "Надішли текст або медіа одним повідомленням.",
        "approved": "Схвалено #{id}. Вийде {when} у {names}.",
        "rejected": "Скасовано #{id}. Не публікую.",
        "prompt_edit": "Напиши, що змінити.", "prompt_replace": "Надішли заміну або напиши, що замінити.",
        "prompt_move": "Напиши новий час.",
        "requested": "Прийняла. Куратор готує нову версію, прийде нова картка. #{id}",
        "reminder": "Нагадування: {kind} на {when} чекає на твою відповідь. #{id}",
        "expired": "Не вийшло: немає ок до {when}. #{id}",
        "superseded": "Картка #{id} більше не діє.",
    },
}
WEEKDAYS = {"en": "Mon Tue Wed Thu Fri Sat Sun".split(), "ru": "пн вт ср чт пт сб вс".split(),
            "uk": "пн вт ср чт пт сб нд".split()}
NETWORKS = {"fb_page": "Facebook", "ig": "Instagram", "tg_channel": "Telegram", "yt": "YouTube",
            "tiktok": "TikTok", "linkedin": "LinkedIn"}


def _lang(language: str) -> str:
    return language if language in TEXTS else "en"


def _t(language: str, key: str, **values: Any) -> str:
    return TEXTS[_lang(language)][key].format(**values)


def _when(moment: datetime, tenant: Tenant, language: str) -> str:
    local = moment.astimezone(ZoneInfo(tenant.timezone))
    city = tenant.timezone.rsplit("/", 1)[-1].replace("_", " ")
    return f"{WEEKDAYS[_lang(language)][local.weekday()]} {local:%d.%m %H:%M} {city}"


def _kind(slot: Slot) -> str:
    several = any(len(slot.for_channel(c).media_ids) > 1 for c in slot.channel_ids)
    return "carousel" if slot.kind == "post" and several else slot.kind.value


def _keyboard(nonce: str, language: str) -> Keyboard:
    def button(action: Action) -> Button:
        return Button(_t(language, f"b_{action.value}"), f"cf1:{CODE_OF[action]}:{nonce}")

    return ((button(Action.APPROVE),), (button(Action.EDIT), button(Action.REPLACE)),
            (button(Action.MOVE), button(Action.CANCEL)))


def layout(tenant: Tenant, slot: Slot, assets: Sequence[Any], card_id_short: str, language: str) -> tuple[str, list[str]]:
    """(card text, messages to send before the card). One block per distinct channel text, so the approver sees which
    channel carries which words, and one media line per distinct channel list when they differ: the numbers are the
    order of the previews (every file of the slot, as `Slot.all_media_ids`). A text that does not fit the
    4096 limit is sent whole in the messages before the card and the card points to them: the approval covers the
    whole text and the approver must be able to read all of it."""
    networks = {c.id: NETWORKS.get(c.type, c.id) for c in tenant.channels}
    labels = [networks[c] for c in slot.channel_ids]
    if len(set(labels)) != len(labels):   # two pages of one network: tell them apart by id
        labels = list(slot.channel_ids)
    by_channel = dict(zip(slot.channel_ids, labels))
    head = [_t(language, "head", tenant=tenant.name, kind=_t(language, f"kind_{_kind(slot)}"),
               when=_when(slot.at, tenant, language)),
            _t(language, "channels", names=", ".join(by_channel[c] for c in slot.channel_ids))]
    if assets:
        head.append(_t(language, "media", count=len(assets)))
    foot = _t(language, "deadline", id=card_id_short, when=_when(slot.at, tenant, language))
    groups: dict[str, list[str]] = {}
    lists: dict[tuple[str, ...], list[str]] = {}
    for channel_id in slot.channel_ids:
        own = slot.for_channel(channel_id)
        groups.setdefault(own.caption, []).append(by_channel[channel_id])
        lists.setdefault(tuple(own.media_ids), []).append(by_channel[channel_id])
    if len(lists) > 1:
        number = {asset_id: n for n, asset_id in enumerate(slot.all_media_ids, 1)}
        head += [_t(language, "media_for", names=", ".join(names),
                    numbers=", ".join(f"№{number[a]}" for a in media_ids) or "0") for media_ids, names in lists.items()]
    overhead = len("\n".join([*head, foot])) + 80 * len(groups)
    budget = max(200, (TELEGRAM_TEXT_LIMIT - overhead) // len(groups))
    body, before = [], []
    for text, names in groups.items():
        title = _t(language, "text") if len(groups) == 1 else _t(language, "text_for", names=", ".join(names))
        if len(text) > budget:
            before += _chunks(f"{title}\n{text}")
            body.append(f"{title}\n{_t(language, 'text_above', count=len(text))}")
        else:
            body.append(f"{title}\n{text or _t(language, 'no_text')}")
    return "\n".join([*head, "", *body, "", foot]), before


def render(tenant: Tenant, slot: Slot, assets: Sequence[Any], card_id_short: str, language: str) -> str:
    return layout(tenant, slot, assets, card_id_short, language)[0]


def _chunks(text: str) -> list[str]:
    return [text[i:i + SPILL_CHUNK] for i in range(0, len(text), SPILL_CHUNK)]


# --- the service ---------------------------------------------------------------------------------------------

class Cards:
    """Approval cards of one bot. `clock` is injected so tests (and the Shabbat vectors) control time."""

    def __init__(self, store: Store, tenants: Mapping[str, Tenant], bot: CardBot, curator: CuratorQueue, *,
                 bot_id: str, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store, self.tenants, self.bot, self.curator = store, tenants, bot, curator
        self.bot_id, self.clock = bot_id, clock

    # --- sending -------------------------------------------------------------------------------------------

    def send_card(self, tenant_slug: str, slot_id: str, to: Member) -> Card:
        """Show the slot as it is now to one approver. Raises CardHeld in the Shabbat window, CardError when the
        card must not exist (stranger, past slot, foreign bot), CardSendError when Telegram did not confirm."""
        tenant = self._tenant(tenant_slug)
        now = self.clock()
        verdict = self._quiet(tenant, now)
        if not verdict.allowed:
            raise CardHeld(verdict)
        if to.tenant_slug != tenant_slug or not self.store.is_approver(tenant_slug, f"tg:{to.tg_user_id}"):
            raise CardError(f"member {to.id} is not an approver of tenant {tenant_slug}")
        if tenant_slug not in self.store.get_bot(self.bot_id).tenant_slugs:
            raise CardError(f"bot {self.bot_id} does not serve tenant {tenant_slug}")
        # An approval whose content changed silently is dead; reset it now, or the card would be called "approved
        # elsewhere" at its first press and the approver could never renew it.
        slot = self.store.check_approval(self.store.get_slot(tenant_slug, slot_id))
        if slot.cancelled or slot.missed:
            raise CardError("slot is cancelled or missed")
        if slot.at <= now:
            raise CardError("slot time has passed; a card would expire at once")
        challenge = self.store.issue_approval_nonce(tenant_slug, slot_id, expires_at=slot.at, at=now)
        # Render from a read taken after the nonce: a version that moved in between must not show old words
        # under a new hash. The nonce stays bound to the hash, so the approval itself is safe either way.
        slot = self.store.get_slot(tenant_slug, slot_id)
        if slot.version != challenge.slot_version:
            raise CardError("slot changed while the card was prepared; send it again")
        assets = self.store.media(slot)
        card = Card(card_id=new_id(), tenant_slug=tenant_slug, slot_id=slot_id, slot_version=slot.version,
                    content_hash=challenge.content_hash, nonce=challenge.nonce, bot_id=self.bot_id,
                    chat_id=to.tg_user_id, recipient_tg_user_id=to.tg_user_id, language=to.language,
                    state=CardState.PENDING, pending_action=None, requested_action=None,
                    expires_at=challenge.expires_at, created_at=now, preview_message_ids=[], card_message_id=None,
                    reminder_claimed_at=None, expiry_notice_claimed_at=None, resolved_at=None, resolved_by=None,
                    instruction=None, attachments=[], curator_submitted_at=None)
        self._insert(card)   # journal before the first Telegram call
        text, before = layout(tenant, slot, assets, card.short_id, to.language)
        previews = [MediaPreview(a.kind, a.source) for a in assets]
        preview_ids: list[int] = []
        try:
            for start in range(0, len(previews), MAX_PREVIEWS):   # every file the approval covers, albums of 10
                self._gate(tenant)
                preview_ids += self.bot.send_previews(card.chat_id, previews[start:start + MAX_PREVIEWS])
            for chunk in before:                                    # the whole text, when the card cannot hold it
                self._gate(tenant)
                preview_ids.append(self.bot.send_message(card.chat_id, chunk))
            self._gate(tenant)
            message_id = self.bot.send_message(card.chat_id, text, keyboard=_keyboard(card.nonce, to.language))
        except Exception as exc:
            self._sql("UPDATE approval_card SET state='send_failed',preview_message_ids=? "
                      "WHERE card_id=? AND state='pending'", json.dumps(preview_ids), card.card_id)
            if isinstance(exc, CardHeld):   # the window opened halfway: no buttons went out, the caller resumes later
                self.store.event(tenant_slug, "card_send_held", slot_id=slot_id,
                                 details={"card_id": card.card_id, "resume_at": utc_text(exc.resume_at) if exc.resume_at else None})
                raise
            self.store.event(tenant_slug, "card_send_failed", slot_id=slot_id,
                             details={"card_id": card.card_id, "error": repr(exc)})
            raise CardSendError(f"Telegram did not confirm card {card.card_id}: {exc!r}") from exc
        self._sql("UPDATE approval_card SET state='open',preview_message_ids=?,card_message_id=? "
                  "WHERE card_id=? AND state='pending'", json.dumps(preview_ids), message_id, card.card_id)
        self.store.event(tenant_slug, "card_sent", slot_id=slot_id,
                         details={"card_id": card.card_id, "to": f"tg:{to.tg_user_id}", "hash": card.content_hash})
        # The newest card per slot and approver wins; an older one would only confuse the approver.
        self._close_others(card, "AND recipient_tg_user_id=? AND rowid<(SELECT rowid FROM approval_card WHERE card_id=?)",
                           (card.recipient_tg_user_id, card.card_id))
        return self._get(card.card_id)

    # --- button presses ------------------------------------------------------------------------------------

    def handle_callback(self, callback: CardCallback) -> Handled:
        now = self.clock()
        match = CALLBACK.fullmatch(callback.data)
        if match is None:
            return Handled(Outcome.BAD_DATA)
        action = CODES[match[1]]
        card = self._by_nonce(match[2])
        tenant = self.tenants.get(card.tenant_slug) if card else None
        if card is None or tenant is None or card.bot_id != self.bot_id or card.chat_id != callback.chat_id:
            return Handled(Outcome.UNKNOWN_CARD)   # forged or foreign: no reply that could confirm a nonce exists
        verdict = self._quiet(tenant, now)
        if not verdict.allowed:
            return Handled(Outcome.HELD, card.card_id, card.state, verdict.resume_at)
        actor = f"tg:{callback.from_id}"
        if not self.store.is_approver(card.tenant_slug, actor):
            self.store.event(card.tenant_slug, "card_denied", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "actor": actor, "action": action.value})
            self._answer(card, callback.query_id, "ack_denied", alert=True)
            return Handled(Outcome.NOT_APPROVER, card.card_id, card.state)
        if card.state in FINAL:
            return self._repeat(card, callback)
        settled = self._settled(card, now)
        if settled is not None:
            return self._settle(card, tenant, settled, callback, now)
        if action == Action.APPROVE:
            return self._approve(card, tenant, callback, actor, now)
        if action == Action.CANCEL:
            return self._cancel(card, tenant, callback, actor, now)
        return self._await_input(card, action, callback)

    def _repeat(self, card: Card, callback: CardCallback) -> Handled:
        """A press on a finished card: answer, change nothing, send nothing else."""
        if card.state == CardState.EXPIRED:
            self._answer(card, callback.query_id, "ack_expired")
            return Handled(Outcome.EXPIRED, card.card_id, card.state)
        if card.state in (CardState.SUPERSEDED, CardState.SEND_FAILED):
            self._answer(card, callback.query_id, "ack_stale")
            return Handled(Outcome.STALE, card.card_id, card.state)
        self._answer(card, callback.query_id, "ack_already")
        return Handled(Outcome.ALREADY_HANDLED, card.card_id, card.state)

    def _settled(self, card: Card, now: datetime) -> tuple[CardState, str | None] | None:
        """Has the world already decided this live card? (state, approver) or None.

        A spent nonce comes first: an approval recorded before the card was updated (a crash, a racing press) is a
        fact, whatever the clock says now."""
        spent = self.store.db.execute("SELECT actor FROM approval WHERE tenant_slug=? AND nonce=?",
                                      (card.tenant_slug, card.nonce)).fetchone()
        if spent is not None:
            return CardState.APPROVED, spent["actor"]
        if now >= card.expires_at:
            return CardState.EXPIRED, None
        slot = self.store.get_slot(card.tenant_slug, card.slot_id)
        if (slot.cancelled or slot.missed or slot.version != card.slot_version
                or slot.approved_version == slot.version):   # edited, cancelled, or approved by someone else
            return CardState.SUPERSEDED, None
        return None

    def _settle(self, card: Card, tenant: Tenant, settled: tuple[CardState, str | None], callback: CardCallback,
                now: datetime) -> Handled:
        state, actor = settled
        if self._move(card, state, frm=LIVE, now=now, actor=actor):
            if state == CardState.APPROVED:   # this press repairs the card, so it also owes the approver the answer
                return self._approved(card, tenant, callback)
            self._clear(card)
        return self._repeat(self._get(card.card_id), callback)

    def _approve(self, card: Card, tenant: Tenant, callback: CardCallback, actor: str, now: datetime) -> Handled:
        try:
            # No fixed `at`: the store reads the clock at its atomic step, after hashing and the writer lock, so a
            # card that expired while this press waited is refused and the journal shows when it was really given.
            self.store.approve(card.tenant_slug, card.slot_id, actor=actor, via=Via.BOT, nonce=card.nonce,
                               clock=self.clock)
        except ApprovalDenied:
            self._answer(card, callback.query_id, "ack_denied", alert=True)
            return Handled(Outcome.NOT_APPROVER, card.card_id, card.state)
        except ApprovalError as exc:
            # Expired, spent by a racing press, or the slot moved under us. Classify from the facts, not the text.
            self.store.event(card.tenant_slug, "card_refused", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "error": str(exc)})
            now = self.clock()   # the wait may have crossed the deadline; classify on the clock of this moment
            settled = self._settled(card, now) or (CardState.SUPERSEDED, None)
            return self._settle(card, tenant, settled, callback, now)
        if not self._move(card, CardState.APPROVED, frm=LIVE, now=now, actor=actor):
            # A racing handler closed this card (say, an edit request) between the check and the approval. The
            # approval stands: this approver pressed Approve on exactly this content. The journal says so.
            self.store.event(card.tenant_slug, "card_approved_after_close", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "state": self._get(card.card_id).state.value})
            return self._repeat(self._get(card.card_id), callback)   # a racing press of this card settled it first
        return self._approved(card, tenant, callback)

    def _approved(self, card: Card, tenant: Tenant, callback: CardCallback) -> Handled:
        self._answer(card, callback.query_id, "ack_approved")
        self._clear(card)
        slot = self.store.get_slot(card.tenant_slug, card.slot_id)
        names = ", ".join(NETWORKS.get(tenant.channel(c).type, c) for c in slot.channel_ids)
        self._say(card, "approved", id=card.short_id, names=names, when=_when(slot.at, tenant, card.language))
        self._close_others(card, "AND slot_version=?", (card.slot_version,), reason="approved by another approver")
        return Handled(Outcome.APPROVED, card.card_id, CardState.APPROVED)

    def _cancel(self, card: Card, tenant: Tenant, callback: CardCallback, actor: str, now: datetime) -> Handled:
        # Cancel the slot first: repeating it is harmless, whereas a card marked rejected over a live slot is not.
        # Only the version this card showed: a revision made meanwhile is not the approver's to cancel.
        try:
            self.store.cancel(card.tenant_slug, card.slot_id, expected_version=card.slot_version)
        except ApprovalError:
            now = self.clock()
            return self._settle(card, tenant, self._settled(card, now) or (CardState.SUPERSEDED, None), callback, now)
        if not self._move(card, CardState.REJECTED, frm=LIVE, now=now, actor=actor):
            return self._repeat(self._get(card.card_id), callback)
        self._answer(card, callback.query_id, "ack_rejected")
        self._clear(card)
        self._say(card, "rejected", id=card.short_id)
        self._close_others(card, "AND slot_version=?", (card.slot_version,), reason="cancelled by another approver")
        return Handled(Outcome.REJECTED, card.card_id, CardState.REJECTED)

    def _await_input(self, card: Card, action: Action, callback: CardCallback) -> Handled:
        if card.state == CardState.AWAITING and card.pending_action == action:
            self._answer(card, callback.query_id, "ack_awaiting")
            return Handled(Outcome.ALREADY_HANDLED, card.card_id, card.state)
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            # One open question per approver and chat, so the next text has exactly one meaning.
            self.store.db.execute("""UPDATE approval_card SET state='open',pending_action=NULL
                WHERE bot_id=? AND chat_id=? AND recipient_tg_user_id=? AND state='awaiting' AND card_id<>?""",
                                  (card.bot_id, card.chat_id, card.recipient_tg_user_id, card.card_id))
            moved = self.store.db.execute("""UPDATE approval_card SET state='awaiting',pending_action=?
                WHERE card_id=? AND state IN ('pending','open','awaiting')""", (action.value, card.card_id)).rowcount
        if not moved:
            return self._repeat(self._get(card.card_id), callback)
        self._answer(card, callback.query_id, "ack_awaiting")
        self._say(card, f"prompt_{action.value}")
        return Handled(Outcome.AWAITING_INPUT, card.card_id, CardState.AWAITING)

    # --- the approver's answer to a prompt -----------------------------------------------------------------

    def handle_input(self, message: CardInput) -> Handled:
        """The approver wrote the text after pressing Edit/Replace/Move. NO_CARD means "not for us": the gateway
        treats the message as ordinary input. The change goes to the curator; this module never edits the slot."""
        now = self.clock()
        row = self.store.db.execute("""SELECT * FROM approval_card WHERE bot_id=? AND chat_id=?
            AND recipient_tg_user_id=? AND state='awaiting' ORDER BY rowid DESC LIMIT 1""",
                                    (self.bot_id, message.chat_id, message.from_id)).fetchone()
        tenant = self.tenants.get(row["tenant_slug"]) if row else None
        if row is None or tenant is None:
            return Handled(Outcome.NO_CARD)
        card = _card(row)
        verdict = self._quiet(tenant, now)
        if not verdict.allowed:
            return Handled(Outcome.HELD, card.card_id, card.state, verdict.resume_at)
        actor = f"tg:{message.from_id}"
        if not self.store.is_approver(card.tenant_slug, actor):
            self.store.event(card.tenant_slug, "card_denied", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "actor": actor, "action": "input"})
            self._say(card, "ack_denied")
            return Handled(Outcome.NOT_APPROVER, card.card_id, card.state)
        settled = self._settled(card, now)
        if settled is not None:
            state = settled[0]
            if self._move(card, state, frm=LIVE, now=now, actor=settled[1]):
                self._clear(card)
            self._say(card, {CardState.EXPIRED: "ack_expired", CardState.APPROVED: "ack_already"}.get(state, "ack_stale"))
            return Handled({CardState.EXPIRED: Outcome.EXPIRED, CardState.APPROVED: Outcome.ALREADY_HANDLED}.get(
                state, Outcome.STALE), card.card_id, state)
        text = message.text.strip()
        if (not text and not message.attachments) or len(text) > MAX_INSTRUCTION:
            self._say(card, "ack_bad_input")
            return Handled(Outcome.BAD_INPUT, card.card_id, card.state)
        # Journal first: the request is on the card before the curator hears of it.
        if not self._move(card, CardState.REQUESTED, frm=(CardState.AWAITING,), now=now, actor=actor,
                          requested_action=card.pending_action.value, instruction=text or None,
                          attachments=json.dumps(list(message.attachments))):
            return Handled(Outcome.ALREADY_HANDLED, card.card_id, self._get(card.card_id).state)
        card = self._get(card.card_id)
        self._clear(card)
        self._say(card, "requested", id=card.short_id)
        self._close_others(card, "AND slot_version=?", (card.slot_version,), reason="change requested by another approver")
        self._submit(card)
        return Handled(Outcome.REQUESTED, card.card_id, CardState.REQUESTED)

    def _submit(self, card: Card) -> bool:
        try:
            self._gate(self.tenants.get(card.tenant_slug))   # the curator is automation: not inside the window
        except CardHeld:
            return False                                      # stays `requested`; tick submits it after the window
        request = CuratorRequest(key=card.nonce, tenant_slug=card.tenant_slug, slot_id=card.slot_id,
                                 slot_version=card.slot_version, content_hash=card.content_hash,
                                 action=card.requested_action, instruction=card.instruction or "",
                                 attachments=tuple(card.attachments), requested_by=card.resolved_by or "")
        try:
            self.curator.submit(request)
        except Exception as exc:
            self.store.event(card.tenant_slug, "card_curator_failed", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "error": repr(exc)})
            return False
        self._sql("UPDATE approval_card SET curator_submitted_at=? WHERE card_id=? AND curator_submitted_at IS NULL",
                  utc_text(self.clock()), card.card_id)
        return True

    # --- the clock: expiry, reminder, curator retry --------------------------------------------------------

    def tick(self) -> TickReport:
        """Run every minute or so. State changes are always recorded; messages go out only outside Shabbat."""
        now = self.clock()
        report = TickReport()
        # Only this bot's cards: another bot's chats are unreachable through this token, and the one-shot flags
        # below are set before the message, so a foreign tick would burn a reminder that never arrives.
        rows = self.store.db.execute("""SELECT * FROM approval_card WHERE bot_id=? AND (state IN ('pending','open','awaiting')
            OR (state='expired' AND expiry_notice_claimed_at IS NULL)
            OR (state='requested' AND curator_submitted_at IS NULL)) ORDER BY rowid""", (self.bot_id,)).fetchall()
        for row in rows:
            card, tenant = _card(row), self.tenants.get(row["tenant_slug"])
            if tenant is None:
                continue
            if card.state in LIVE:
                settled = self._settled(card, now)
                if settled is not None and self._move(card, settled[0], frm=LIVE, now=now, actor=settled[1]):
                    card = self._get(card.card_id)
                    report.expired += card.state == CardState.EXPIRED
                    report.superseded += card.state == CardState.SUPERSEDED
            if not self._quiet(tenant, self.clock()).allowed:   # fresh: an earlier card of this loop took time
                report.held += 1
                continue
            if card.state == CardState.EXPIRED:
                report.notified += self._notify_expired(card, tenant)
            elif card.state in (CardState.SUPERSEDED, CardState.APPROVED):
                self._clear(card)
            elif card.state in (CardState.OPEN, CardState.AWAITING):
                report.reminded += self._remind(card, tenant, now)
            elif card.state == CardState.REQUESTED:
                report.resubmitted += self._submit(card)
        return report

    def _claim(self, card: Card, column: str, now: datetime) -> bool:
        """Set a one-shot flag before the message it guards. False: somebody already did."""
        return self._sql(f"UPDATE approval_card SET {column}=? WHERE card_id=? AND {column} IS NULL",
                         utc_text(now), card.card_id) == 1

    def _release(self, card: Card, column: str, claimed_at: datetime) -> None:
        """Give a one-shot flag back after PROOF that its message did not leave. Unknown results keep the flag."""
        self._sql(f"UPDATE approval_card SET {column}=NULL WHERE card_id=? AND {column}=?", card.card_id, utc_text(claimed_at))

    def _remind(self, card: Card, tenant: Tenant, now: datetime) -> bool:
        due = card.expires_at - REMINDER_BEFORE
        # A card sent inside the last 3 hours is its own reminder.
        if card.created_at >= due or now < due:
            return False
        if not self._quiet(tenant, due).allowed:
            # PLAN 5.1 / inventory BOT-4: a reminder that falls inside Shabbat is neither sent nor moved.
            if self._claim(card, "reminder_claimed_at", now):
                self.store.event(card.tenant_slug, "card_reminder_dropped", slot_id=card.slot_id,
                                 details={"card_id": card.card_id})
            return False
        if not self._claim(card, "reminder_claimed_at", now):
            return False
        self.store.event(card.tenant_slug, "card_reminded", slot_id=card.slot_id, details={"card_id": card.card_id})
        slot = self.store.get_slot(card.tenant_slug, card.slot_id)
        sent = self._say(card, "reminder", kind=_t(card.language, f"kind_{_kind(slot)}"),
                         when=_when(slot.at, tenant, card.language), id=card.short_id)
        if sent == Sent.NO:
            self._release(card, "reminder_claimed_at", now)
        return sent == Sent.YES

    def _notify_expired(self, card: Card, tenant: Tenant) -> bool:
        claimed_at = self.clock()
        if not self._claim(card, "expiry_notice_claimed_at", claimed_at):
            return False
        self.store.event(card.tenant_slug, "card_expiry_notified", slot_id=card.slot_id,
                         details={"card_id": card.card_id})
        self._clear(card)
        sent = self._say(card, "expired", when=_when(card.expires_at, tenant, card.language), id=card.short_id)
        if sent == Sent.NO:
            self._release(card, "expiry_notice_claimed_at", claimed_at)
        return sent == Sent.YES

    # --- internals -----------------------------------------------------------------------------------------

    def _tenant(self, slug: str) -> Tenant:
        try:
            return self.tenants[slug]
        except KeyError:
            raise CardError(f"unknown tenant {slug}") from None

    @staticmethod
    def _quiet(tenant: Tenant, now: datetime) -> shabbat.Verdict:
        """May the bot speak at `now`? Anything but a clean allow is a deny (PLAN 7.1 'Ошибка = запрет')."""
        try:
            return shabbat.check(now, tenant.shabbat_locations)
        except Exception as exc:
            return shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, f"{type(exc).__name__}: {exc}")

    def _gate(self, tenant: Tenant | None) -> None:
        """Called right before an outgoing step: the window is read again on the clock of this moment."""
        if tenant is None:
            raise CardHeld(shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, "tenant is not configured here"))
        verdict = self._quiet(tenant, self.clock())
        if not verdict.allowed:
            raise CardHeld(verdict)

    def _sql(self, sql: str, *params: Any) -> int:
        with self.store.db:
            return self.store.db.execute(sql, params).rowcount

    def _insert(self, card: Card) -> None:
        self._sql("""INSERT INTO approval_card(card_id,tenant_slug,slot_id,slot_version,content_hash,nonce,bot_id,
            chat_id,recipient_tg_user_id,language,state,expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  card.card_id, card.tenant_slug, card.slot_id, card.slot_version, card.content_hash, card.nonce,
                  card.bot_id, card.chat_id, card.recipient_tg_user_id, card.language, card.state.value,
                  utc_text(card.expires_at), utc_text(card.created_at))

    def _get(self, card_id: str) -> Card:
        return _card(self.store.db.execute("SELECT * FROM approval_card WHERE card_id=?", (card_id,)).fetchone())

    def _by_nonce(self, nonce: str) -> Card | None:
        row = self.store.db.execute("SELECT * FROM approval_card WHERE nonce=?", (nonce,)).fetchone()
        return _card(row) if row else None

    def _move(self, card: Card, to: CardState, *, frm: Sequence[CardState], now: datetime,
              actor: str | None = None, **columns: Any) -> bool:
        """The one atomic transition. False means another press or tick got there first."""
        sets: dict[str, Any] = {"state": to.value, "pending_action": None, **columns}
        if to in FINAL:
            sets |= {"resolved_at": utc_text(now), "resolved_by": actor}
        marks = ",".join("?" * len(frm))
        moved = self._sql(
            f"UPDATE approval_card SET {','.join(f'{k}=?' for k in sets)} WHERE card_id=? AND state IN ({marks})",
            *sets.values(), card.card_id, *[s.value for s in frm]) == 1
        if moved:
            self.store.event(card.tenant_slug, "card_resolved", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "state": to.value, "actor": actor})
        return moved

    def _close_others(self, card: Card, condition: str, params: tuple, reason: str = "newer card") -> None:
        """Supersede the other live cards of this slot that match `condition`, and tell their approvers."""
        rows = self.store.db.execute(
            f"SELECT * FROM approval_card WHERE tenant_slug=? AND slot_id=? AND card_id<>? {condition} "
            "AND state IN ('pending','open','awaiting')", (card.tenant_slug, card.slot_id, card.card_id, *params)).fetchall()
        for row in rows:
            other = _card(row)
            if self._move(other, CardState.SUPERSEDED, frm=LIVE, now=self.clock(), actor=reason):
                if other.bot_id == self.bot_id:   # a chat of another bot is not ours to write to; a press there is "stale"
                    self._clear(other)
                    self._say(other, "superseded", id=other.short_id)

    def _answer(self, card: Card, query_id: str, key: str, *, alert: bool = False) -> Sent:
        return self._ui(card, "answer_callback", lambda: self.bot.answer_callback(query_id, _t(card.language, key), alert=alert))

    def _clear(self, card: Card) -> Sent:
        if card.card_message_id is None:
            return Sent.NO
        return self._ui(card, "clear_keyboard", lambda: self.bot.clear_keyboard(card.chat_id, card.card_message_id))

    def _say(self, card: Card, key: str, **values: Any) -> Sent:
        text = _t(card.language, key, **values)
        return self._ui(card, "send_message", lambda: self.bot.send_message(card.chat_id, text, reply_to=card.card_message_id))

    def _ui(self, card: Card, what: str, call: Callable[[], Any]) -> Sent:
        """A message to the approver after the decision is recorded: its failure must not undo or repeat the
        decision. The window is read right before the call; a held call is dropped and journaled, not queued
        (the durable outbox with HOLD is CF-6, T2.1)."""
        try:
            self._gate(self.tenants.get(card.tenant_slug))
        except CardHeld as held:
            self.store.event(card.tenant_slug, "card_ui_held", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "call": what, "code": held.verdict.code.value})
            return Sent.NO
        try:
            call()
        except NotDelivered as exc:
            self.store.event(card.tenant_slug, "card_ui_not_delivered", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "call": what, "error": repr(exc)})
            return Sent.NO
        except Exception as exc:
            self.store.event(card.tenant_slug, "card_ui_error", slot_id=card.slot_id,
                             details={"card_id": card.card_id, "call": what, "error": repr(exc)})
            return Sent.UNKNOWN
        return Sent.YES
