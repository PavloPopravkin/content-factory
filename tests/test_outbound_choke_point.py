"""Invariant I1 (docs/automation-inventory.md section 3): only the outbox sends to people, and it holds in the window."""
from datetime import timedelta
from pathlib import Path
import re

from botkit import BOT, SINGLE, world  # noqa: F401

SRC = Path(__file__).parents[1] / "src" / "content_factory"
# Telegram methods that reach a person, as the Bot API names them and as our interface names them.
SENDERS = re.compile(r"sendMessage|sendPhoto|sendVideo|sendMediaGroup|sendDocument|sendAudio|sendVoice|sendChatAction|"
                     r"answerCallbackQuery|editMessage\w*|forwardMessage|copyMessage|setMessageReaction|"
                     r"\.send_message\(|\.answer_callback\(")
# The queue itself, the transport it drives, and the channel publisher (publishing a post is gated by
# scheduler.send_gate and is not a message to a person).
# bot/cards.py (T2.2) only calls the CardBot interface it is handed and owns no transport (see CARD_FORBIDDEN_IMPORTS);
# the concrete CardBot must be built over the outbox. That adapter is open work (DEBT, wave B integration).
ALLOWED = {"bot/outbox.py", "bot/telegram_io.py", "publishers/telegram.py", "bot/cards.py"}
# Named constants that only LIST Bot API paths for a decision and never call anything: the policy judges the guard's
# `context: connect` steps by path (docs/guard-contract.md section 5). One exact assignment per file, nothing else.
ALLOWED_CONSTANTS = {"admission.py": "CONNECT_PATHS = "}
CARD_FORBIDDEN_IMPORTS = re.compile(r"^\s*(?:import|from)\s+(?:httpx|requests|urllib|http\.client|socket|aiohttp|"
                                    r"(?:\.|content_factory\.)(?:bot\.)?telegram_io)\b", re.M)


def offenders(root: Path) -> list[str]:
    found = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative not in ALLOWED:
            constant = ALLOWED_CONSTANTS.get(relative)
            found += [f"{relative}:{n}: {line.strip()}" for n, line in enumerate(path.read_text().splitlines(), 1)
                      if SENDERS.search(line) and not (constant and line.lstrip().startswith(constant))]
    return found


def test_only_outbox_calls_telegram_send():
    assert all((SRC / name).is_file() for name in ALLOWED), "the allowlist names a file that no longer exists"
    assert offenders(SRC) == []


def test_cards_own_no_transport():
    # The allowance for bot/cards.py is only for calls on the injected interface: it must not reach Telegram itself.
    source = (SRC / "bot" / "cards.py").read_text()
    assert CARD_FORBIDDEN_IMPORTS.findall(source) == []
    assert CARD_FORBIDDEN_IMPORTS.search("import httpx\nfrom .telegram_io import HttpTelegramIO\n")


def test_the_scan_would_catch_a_direct_call(tmp_path):
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "rogue.py").write_text("def hello(io):\n    io.send_message('7001', 1, 'hi')\n")
    (tmp_path / "alerts.py").write_text("url = f'https://api.telegram.org/bot{t}/sendMessage'\n")
    (tmp_path / "bot" / "outbox.py").write_text("io.send_message(1, 2, 'allowed here')\n")
    assert [o.split(":")[0] for o in offenders(tmp_path)] == ["alerts.py", "bot/rogue.py"]


def test_outbox_holds_inside_window(world):
    window = world.window()
    world.clock.now = window.start + timedelta(minutes=1)
    world.gw.outbox.enqueue(bot_id=BOT, chat_id=SINGLE, kind="reply", text="hello", dedupe_key="k")
    [row] = world.gw.outbox.rows()
    assert (row.state, row.not_before) == ("held", window.end)
    world.gw.outbox.flush()
    world.clock.now = window.end - timedelta(minutes=1)
    world.gw.outbox.flush()
    assert world.io.calls == []
    world.clock.now = window.end + timedelta(minutes=1)
    world.gw.outbox.flush()
    assert [m["text"] for m in world.io.sent] == ["hello"] and world.gw.outbox.rows()[0].state == "sent"
