"""The outbound queue: journal before the call, no blind resend, merge, expiry (PLAN 7.1, 7.5 п.6; CF-6)."""
from datetime import timedelta

from botkit import BOT, MULTI, SINGLE, world  # noqa: F401
from content_factory.bot.outbox import FlushReport
from content_factory.bot.telegram_io import Button, Rejected


def put(world, text, *, key=None, chat=SINGLE, kind="reply", **extra):
    return world.gw.outbox.enqueue(bot_id=BOT, chat_id=chat, kind=kind, text=text, dedupe_key=key or text, **extra)


def states(world):
    return [r.state for r in world.gw.outbox.rows()]


def test_the_journal_says_sending_before_telegram_is_called_and_keeps_the_message_id(world):
    seen = []
    world.io.observe = lambda call: seen.append(world.rows("SELECT state FROM bot_outbox"))
    put(world, "hello")
    report = world.gw.outbox.flush()
    assert seen == [[("sending",)]] and report.sent == 1
    [row] = world.gw.outbox.rows()
    assert (row.state, row.tg_message_id) == ("sent", world.io.sent[0]["message_id"])


def test_an_unknown_outcome_is_never_resent_blindly(world):
    world.io.failures.append(TimeoutError("read timed out"))
    put(world, "hello")
    world.gw.outbox.flush()
    world.clock.advance(hours=1)
    world.gw.outbox.flush()
    world.gw.outbox.flush()
    assert states(world) == ["unknown"] and len(world.io.calls) == 1 and world.io.sent == []
    assert "TimeoutError" in world.gw.outbox.rows()[0].error


def test_a_refusal_is_final_and_a_rate_limit_waits(world):
    world.io.failures += [Rejected("403 bot was blocked by the user", code=403), Rejected("429 slow down", code=429, retry_after=5)]
    put(world, "to a blocked chat", chat=MULTI)
    put(world, "to a busy chat")
    world.gw.outbox.flush()
    assert states(world) == ["failed", "queued"]
    world.gw.outbox.flush()
    assert len(world.io.calls) == 2                       # nothing is retried before retry_after
    world.clock.advance(seconds=7)
    world.gw.outbox.flush()
    assert states(world) == ["failed", "sent"] and [m["text"] for m in world.io.sent] == ["to a busy chat"]


def test_a_message_left_sending_by_a_crash_becomes_unknown(world):
    put(world, "hello")
    world.store.db.execute("UPDATE bot_outbox SET state='sending'")
    world.store.db.commit()
    assert world.gw.outbox.recover() == 1
    world.gw.outbox.flush()
    assert states(world) == ["unknown"] and world.io.calls == []


def test_the_same_key_is_queued_once(world):
    assert put(world, "a", key="k") is True
    assert put(world, "b", key="k") is False
    assert [r.text for r in world.gw.outbox.rows()] == ["a"]


def test_plain_texts_of_one_chat_are_merged_in_order_and_a_card_keeps_its_place(world):
    for text in ("a", "b"):
        put(world, text)
    put(world, "c", chat=MULTI)
    put(world, "card", kind="card", buttons=[[Button("Demo", "tc:x")]])
    put(world, "d")
    put(world, "e")
    world.gw.outbox.flush()
    assert [(m["chat_id"], m["text"], bool(m["buttons"])) for m in world.io.sent] == [
        (SINGLE, "a\n\nb", False), (SINGLE, "card", True), (MULTI, "c", False), (SINGLE, "d\n\ne", False)]


def test_a_long_run_is_split_under_the_telegram_limit(world):
    put(world, "x" * 3000, key="1")
    put(world, "y" * 3000, key="2")
    world.gw.outbox.flush()
    assert [len(m["text"]) for m in world.io.sent] == [3000, 3000]


def test_what_lost_its_meaning_while_waiting_is_never_sent(world):
    put(world, "card", kind="card", key="c", expires_at=world.clock.now + timedelta(minutes=5))
    put(world, "", kind="callback_answer", key="cb", callback_query_id="q1", expires_at=world.clock.now + timedelta(seconds=30))
    put(world, "stays")
    world.clock.advance(minutes=10)
    world.gw.outbox.flush()
    assert states(world) == ["expired", "expired", "sent"] and [m["text"] for m in world.io.sent] == ["stays"]
    assert world.io.answers == []


def test_a_withdrawn_message_does_not_leave_and_a_sent_one_stays_in_the_journal(world):
    put(world, "gone", key="g")
    put(world, "went", key="w")
    world.gw.outbox.flush()
    put(world, "late", key="l")
    assert world.gw.outbox.expire(BOT, ["g", "l", "nope"]) == 1   # "g" had left already: only "l" can be withdrawn
    world.gw.outbox.flush()
    assert states(world) == ["sent", "sent", "expired"] and [m["text"] for m in world.io.sent] == ["gone\n\nwent"]


def test_a_window_that_opens_between_two_sends_holds_the_second(world):
    """GATE: the window is asked before EVERY call, not once per flush."""
    window = world.window()
    world.clock.now = window.start - timedelta(seconds=30)
    put(world, "first", chat=SINGLE)
    put(world, "second", chat=MULTI)
    world.io.observe = lambda call: setattr(world.clock, "now", window.start + timedelta(minutes=1))
    report = world.gw.outbox.flush()
    assert (report.sent, report.held) == (1, 1) and [m["text"] for m in world.io.sent] == ["first"]
    assert states(world) == ["sent", "held"]
    world.io.observe = None
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.outbox.flush()
    assert [m["text"] for m in world.io.sent] == ["first", "second"]


def test_two_processes_cannot_both_send_the_same_row(world):
    put(world, "once")
    [stale] = world.gw.outbox.rows()                 # what a second process loaded before the first one claimed the row
    rival = FlushReport()

    def second_process(call):
        world.io.observe = None
        world.gw.outbox._deliver([stale], rival, lambda: world.io.send_message(BOT, SINGLE, "duplicate"))
    world.io.observe = second_process
    world.gw.outbox.flush()
    assert [m["text"] for m in world.io.sent] == ["once"] and rival.sent == 0
