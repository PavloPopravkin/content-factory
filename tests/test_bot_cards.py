"""Approval cards (PLAN-PLATFORM 5, 5.1, 7.1; T2.2): approve, edit, reject, expiry, double press, approver check,
reminder, Shabbat silence. A fake bot and a fake curator stand in for Telegram and the curator queue."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from content_factory import shabbat
from content_factory.bot import cards as cards_module
from content_factory.bot.cards import (Action, CardBot, CardCallback, CardHeld, CardInput, CardSendError,
                                       Cards, CardState, CuratorRequest, Outcome, render)
from content_factory.config import Channel
from content_factory.models import Asset, BotBinding, BotMode, Member, Role, Slot
from content_factory.storage import Store

BOT = "7001"
ZHENYA = 1001


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


class FakeBot:
    """Records every call; `fail` names the methods that raise (a Telegram outage)."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.messages: list[dict] = []
        self.fail: set[str] = set()
        self._next = 100

    def _id(self) -> int:
        self._next += 1
        return self._next

    def send_previews(self, chat_id, previews):
        if "send_previews" in self.fail:
            raise RuntimeError("telegram down")
        ids = [self._id() for _ in previews]
        self.calls.append(("previews", chat_id, list(previews), ids))
        return ids

    def send_message(self, chat_id, text, *, keyboard=None, reply_to=None):
        if "send_message" in self.fail:
            raise RuntimeError("telegram down")
        message = {"chat": chat_id, "text": text, "keyboard": keyboard, "reply_to": reply_to, "id": self._id()}
        self.messages.append(message)
        self.calls.append(("message", message))
        return message["id"]

    def clear_keyboard(self, chat_id, message_id):
        if "clear_keyboard" in self.fail:
            raise RuntimeError("telegram down")
        self.calls.append(("clear", chat_id, message_id))

    def answer_callback(self, query_id, text, *, alert=False):
        if "answer_callback" in self.fail:
            raise RuntimeError("telegram down")
        self.calls.append(("answer", query_id, text, alert))

    def answers(self) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "answer"]

    def cleared(self) -> list[int]:
        return [c[2] for c in self.calls if c[0] == "clear"]

    def texts(self) -> list[str]:
        return [m["text"] for m in self.messages]


class FakeCurator:
    """Dedupes on request.key, as the CuratorQueue contract requires."""

    def __init__(self):
        self.requests: dict[str, CuratorRequest] = {}
        self.submits = 0
        self.fail_next = 0

    def submit(self, request: CuratorRequest) -> None:
        self.submits += 1
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("curator queue unavailable")
        self.requests.setdefault(request.key, request)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class World:
    store: Store
    tenant: object
    bot: FakeBot
    curator: FakeCurator
    clock: Clock
    cards: Cards
    member: Member
    extra: dict = field(default_factory=dict)

    def slot(self, at: datetime, *, caption="Before and after: master bathroom", photos=2, channels=None) -> Slot:
        assets = []
        for _ in range(photos):
            asset = Asset(tenant_slug=self.tenant.slug, source=f"https://media.test/{uuid4().hex}.jpg", kind="photo")
            self.store.add_asset(asset)
            assets.append(asset)
        slot = Slot(tenant_slug=self.tenant.slug, at=at, kind="post", caption=caption, media_ids=[a.id for a in assets],
                    channel_ids=channels or sorted(c.id for c in self.tenant.channels))
        self.store.add_slot(slot)
        return slot

    def send(self, slot: Slot, member: Member | None = None):
        return self.cards.send_card(self.tenant.slug, slot.id, member or self.member)

    def press(self, card, action: Action, *, user: int = ZHENYA, chat: int | None = None, query: str = "q"):
        code = cards_module.CODE_OF[action]
        return self.cards.handle_callback(CardCallback(query, user, card.chat_id if chat is None else chat,
                                                       f"cf1:{code}:{card.nonce}"))

    def say(self, text: str = "", *, user: int = ZHENYA, attachments: tuple = ()):
        return self.cards.handle_input(CardInput(user, user, text, attachments))

    def state(self, card) -> CardState:
        return CardState(self.store.db.execute("SELECT state FROM approval_card WHERE card_id=?",
                                               (card.card_id,)).fetchone()[0])

    def approvals(self, slot: Slot):
        return self.store.approvals(slot.tenant_slug, slot.id)

    def events(self, name: str) -> list[dict]:
        return [json.loads(r[0]) for r in self.store.db.execute("SELECT details FROM event_log WHERE event=?", (name,))]


