"""Machine check of docs/automation-inventory.md (PLAN T1.10, 7.1, H10).

It checks the form of the inventory, that its references resolve, that every row has a test or a manual
check that names it, and that the scope listed in PLAN 7.1 is present. It does not prove that any automation stops in the Shabbat window: the tests and manual
checks named in the file's "Проверка" column do that.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "automation-inventory.md"
PLAN = ROOT / "research" / "2026-11-05" / "PLAN-PLATFORM.md"

CLASSES = {"GATE", "LEASE", "HOLD", "PASSIVE", "DENY", "OFF", "EXC"}
STATUSES = ("держит", "частично", "дыра", "нет кода", "по конфигу", "исключение")
ID = re.compile(r"^(CF|BOT|MED|PZ|OPS|YH|AP|ST)-\d+$")

# PLAN 7.1 "Инвентарь всей автоматики" and critique H10, as (what, row id, keyword the row must mention).
SCOPE = [
    ("factory tick", "CF-1", "send_gate"),
    ("sweeper L3", "CF-4", "DRAFT"),
    ("guard alerts", "CF-9", "GuardEvent"),
    ("bot replies", "BOT-2", "Q5"),
    ("approval cards and reminders", "BOT-4", "Напоминание"),
    ("summaries and digests", "BOT-5", "Сводка"),
    ("curator already running at the boundary", "MED-1", "дедлайн"),
    ("ffmpeg already running at the boundary", "MED-2", "ffmpeg"),
    ("retry timers and in-activity steps", "PZ-1", "Temporal"),
    ("Postiz digest emails", "PZ-6", "digestEmailWorkflow"),
    ("Postiz media processing", "PZ-7", "processMediaWorkflow"),
    ("Postiz Telegram connect messages", "PZ-8", "telegram.provider.ts"),
    ("Postiz agent tools", "PZ-9", "MCP"),
    ("YourHelp summaries after the curator", "YH-5", "reply.py"),
    ("YourHelp run.sh window check", "YH-3", "run.sh:22"),
    ("legacy autopost crons", "AP-1", "cron pavel"),
    ("backups", "OPS-1", "pg_dump"),
    ("CI", "OPS-2", "Cron"),
    # Review findings (cross-family review of T1.10): paths the first draft missed or described wrongly.
    ("publish gate keeps send_deadline", "CF-1", "send_deadline"),
    ("Postiz media API and upload-from-url", "PZ-10", "upload-from-url"),
    ("shutter is an allowlist, not a denylist", "OPS-3", "allowlist"),
    ("OAuth refresh stays denied until the owner's word", "PZ-5", "До записанного слова"),
    ("receiver makes Telegram control-plane calls", "ST-1", "setWebhook"),
]


def read_rows() -> list[dict]:
    rows = []
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| "):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if ID.match(cells[0]):
            rows.append({"line": line, "cells": cells})
    return rows


ROWS = read_rows()
BY_ID = {r["cells"][0]: r for r in ROWS}


def test_inventory_has_rows():
    assert len(ROWS) >= 40
    assert len(BY_ID) == len(ROWS), "duplicate inventory ids"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["cells"][0])
def test_row_is_complete(row):
    cells = row["cells"]
    assert len(cells) == 7, f"{cells[0]}: expected 7 columns, got {len(cells)} (a stray pipe in a cell?)"
    ident, what, owner, klass, contract, now, check = cells
    assert what and owner and contract and check, f"{ident}: empty field"
    assert set(klass.split("+")) <= CLASSES, f"{ident}: unknown class {klass}"
    assert now.startswith(STATUSES), f"{ident}: status must start with one of {STATUSES}"
    if now.startswith("дыра"):
        assert "plan:" in check, f"{ident}: a known hole needs a task that closes it"


def manual_sections() -> dict[str, str]:
    text = DOC.read_text(encoding="utf-8")
    return {m.group(1): m.group(2)
            for m in re.finditer(r"^\*\*(M\d+)\.(.*?)(?=^\*\*M\d+\.|^## )", text, re.M | re.S)}


def plan_task_ids() -> set[str]:
    return set(re.findall(r"^\| (T\d+\.\d+) \|", PLAN.read_text(encoding="utf-8"), re.M))


def manual_ids() -> set[str]:
    return set(re.findall(r"^\*\*(M\d+)\.", DOC.read_text(encoding="utf-8"), re.M))


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["cells"][0])
def test_verification_tokens_resolve(row):
    ident, check = row["cells"][0], row["cells"][6]
    tasks, manuals = plan_task_ids(), manual_ids()
    for token in check.split("; "):
        if token.startswith("test:"):
            path, _, name = token[len("test:"):].partition("::")
            file = ROOT / path
            assert file.is_file(), f"{ident}: {path} does not exist"
            assert re.search(rf"^\s*(async )?def {re.escape(name)}\(", file.read_text(encoding="utf-8"), re.M), \
                f"{ident}: {path} has no test {name}"
        elif token.startswith("plan:"):
            task = re.match(r"plan:(T\d+\.\d+)\b", token)
            assert task, f"{ident}: plan token without a task id: {token}"
            assert task.group(1) in tasks, f"{ident}: {task.group(1)} is not a task in PLAN-PLATFORM.md"
        elif token.startswith("manual:"):
            assert token[len("manual:"):] in manuals, f"{ident}: no manual check {token}"
        else:
            pytest.fail(f"{ident}: unknown verification token {token!r}")


def test_manual_checks_are_all_used_and_defined():
    used = {t[len("manual:"):] for r in ROWS for t in r["cells"][6].split("; ") if t.startswith("manual:")}
    assert used == manual_ids() == {"M1", "M2", "M3", "M4", "M5", "M6"}


def test_every_table_row_of_section_4_is_parsed():
    text = DOC.read_text(encoding="utf-8")
    section = text.split("\n## 4. ", 1)[1].split("\n## 5. ", 1)[0]
    stray = [line[:60] for line in section.splitlines()
             if line.startswith("| ") and not line.startswith("| ID ") and not ID.match(line[2:].split(" | ", 1)[0])]
    assert not stray, f"rows the parser silently skips: {stray}"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["cells"][0])
def test_row_has_a_test_or_a_manual_check(row):
    # PLAN T1.10 done criterion: every item has a test or a manual check with a substituted clock.
    # A promise of the owner task's future test (plan:) is a dependency, not a check.
    tokens = row["cells"][6].split("; ")
    assert any(t.startswith(("test:", "manual:")) for t in tokens), f"{row['cells'][0]}: only plan: promises"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["cells"][0])
def test_manual_check_names_the_row(row):
    ident, sections = row["cells"][0], manual_sections()
    for token in row["cells"][6].split("; "):
        if token.startswith("manual:"):
            body = sections[token[len("manual:"):]]
            assert re.search(rf"(?<![A-Z0-9-]){re.escape(ident)}(?!\d)", body), \
                f"{ident} cites {token} but that check never names it"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["cells"][0])
def test_status_held_needs_a_real_test(row):
    # "держит" is defined as "code does it now, there is a test"; a manual-only row cannot claim it.
    if row["cells"][5].startswith("держит"):
        assert any(t.startswith("test:") for t in row["cells"][6].split("; ")), row["cells"][0]


def test_gate_class_separates_partial_effect_from_clean_deferral():
    gate = next(line for line in DOC.read_text(encoding="utf-8").splitlines() if line.startswith("| GATE |"))
    assert "`deferred`" in gate and "`unknown`" in gate and "send_deadline" in gate


@pytest.mark.parametrize("what,ident,keyword", SCOPE, ids=[s[0] for s in SCOPE])
def test_plan_7_1_scope_is_covered(what, ident, keyword):
    assert ident in BY_ID, f"inventory lost the row for: {what}"
    assert keyword in BY_ID[ident]["line"], f"{ident} no longer mentions {keyword!r} ({what})"


def test_doc_style_has_no_long_dashes_or_guillemets():
    text = DOC.read_text(encoding="utf-8")
    assert not set("—–«»") & set(text)