@pytest.fixture
def world(store, tenant, approver):
    # Two channels so the card has something to say "per channel".
    tenant.channels.append(Channel(id="demo-ig", type="ig", publisher="dry", external_id="ig-1", secret_ref="DEMO_IG",
                                   capabilities=["post", "carousel", "reel", "story"], active_publisher="factory"))
    store.register(tenant)
    store.bind_bot(BotBinding(bot_id=BOT, token_ref="CF_BOT_TOKEN", mode=BotMode.WEBHOOK, tenant_slugs=[tenant.slug],
                              secret_token_ref="CF_BOT_SECRET"))
    member = Member(tenant_slug=tenant.slug, tg_user_id=ZHENYA, role=Role.APPROVER, display_name="Zhenya", language="ru")
    store.add_member(member)
    bot, curator, clock = FakeBot(), FakeCurator(), Clock(utc(9, 9))   # Monday morning, far from any Shabbat
    return World(store, tenant, bot, curator, clock,
                 Cards(store, {tenant.slug: tenant}, bot, curator, bot_id=BOT, clock=clock), member)


def monday_slot(world) -> Slot:
    return world.slot(utc(9, 18))   # Monday 18:00Z, 9 hours after the clock


# --- the card -------------------------------------------------------------------------------------------------

def test_card_shows_previews_text_per_channel_and_five_buttons(world):
    slot = world.slot(utc(9, 18), photos=3)
    card = world.send(slot)
    kind, chat, previews, ids = world.bot.calls[0]
    assert (kind, chat) == ("previews", ZHENYA)
    assert [p.source for p in previews] == [a.source for a in world.store.media(slot)] and len(ids) == 3
    text = world.bot.texts()[0]
    assert "Telegram, Instagram" in text and "Before and after: master bathroom" in text
    assert f"#{card.content_hash[:6]}" in text and "пн 09.11 20:00 Kyiv" in text   # Kyiv is UTC+2 in November
    keyboard = world.bot.messages[0]["keyboard"]
    assert [b.text for row in keyboard for b in row] == ["Одобрить", "Поправить текст", "Заменить медиа",
                                                         "Другое время", "Не публиковать"]
    assert all(b.data.endswith(card.nonce) and len(b.data.encode()) <= 64 for row in keyboard for b in row)
    assert card.state == CardState.OPEN and card.card_message_id == world.bot.messages[0]["id"]
    assert card.preview_message_ids == ids


def test_nonce_is_bound_to_the_content_hash_and_expires_at_the_slot_time(world):
    slot = monday_slot(world)
    card = world.send(slot)
    row = world.store.db.execute("SELECT * FROM approval_nonce WHERE nonce=?", (card.nonce,)).fetchone()
    assert row["content_hash"] == card.content_hash == world.store.content_hash(slot)
    assert (row["slot_version"], datetime.fromisoformat(row["expires_at"])) == (1, slot.at) and card.expires_at == slot.at
    assert row["consumed_at"] is None


def test_long_media_list_is_capped_at_ten_previews_and_says_so(world):
    card = world.send(world.slot(utc(9, 18), photos=12))
    previews = world.bot.calls[0][2]
    assert len(previews) == 10
    assert "Медиа: 12 (показаны первые 10)" in world.bot.texts()[0]
    assert len(card.preview_message_ids) == 10


def test_text_is_plain_truncated_to_the_telegram_limit_and_never_cuts_the_identifying_lines(world):
    caption = "<b>*bold*</b> [x](y) " + "word " * 2000
    card = world.send(world.slot(utc(9, 18), caption=caption))
    text = world.bot.texts()[0]
    assert len(text) <= 4096 and "<b>*bold*</b> [x](y)" in text
    assert text.rstrip().endswith("ответ нужен до пн 09.11 20:00 Kyiv") and f"#{card.short_id}" in text


def test_two_pages_of_one_network_are_told_apart_by_channel_id(world):
    tenant = world.tenant.model_copy(deep=True)
    tenant.channels = [tenant.channels[0].model_copy(update={"id": "fb-a", "type": "fb_page", "publisher": "dry"}),
                       tenant.channels[0].model_copy(update={"id": "fb-b", "type": "fb_page", "publisher": "dry"})]
    slot = Slot(tenant_slug=tenant.slug, at=utc(9, 18), kind="post", channel_ids=["fb-a", "fb-b"], caption="Hi")
    assert "fb-a, fb-b" in render(tenant, slot, [], "abc123", "en")


@pytest.mark.parametrize("language, approve, deadline", [("uk", "Схвалити", "відповідь потрібна до"),
                                                        ("en", "Approve", "answer needed before"),
                                                        ("de", "Approve", "answer needed before")])
def test_card_speaks_the_language_of_the_member_with_english_as_fallback(world, language, approve, deadline):
    member = Member(tenant_slug=world.tenant.slug, tg_user_id=1002, role=Role.APPROVER, display_name="Ivanka",
                    language=language)
    world.store.add_member(member)
    world.store.add_approver(world.tenant.slug, "tg:1002")
    world.send(monday_slot(world), member)
    assert world.bot.messages[0]["keyboard"][0][0].text == approve and deadline in world.bot.texts()[0]


def test_only_an_approver_gets_a_card_and_only_for_a_future_slot_of_a_tenant_the_bot_serves(world):
    slot = monday_slot(world)
    stranger = Member(tenant_slug=world.tenant.slug, tg_user_id=2001, role=Role.CONTRIBUTOR, display_name="Ivanka",
                      language="uk")
    world.store.add_member(stranger)
    with pytest.raises(cards_module.CardError, match="not an approver"):
        world.send(slot, stranger)
    past = world.slot(utc(9, 8))
    with pytest.raises(cards_module.CardError, match="passed"):
        world.send(past)
    other = world.tenant.model_copy(deep=True)
    other.slug, other.channels = "other", [other.channels[0].model_copy(update={"id": "other-feed"})]
    world.store.register(other)
    world.store.add_approver("other", "tg:1001")
    foreign = Member(tenant_slug="other", tg_user_id=ZHENYA, role=Role.APPROVER, display_name="Zhenya", language="ru")
    world.store.add_member(foreign)
    other_slot = Slot(tenant_slug="other", at=utc(9, 18), kind="post", channel_ids=["other-feed"], caption="x")
    world.store.add_slot(other_slot)
    world.cards.tenants["other"] = other
    with pytest.raises(cards_module.CardError, match="does not serve"):   # the bot is bound to the first tenant only
        world.cards.send_card("other", other_slot.id, foreign)
    assert world.bot.calls == []


# --- approve, double press, who may press -------------------------------------------------------------------

def test_approve_records_the_actor_the_card_nonce_and_the_hash(world):
    slot = monday_slot(world)
    card = world.send(slot)
    result = world.press(card, Action.APPROVE, query="q1")
    assert (result.outcome, result.state) == (Outcome.APPROVED, CardState.APPROVED)
    [record] = world.approvals(slot)
    assert (record.actor, record.via.value, record.nonce, record.content_hash) == (
        f"tg:{ZHENYA}", "bot", card.nonce, card.content_hash)
    persisted = world.store.get_slot(slot.tenant_slug, slot.id)
    assert (persisted.approved_version, persisted.approved_hash) == (1, card.content_hash)
    assert world.bot.answers() == ["Одобрено."] and world.bot.cleared() == [card.card_message_id]
    assert "Одобрено #" in world.bot.texts()[-1] and "пн 09.11 20:00 Kyiv" in world.bot.texts()[-1]
    assert "Telegram, Instagram" in world.bot.texts()[-1]


def test_second_press_of_approve_does_nothing(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.press(card, Action.APPROVE, query="q1")
    sent = len(world.bot.calls)
    again = world.press(card, Action.APPROVE, query="q2")
    assert (again.outcome, again.state) == (Outcome.ALREADY_HANDLED, CardState.APPROVED)
    assert len(world.approvals(slot)) == 1 and world.bot.answers() == ["Одобрено.", "Уже обработано."]
    assert len(world.bot.calls) == sent + 1                    # only the answer to the spinner; no second message
    assert len(world.events("slot_approved")) == 1


def test_simultaneous_presses_approve_once(world):
    slot = monday_slot(world)
    card = world.send(slot)
    barrier = threading.Barrier(4)

    def press(index):
        with Store(world.store.path) as own:
            bot = FakeBot()
            service = Cards(own, world.cards.tenants, bot, world.curator, bot_id=BOT, clock=world.clock)
            barrier.wait()
            result = service.handle_callback(CardCallback(f"q{index}", ZHENYA, card.chat_id, f"cf1:a:{card.nonce}"))
            return result.outcome, bot

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(press, range(4)))
    outcomes = [outcome for outcome, _ in results]
    assert outcomes.count(Outcome.APPROVED) == 1 and outcomes.count(Outcome.ALREADY_HANDLED) == 3
    assert len(world.approvals(slot)) == 1 and world.state(card) == CardState.APPROVED
    # Exactly one press owes the approver the confirmation and the keyboard removal.
    assert sum(len(bot.messages) for _, bot in results) == 1 and sum(len(bot.cleared()) for _, bot in results) == 1


def test_a_nonce_spent_before_the_card_was_updated_is_repaired_not_approved_twice(world):
    slot = monday_slot(world)
    card = world.send(slot)
    # The crash window: Store.approve committed, the process died before the card row moved.
    world.store.approve(slot.tenant_slug, slot.id, actor=f"tg:{ZHENYA}", via="bot", nonce=card.nonce, at=world.clock())
    assert world.state(card) == CardState.OPEN
    result = world.press(card, Action.APPROVE)
    assert result.outcome == Outcome.APPROVED and world.state(card) == CardState.APPROVED
    assert len(world.approvals(slot)) == 1
    assert world.press(card, Action.APPROVE).outcome == Outcome.ALREADY_HANDLED


def test_a_card_whose_telegram_confirmation_was_lost_can_still_be_pressed(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.store.db.execute("UPDATE approval_card SET state='pending' WHERE card_id=?", (card.card_id,))
    world.store.db.commit()
    assert world.press(card, Action.APPROVE).outcome == Outcome.APPROVED   # the message did reach the approver


def test_press_from_a_non_approver_changes_nothing(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.store.add_approver("demo", "tg:3003")
    world.store.remove_approver("demo", "tg:3003")
    other = world.tenant.model_copy(deep=True)
    other.slug, other.channels = "other", [other.channels[0].model_copy(update={"id": "other-feed"})]
    world.store.register(other)
    world.store.add_approver("other", "tg:2002")
    for stranger in (9999, 3003, 2002):   # unknown, a removed approver, an approver of another tenant
        for action in Action:
            result = world.press(card, action, user=stranger, chat=card.chat_id)
            assert result.outcome == Outcome.NOT_APPROVER
    assert world.state(card) == CardState.OPEN and not world.approvals(slot)
    assert not world.store.get_slot(slot.tenant_slug, slot.id).cancelled
    assert world.bot.answers() == ["Одобрять посты может только назначенный человек."] * 15
    assert all(c[3] for c in world.bot.calls if c[0] == "answer")           # shown as an alert
    assert len(world.events("card_denied")) == 15
    assert world.press(card, Action.APPROVE).outcome == Outcome.APPROVED       # the real approver is unaffected


def test_a_contributor_member_is_not_an_approver(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.store.add_member(Member(tenant_slug="demo", tg_user_id=2001, role=Role.CONTRIBUTOR, display_name="Ivanka",
                                  language="uk"))
    assert world.press(card, Action.APPROVE, user=2001).outcome == Outcome.NOT_APPROVER and not world.approvals(slot)


def test_a_demoted_approver_cannot_finish_a_prompt_either(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.press(card, Action.EDIT)
    world.store.remove_approver("demo", f"tg:{ZHENYA}")
    assert world.say("change it").outcome == Outcome.NOT_APPROVER
    assert world.state(card) == CardState.AWAITING and not world.curator.requests


def test_forged_foreign_or_misplaced_presses_are_ignored_without_a_word(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.bot.calls.clear()
    cases = [("not our data", Outcome.BAD_DATA), ("cf1:a:AAAAAAAAAAAAAAAA", Outcome.UNKNOWN_CARD),
             ("cf1:x:" + card.nonce, Outcome.BAD_DATA)]
    for data, expected in cases:
        assert world.cards.handle_callback(CardCallback("q", ZHENYA, card.chat_id, data)).outcome == expected
    wrong_chat = world.press(card, Action.APPROVE, chat=555)
    other_bot = Cards(world.store, world.cards.tenants, world.bot, world.curator, bot_id="7002", clock=world.clock)
    wrong_bot = other_bot.handle_callback(CardCallback("q", ZHENYA, card.chat_id, f"cf1:a:{card.nonce}"))
    assert wrong_chat.outcome == wrong_bot.outcome == Outcome.UNKNOWN_CARD
    assert world.bot.calls == [] and world.state(card) == CardState.OPEN and not world.approvals(slot)


def test_a_silent_change_of_the_content_voids_the_card(world):
    slot = monday_slot(world)
    card = world.send(slot)
    swapped = world.store.media(slot)[0]
    world.store.db.execute("UPDATE asset SET data=json_set(data,'$.source','https://media.test/other.jpg') WHERE id=?",
                           (swapped.id,))
    world.store.db.commit()
    result = world.press(card, Action.APPROVE)   # same slot version, different bytes behind it
    assert result.outcome == Outcome.STALE and not world.approvals(slot)
    assert world.state(card) == CardState.SUPERSEDED and world.events("card_refused")


# --- reject ------------------------------------------------------------------------------------------------

def test_cancel_cancels_the_slot_and_a_later_approve_does_nothing(world):
    slot = monday_slot(world)
    card = world.send(slot)
    result = world.press(card, Action.CANCEL)
    assert (result.outcome, world.state(card)) == (Outcome.REJECTED, CardState.REJECTED)
    assert world.store.get_slot(slot.tenant_slug, slot.id).cancelled
    assert world.bot.answers() == ["Отменено."] and "Не публикую" in world.bot.texts()[-1]
    assert world.press(card, Action.APPROVE).outcome == Outcome.ALREADY_HANDLED and not world.approvals(slot)
    assert world.press(card, Action.CANCEL).outcome == Outcome.ALREADY_HANDLED
    resolved = [e for e in world.events("card_resolved") if e["state"] == "rejected"]
    assert len(resolved) == 1 and resolved[0]["actor"] == f"tg:{ZHENYA}"


# --- edit via the curator --------------------------------------------------------------------------------------

def test_edit_goes_to_the_curator_and_a_new_version_gets_a_new_card(world):
    slot = monday_slot(world)
    old = world.send(slot)
    prompt = world.press(old, Action.EDIT)
    assert (prompt.outcome, world.state(old)) == (Outcome.AWAITING_INPUT, CardState.AWAITING)
    assert world.bot.texts()[-1] == "Напиши, что поменять."
    assert world.press(old, Action.EDIT).outcome == Outcome.ALREADY_HANDLED   # no second prompt
    assert world.bot.texts().count("Напиши, что поменять.") == 1

    result = world.say("убери локацию, клиент просил без неё")
    assert (result.outcome, world.state(old)) == (Outcome.REQUESTED, CardState.REQUESTED)
    assert world.curator.requests == {old.nonce: CuratorRequest(
        key=old.nonce, tenant_slug="demo", slot_id=slot.id, slot_version=1, content_hash=old.content_hash,
        action=Action.EDIT, instruction="убери локацию, клиент просил без неё", attachments=(),
        requested_by=f"tg:{ZHENYA}")}
    # The card module changed nothing in the slot and approved nothing.
    unchanged = world.store.get_slot(slot.tenant_slug, slot.id)
    assert (unchanged.version, unchanged.caption, unchanged.approved_version) == (1, slot.caption, None)
    assert old.card_message_id in world.bot.cleared() and "Принял" in world.bot.texts()[-1]
    assert world.press(old, Action.APPROVE).outcome == Outcome.ALREADY_HANDLED and not world.approvals(slot)

    # The curator revises the slot; the caller sends the new version. Old card is dead, new card works.
    world.store.revise(slot.tenant_slug, slot.id, caption="Before and after: master bathroom", at=slot.at)
    world.store.revise(slot.tenant_slug, slot.id, caption="Before and after, no location", at=slot.at)
    new = world.send(world.store.get_slot(slot.tenant_slug, slot.id))
    assert new.nonce != old.nonce and new.content_hash != old.content_hash and new.slot_version == 3
    assert f"#{new.short_id}" in world.bot.texts()[-1] and "no location" in world.bot.texts()[-1]
    assert world.press(old, Action.APPROVE).outcome == Outcome.ALREADY_HANDLED and not world.approvals(slot)
    assert world.press(new, Action.APPROVE).outcome == Outcome.APPROVED
    [record] = world.approvals(slot)
    assert (record.nonce, record.content_hash, record.slot_version) == (new.nonce, new.content_hash, 3)


def test_replace_and_move_use_the_same_road_and_media_can_be_attached(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.press(card, Action.REPLACE)
    assert world.bot.texts()[-1] == "Пришли замену или напиши, что заменить."
    assert world.say("", attachments=("raw:42", "raw:43")).outcome == Outcome.REQUESTED
    request = world.curator.requests[card.nonce]
    assert (request.action, request.instruction, request.attachments) == (Action.REPLACE, "", ("raw:42", "raw:43"))

    second = world.send(monday_slot(world))
    world.press(second, Action.MOVE)
    assert world.bot.texts()[-1] == "Напиши новое время."
    world.say("в среду в 12:00")
    assert world.curator.requests[second.nonce].action == Action.MOVE
    assert world.curator.requests[second.nonce].instruction == "в среду в 12:00"


def test_one_open_question_per_approver_so_the_next_text_has_one_meaning(world):
    first, second = world.send(monday_slot(world)), world.send(monday_slot(world))
    world.press(first, Action.EDIT)
    world.press(second, Action.MOVE)
    assert (world.state(first), world.state(second)) == (CardState.OPEN, CardState.AWAITING)
    world.say("tomorrow")
    assert list(world.curator.requests) == [second.nonce] and world.state(first) == CardState.OPEN
    switched = world.send(monday_slot(world))
    world.press(switched, Action.EDIT)
    world.press(switched, Action.MOVE)   # a different button on the same card replaces the question
    assert world.bot.texts()[-1] == "Напиши новое время."
    world.say("friday")
    assert world.curator.requests[switched.nonce].action == Action.MOVE


def test_text_that_answers_no_question_is_not_ours(world):
    world.send(monday_slot(world))
    assert world.say("hello").outcome == Outcome.NO_CARD and not world.curator.requests


def test_empty_or_oversized_text_asks_again_and_keeps_the_question_open(world):
    card = world.send(monday_slot(world))
    world.press(card, Action.EDIT)
    for text in ("   ", "x" * 2001):
        assert world.say(text).outcome == Outcome.BAD_INPUT
    assert world.state(card) == CardState.AWAITING and not world.curator.requests
    assert world.bot.texts()[-1] == "Пришли текст или медиа одним сообщением."


def test_a_request_the_curator_did_not_take_is_resubmitted_once_with_the_same_key(world):
    card = world.send(monday_slot(world))
    world.press(card, Action.EDIT)
    world.curator.fail_next = 1
    assert world.say("shorter").outcome == Outcome.REQUESTED       # journaled first; the approver is not told of the outage
    assert not world.curator.requests and world.events("card_curator_failed")
    assert world.cards.tick().resubmitted == 1
    assert list(world.curator.requests) == [card.nonce]
    assert world.cards.tick().resubmitted == 0 and world.curator.submits == 2


def test_the_approvers_other_cards_for_the_slot_close_when_one_decides(world):
    slot = monday_slot(world)
    second_member = Member(tenant_slug="demo", tg_user_id=1002, role=Role.APPROVER, display_name="Pavel", language="ru")
    world.store.add_member(second_member)
    world.store.add_approver("demo", "tg:1002")
    mine, theirs = world.send(slot), world.send(slot, second_member)
    world.press(mine, Action.APPROVE)
    assert world.state(theirs) == CardState.SUPERSEDED and theirs.card_message_id in world.bot.cleared()
    assert world.press(theirs, Action.APPROVE, user=1002).outcome == Outcome.STALE
    assert len(world.approvals(slot)) == 1


def test_resending_replaces_the_older_card_of_the_same_approver(world):
    slot = monday_slot(world)
    first = world.send(slot)
    second = world.send(slot)
    assert world.state(first) == CardState.SUPERSEDED and world.state(second) == CardState.OPEN
    assert first.card_message_id in world.bot.cleared()
    assert world.press(first, Action.APPROVE).outcome == Outcome.STALE and not world.approvals(slot)
    assert world.press(second, Action.APPROVE).outcome == Outcome.APPROVED


def test_a_failed_send_is_never_retried_blindly_and_leaves_no_live_card(world):
    slot = monday_slot(world)
    world.bot.fail = {"send_message"}
    with pytest.raises(CardSendError):
        world.send(slot)
    [row] = world.store.db.execute("SELECT state,card_message_id FROM approval_card").fetchall()
    assert tuple(row) == ("send_failed", None) and world.events("card_send_failed")
    world.bot.fail = set()
    card = world.send(slot)    # the caller decides to retry; it is a new card with a new nonce
    assert card.state == CardState.OPEN
    assert world.store.db.execute("SELECT COUNT(*) FROM approval_card WHERE nonce=?", (card.nonce,)).fetchone()[0] == 1
    assert world.press(card, Action.APPROVE).outcome == Outcome.APPROVED


def test_telegram_failing_after_the_decision_does_not_undo_it(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.bot.fail = {"answer_callback", "clear_keyboard", "send_message"}
    assert world.press(card, Action.APPROVE).outcome == Outcome.APPROVED
    assert len(world.approvals(slot)) == 1 and len(world.events("card_ui_error")) == 3


# --- expiry and reminder -------------------------------------------------------------------------------------

def test_no_answer_by_the_slot_time_expires_the_card_and_tells_the_approver_once(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.clock.now = slot.at - timedelta(seconds=1)
    assert world.cards.tick().expired == 0 and world.state(card) == CardState.OPEN
    world.clock.now = slot.at
    report = world.cards.tick()
    assert (report.expired, report.notified) == (1, 1) and world.state(card) == CardState.EXPIRED
    assert card.card_message_id in world.bot.cleared()
    assert world.bot.texts()[-1] == f"Не вышло: нет ок до пн 09.11 20:00 Kyiv. #{card.short_id}"
    count = len(world.bot.calls)
    assert world.cards.tick().notified == 0 and len(world.bot.calls) == count      # one line, ever
    result = world.press(card, Action.APPROVE)
    assert (result.outcome, result.state) == (Outcome.EXPIRED, CardState.EXPIRED) and not world.approvals(slot)
    assert world.bot.answers()[-1] == "Срок карточки вышел."


def test_a_press_at_the_slot_time_is_too_late_even_before_any_tick(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.clock.now = slot.at
    assert world.press(card, Action.APPROVE).outcome == Outcome.EXPIRED
    assert world.state(card) == CardState.EXPIRED and not world.approvals(slot)
    world.clock.now = slot.at + timedelta(minutes=1)
    assert world.cards.tick().notified == 1   # the notice is still owed and goes out once


def test_an_answer_text_after_the_deadline_is_refused(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.press(card, Action.EDIT)
    world.clock.now = slot.at + timedelta(minutes=5)
    assert world.say("too late").outcome == Outcome.EXPIRED and not world.curator.requests
    assert world.state(card) == CardState.EXPIRED and world.bot.texts()[-1] == "Срок карточки вышел."


def test_one_reminder_three_hours_before_the_slot_and_never_a_second(world):
    slot = monday_slot(world)            # slot 18:00Z, card sent 09:00Z, reminder due 15:00Z
    card = world.send(slot)
    world.clock.now = utc(9, 14, 59)
    assert world.cards.tick().reminded == 0
    world.clock.now = utc(9, 15)
    assert world.cards.tick().reminded == 1
    reminder = world.bot.messages[-1]
    assert reminder["text"] == f"Напоминание: карусель на пн 09.11 20:00 Kyiv ждёт твоего ответа. #{card.short_id}"
    assert reminder["reply_to"] == card.card_message_id
    for minute in (1, 30, 120):
        world.clock.now = utc(9, 15) + timedelta(minutes=minute)
        assert world.cards.tick().reminded == 0
    assert len(world.events("card_reminded")) == 1
    world.clock.now = slot.at
    world.cards.tick()
    assert len(world.events("card_reminded")) == 1


def test_a_card_sent_inside_the_last_three_hours_is_its_own_reminder(world):
    slot = monday_slot(world)
    world.clock.now = utc(9, 16)
    world.send(slot)
    world.clock.now = utc(9, 17)
    assert world.cards.tick().reminded == 0


def test_no_reminder_once_the_slot_is_decided_elsewhere(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.store.approve(slot.tenant_slug, slot.id, actor=f"tg:{ZHENYA}", via="cli", at=world.clock())
    world.clock.now = utc(9, 15)
    report = world.cards.tick()
    assert (report.reminded, report.superseded) == (0, 1) and world.state(card) == CardState.SUPERSEDED
    assert card.card_message_id in world.bot.cleared()
    other = world.send(world.slot(utc(9, 18)))   # a cancelled slot gets no reminder either
    world.store.cancel(other.tenant_slug, other.slot_id)
    world.clock.now = utc(9, 15, 30)
    assert world.cards.tick().reminded == 0


# --- Shabbat -------------------------------------------------------------------------------------------------

def window(world, at: datetime) -> shabbat.Verdict:
    verdict = shabbat.check(at, world.tenant.shabbat_locations)
    assert not verdict.allowed and verdict.code == shabbat.Code.IN_WINDOW, f"{at} is not inside the window"
    return verdict


def test_the_bot_does_not_send_a_card_inside_the_window(world):
    verdict = window(world, utc(7, 12))
    slot = world.slot(utc(8, 18))
    world.clock.now = utc(7, 12)
    with pytest.raises(CardHeld) as held:
        world.send(slot)
    assert held.value.resume_at == verdict.resume_at
    assert world.bot.calls == [] and world.store.db.execute("SELECT COUNT(*) FROM approval_card").fetchone()[0] == 0
    assert not world.store.db.execute("SELECT 1 FROM approval_nonce").fetchone()
    world.clock.now = verdict.resume_at
    assert world.send(slot).state == CardState.OPEN


def test_a_press_inside_the_window_is_neither_acted_on_nor_answered(world):
    slot = world.slot(utc(8, 18))
    world.clock.now = utc(6, 7)                       # Friday morning, before the window opens
    card = world.send(slot)
    verdict = window(world, utc(7, 12))
    world.clock.now = utc(7, 12)
    world.bot.calls.clear()
    for action in Action:
        result = world.press(card, action)
        assert (result.outcome, result.resume_at) == (Outcome.HELD, verdict.resume_at)
    assert world.bot.calls == [] and world.state(card) == CardState.OPEN and not world.approvals(slot)
    world.clock.now = verdict.resume_at               # the gateway replays the press once the window is over
    assert world.press(card, Action.APPROVE).outcome == Outcome.APPROVED


def test_text_inside_the_window_is_left_for_the_gateway_to_keep(world):
    slot = world.slot(utc(8, 18))
    world.clock.now = utc(6, 7)
    card = world.send(slot)
    world.press(card, Action.EDIT)
    world.clock.now = utc(7, 12)
    world.bot.calls.clear()
    assert world.say("change it").outcome == Outcome.HELD
    assert world.bot.calls == [] and world.state(card) == CardState.AWAITING and not world.curator.requests
    world.clock.now = window(world, utc(7, 12)).resume_at
    assert world.say("change it").outcome == Outcome.REQUESTED


def test_the_reminder_waits_for_the_end_of_the_window_and_still_goes_out_once(world):
    verdict = window(world, utc(7, 17, 30))
    slot = world.slot(utc(7, 20))                     # reminder due 17:00Z, inside the window; the slot is after it
    assert verdict.resume_at < slot.at
    world.clock.now = utc(6, 7)
    card = world.send(slot)
    world.bot.calls.clear()
    world.clock.now = utc(7, 17, 30)
    report = world.cards.tick()
    assert (report.reminded, report.held) == (0, 1) and world.bot.calls == []
    world.clock.now = verdict.resume_at
    assert world.cards.tick().reminded == 1
    assert world.cards.tick().reminded == 0 and f"#{card.short_id}" in world.bot.texts()[-1]


def test_expiry_inside_the_window_is_recorded_now_and_announced_after_it(world):
    verdict = window(world, utc(7, 17, 5))
    slot = world.slot(utc(7, 17))
    world.clock.now = utc(6, 7)
    card = world.send(slot)
    world.bot.calls.clear()
    world.clock.now = utc(7, 17, 5)
    report = world.cards.tick()
    assert (report.expired, report.notified, report.held) == (1, 0, 1)
    assert world.state(card) == CardState.EXPIRED and world.bot.calls == []
    world.clock.now = verdict.resume_at
    assert world.cards.tick().notified == 1 and world.bot.texts()[-1].startswith("Не вышло")
    assert world.cards.tick().notified == 0


def test_a_failed_shabbat_check_silences_the_bot(world, monkeypatch):
    slot = monday_slot(world)
    card = world.send(slot)
    world.bot.calls.clear()

    def broken(*args, **kwargs):
        raise RuntimeError("tz database missing")

    monkeypatch.setattr(cards_module.shabbat, "check", broken)
    assert world.press(card, Action.APPROVE).outcome == Outcome.HELD
    with pytest.raises(CardHeld) as held:
        world.send(slot)
    assert held.value.verdict.code == shabbat.Code.ERR_INTERNAL and held.value.resume_at is None
    world.clock.now = utc(9, 15)
    assert world.cards.tick().held == 1
    assert world.bot.calls == [] and not world.approvals(slot)


def test_a_clock_without_a_timezone_is_a_deny_not_an_allow(world):
    slot = monday_slot(world)
    card = world.send(slot)
    world.bot.calls.clear()
    world.clock.now = datetime(2026, 11, 9, 10)       # naive
    assert world.press(card, Action.APPROVE).outcome == Outcome.HELD
    with pytest.raises(CardHeld) as held:
        world.send(slot)
    assert held.value.verdict.code == shabbat.Code.ERR_NAIVE_TIME and world.bot.calls == []


# --- the table -----------------------------------------------------------------------------------------------

def test_the_card_table_forbids_reviving_deleting_or_re_pointing_a_card(world):
    card = world.send(monday_slot(world))
    world.press(card, Action.APPROVE)
    for sql in ("UPDATE approval_card SET state='open'", "DELETE FROM approval_card",
                "UPDATE approval_card SET expires_at='2099-01-01T00:00:00+00:00'",
                "UPDATE approval_card SET chat_id=5", "UPDATE approval_card SET content_hash='x'"):
        with pytest.raises(sqlite3.IntegrityError), world.store.db:
            world.store.db.execute(sql)
    assert world.state(card) == CardState.APPROVED


def test_the_card_table_refuses_a_bot_that_does_not_serve_the_tenant(world):
    slot = monday_slot(world)
    challenge = world.store.issue_approval_nonce("demo", slot.id, expires_at=slot.at, at=world.clock())
    world.store.bind_bot(BotBinding(bot_id="7002", token_ref="OTHER_TOKEN", mode=BotMode.STEWARD, tenant_slugs=["demo"]))
    other = world.tenant.model_copy(deep=True)
    other.slug, other.channels = "other", [other.channels[0].model_copy(update={"id": "other-feed"})]
    world.store.register(other)
    row = ("INSERT INTO approval_card(card_id,tenant_slug,slot_id,slot_version,content_hash,nonce,bot_id,chat_id,"
           "recipient_tg_user_id,language,state,expires_at,created_at) VALUES('c1','demo',?,1,'h',?,?,1,1,'ru','open',?,?)")
    with pytest.raises(sqlite3.IntegrityError), world.store.db:
        world.store.db.execute(row, (slot.id, challenge.nonce, "7999", utc_text(slot.at), utc_text(world.clock())))
    with world.store.db:
        world.store.db.execute(row, (slot.id, challenge.nonce, "7002", utc_text(slot.at), utc_text(world.clock())))
    assert world.store.db.execute("SELECT COUNT(*) FROM approval_card").fetchone()[0] == 1


def utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()
