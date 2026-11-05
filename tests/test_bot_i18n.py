"""Bot message catalogs (PLAN F2 T2.4, section 5): key parity, placeholder contract, plural rules, style, call sites."""
import ast
from pathlib import Path
import re
import typing

import pytest
import yaml

from content_factory.bot import i18n
from content_factory.config import Channel
from content_factory.models import Kind
from content_factory.bot.i18n import (
    DEFAULT_LANGUAGE, I18nError, LANGUAGES, check_parity, normalize_language, parse_catalog, plural_category, t,
    validate_catalogs,
)

BOT_DIR = Path(i18n.__file__).parents[1]
CATALOG_DIR = Path(i18n.__file__).parent
PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
PLURAL_FORMS = {"one", "few", "many", "other"}


def raw_flat(language):
    """Independent of the loader: raw YAML flattened to {dotted key: str | {category: str}}."""
    def walk(node, prefix):
        for name, value in node.items():
            if isinstance(value, dict) and not set(value) <= PLURAL_FORMS:
                yield from walk(value, f"{prefix}{name}.")
            else:
                yield f"{prefix}{name}", value
    return dict(walk(yaml.safe_load((CATALOG_DIR / f"{language}.yaml").read_text(encoding="utf-8")), ""))


def fields(entry):
    forms = entry.values() if isinstance(entry, dict) else [entry]
    return {name for form in forms for name in PLACEHOLDER.findall(form)}


def all_strings(language):
    for key, entry in raw_flat(language).items():
        for form, text in (entry.items() if isinstance(entry, dict) else [(None, entry)]):
            yield (key if form is None else f"{key}.{form}"), text


# Contract with the bot code (gateway, cards, ingress, plan commands): key -> parameter names.
# Changing a name here is a breaking change for every caller of t(); update docs/bot-i18n.md with it.
CONTRACT = {
    "time.full": "day month time tz weekday",
    "time.today": "time",
    "time.tomorrow": "time",
    "start.welcome": "name",
    "tenant.chosen": "minutes tenant",
    "tenant.not_allowed": "tenant",
    "tenant.batch_locked": "minutes tenant",
    "intake.unsupported": "name",
    "intake.too_big": "limit_mb name",
    "intake.received": "minutes n",
    "plan.header": "n",
    "plan.ready_header": "n",
    "plan.row": "channels index what when",
    "plan.what_photos": "kind n",
    "plan.what_seconds": "kind n",
    "plan.commands_hint": "index_cancel index_now index_text",
    "plan.sent_header": "days n",
    "plan.cancelled": "kind when",
    "plan.text_updated": "ref",
    "plan.not_found": "ref",
    "plan.already_sent": "ref",
    "card.title": "kind tenant when",
    "card.channels": "channels",
    "card.text": "channel text",
    "card.claims": "claims",
    "card.claim_item": "source text",
    "card.footer": "deadline version",
    "card.new_version": "version",
    "card.reschedule_denied": "reason",
    "card.approved": "channels when",
    "card.reminder": "deadline kind tenant when",
    "card.expired_notice": "kind when",
    "delivery.published": "channels",
    "delivery.unknown": "channel",
    "delivery.failed": "channel",
    "delivery.deferred": "channel",
    "delivery.missed": "kind when",
    "shabbat.after_ack": "n",
}
NO_PARAMS = (
    "kind.post", "kind.carousel", "kind.reel", "kind.story", "kind.offer", "weekday.mon", "weekday.tue",
    "weekday.wed", "weekday.thu", "weekday.fri", "weekday.sat", "weekday.sun", "start.help", "access.unknown_user",
    "access.viewer_readonly", "access.forbidden", "tenant.choose", "tenant.expired", "intake.note_saved",
    "intake.voice_saved", "command.text", "command.cancel", "command.now", "plan.empty", "plan.now_started",
    "plan.empty_text", "card.donation_note", "card.button.approve", "card.button.edit", "card.button.reschedule",
    "card.button.reject", "card.button.preview", "card.edit_prompt", "card.edit_accepted", "card.reschedule_prompt",
    "card.rejected", "card.stale", "card.already_used", "card.expired", "card.not_approver",
    "card.preview_unavailable", "reason.shabbat", "reason.send_deadline", "reason.daily_cap", "reason.min_gap",
    "reason.outside_hours", "reason.check_failed", "reason.channel_capability", "reason.unknown", "error.generic",
    "error.try_later", "error.unknown_command", "error.rate_limited", "channel.fb_page", "channel.ig",
    "channel.gmb", "channel.tg_channel", "channel.yt", "channel.tiktok", "channel.linkedin", "channel_short.fb_page",
    "channel_short.ig", "channel_short.gmb", "channel_short.tg_channel", "channel_short.yt", "channel_short.tiktok",
    "channel_short.linkedin",
)


def test_catalog_files_are_exactly_the_supported_languages():
    assert sorted(p.stem for p in CATALOG_DIR.glob("*.yaml")) == sorted(LANGUAGES)


def test_all_languages_have_the_same_keys_shapes_and_placeholders():
    reference = raw_flat("en")
    assert reference
    for language in LANGUAGES:
        current = raw_flat(language)
        assert set(current) == set(reference), (language, sorted(set(current) ^ set(reference)))
        for key, entry in current.items():
            assert isinstance(entry, dict) == isinstance(reference[key], dict), (language, key)
            assert fields(entry) == fields(reference[key]), (language, key)
    validate_catalogs()


def test_placeholder_contract_is_frozen():
    en = raw_flat("en")
    assert set(en) == set(CONTRACT) | set(NO_PARAMS)
    assert not set(CONTRACT) & set(NO_PARAMS)
    for key, params in CONTRACT.items():
        assert fields(en[key]) == set(params.split()), key
    for key in NO_PARAMS:
        assert not fields(en[key]), key


def test_plural_keys_carry_exactly_the_forms_of_their_language():
    expected = {"en": {"one", "other"}, "uk": {"one", "few", "many"}, "ru": {"one", "few", "many"}}
    plural_keys = {key for key, entry in raw_flat("en").items() if isinstance(entry, dict)}
    assert plural_keys == {"intake.received", "plan.what_photos", "shabbat.after_ack"}
    for language in LANGUAGES:
        for key in plural_keys:
            assert set(raw_flat(language)[key]) == expected[language], (language, key)


def test_style_rules_hold_for_every_string():
    allowed = re.compile(r"^[\x20-\x7eЀ-ӿ·ʼ]+$")  # ASCII, Cyrillic, middle dot, uk apostrophe
    for language in LANGUAGES:
        for key, text in all_strings(language):
            where = (language, key)
            assert allowed.fullmatch(text), where  # no dashes, guillemets, curly quotes, emoji
            assert not re.search(r"[<>&]", text), where  # plain text, safe under any parse_mode
            assert "  " not in text and "\\" not in text, where
            assert text == text.strip() and text, where


def test_every_language_uses_its_own_script():
    en = raw_flat("en")
    for language in ("uk", "ru"):
        for key, text in all_strings(language):
            base = key.rsplit(".", 1)[0] if key.rsplit(".", 1)[-1] in PLURAL_FORMS else key
            translatable = re.search(r"[A-Za-z]", PLACEHOLDER.sub("", " ".join(
                en[base].values() if isinstance(en[base], dict) else [en[base]])))
            if translatable and not key.startswith("channel"):  # brand names stay Latin
                assert re.search(r"[\u0400-\u04ff]", text), (language, key)
    for key, text in all_strings("en"):
        assert not re.search(r"[\u0400-\u04ff]", text), key
    # Ukrainian letters never leak into Russian and Russian-only letters never into Ukrainian.
    assert not any(re.search(r"[іїєґ]", text) for _, text in all_strings("ru"))
    assert not any(re.search(r"[ыэёъ]", text) for _, text in all_strings("uk"))


def test_names_cover_every_channel_type_and_kind_the_config_can_produce():
    """Callers key on `channel.type` / `slot.kind` / channel capabilities; a missing name would raise at send time."""
    channel_types = set(typing.get_args(Channel.model_fields["type"].annotation))
    capabilities = set(typing.get_args(typing.get_args(Channel.model_fields["capabilities"].annotation)[0]))
    assert channel_types and capabilities
    for language in LANGUAGES:
        flat = raw_flat(language)
        for channel_type in channel_types:
            assert f"channel.{channel_type}" in flat, (language, channel_type)
            assert f"channel_short.{channel_type}" in flat, (language, channel_type)
        for kind in {k.value for k in Kind} | capabilities:
            assert f"kind.{kind}" in flat, (language, kind)


def test_generic_error_promises_nothing_about_publication_and_does_not_invite_a_blind_retry():
    """error.generic is shown when the outcome of an action may be unknown: MANIFEST "unknown, not blind retry"."""
    for language in LANGUAGES:
        text = t(language, "error.generic")
        assert "/plan" in text, language  # look first, then repeat
        assert not re.search(r"(?i)nothing|ничего|нічого|did not|not published", text), (language, text)


def test_command_words_are_printed_in_the_hint():
    for language in LANGUAGES:
        hint = t(language, "plan.commands_hint", index_text=1, index_cancel=2, index_now=3)
        for command in ("text", "cancel", "now"):
            assert t(language, f"command.{command}") in hint, (language, command)


def test_plan_dialog_5_1_card_texts_match_the_plan():
    assert t("ru", "time.full", weekday=t("ru", "weekday.tue"), day=10, month=11, time="10:00", tz="Chicago") \
        == "вт 10.11 10:00 Chicago"
    assert t("ru", "card.footer", version="a3f9c1", deadline="вт 10.11 10:00") \
        == "#a3f9c1 · ответ нужен до вт 10.11 10:00"
    assert t("ru", "card.edit_prompt") == "Напиши, что поменять."
    assert t("ru", "card.new_version", version="b71e02") == "Новая версия #b71e02. Старая карточка больше не действует."
    assert t("ru", "card.approved", when="вт 10.11 10:00 Chicago", channels="FB, IG, Google") \
        == "Одобрено. Выйдет вт 10.11 10:00 Chicago в FB, IG, Google."
    assert t("ru", "delivery.published", channels="FB, IG") == "Вышло: FB, IG."
    assert t("ru", "delivery.unknown", channel="Google") == "Google: результат неизвестен, проверяю, повторно не шлю."
    assert t("ru", "card.expired_notice", kind=t("ru", "kind.reel"), when="пт 06.11 10:00") \
        == "Не вышло, нет ок: рилс пт 06.11 10:00."
    assert [t("ru", f"card.button.{b}") for b in ("approve", "edit", "reschedule", "reject", "preview")] \
        == ["Одобрить", "Поправить текст", "Другое время", "Не публиковать", "Превью"]
    assert t("en", "time.full", weekday="Tue", day=10, month=11, time="10:00", tz="Chicago") == "Tue 11/10 10:00 Chicago"


def test_plan_dialog_5_2_foundation_texts_match_the_plan():
    assert t("uk", "intake.received", n=12, minutes=45).startswith("Прийнято 12 файлів.")
    assert "45 хв" in t("uk", "intake.received", n=12, minutes=45)
    assert t("uk", "intake.note_saved") == "Підпис записано."
    assert t("uk", "plan.ready_header", n=3) == "Готово. Попереду 3:"
    assert t("uk", "plan.header", n=3) == "Попереду 3:"
    assert t("uk", "plan.commands_hint", index_text=1, index_cancel=2, index_now=1) \
        == 'Змінити: "текст 1 ...", "скасувати 2", "зараз 1".'
    assert t("uk", "plan.cancelled", when=t("uk", "time.tomorrow", time="12:00"), kind=t("uk", "kind.story")) \
        == "Скасовано: завтра 12:00 сторіс."
    row = t("uk", "plan.row", index=1, when=t("uk", "time.today", time="18:30"),
            what=t("uk", "plan.what_photos", kind=t("uk", "kind.carousel"), n=8), channels="FB, IG, канал табору")
    assert row == "1. сьогодні 18:30 · карусель 8 фото · FB, IG, канал табору"


@pytest.mark.parametrize("language,n,category", [
    *[("uk", n, "one") for n in (1, 21, 101, 1001)],
    *[("uk", n, "few") for n in (2, 3, 4, 22, 24, 102)],
    *[("uk", n, "many") for n in (0, 5, 11, 12, 13, 14, 15, 20, 25, 100, 111, 112, 114)],
    *[("ru", n, "one") for n in (1, 21, 101)],
    *[("ru", n, "few") for n in (2, 4, 22)],
    *[("ru", n, "many") for n in (0, 5, 11, 12, 14, 25, 111)],
    *[("en", n, "one") for n in (1,)],
    *[("en", n, "other") for n in (0, 2, 5, 11, 21)],
])
def test_plural_categories(language, n, category):
    assert plural_category(language, n) == category


@pytest.mark.parametrize("bad", [-1, 1.5, "2", None, True])
def test_plural_count_must_be_a_non_negative_integer(bad):
    with pytest.raises(I18nError):
        plural_category("uk", bad)
    with pytest.raises(I18nError):
        t("uk", "intake.received", n=bad, minutes=45)


def test_plural_keys_pick_the_right_form_per_language():
    assert t("uk", "intake.received", n=1, minutes=45).startswith("Прийнято 1 файл.")
    assert t("uk", "intake.received", n=2, minutes=45).startswith("Прийнято 2 файли.")
    assert t("uk", "intake.received", n=5, minutes=45).startswith("Прийнято 5 файлів.")
    assert t("uk", "intake.received", n=21, minutes=45).startswith("Прийнято 21 файл.")
    assert t("uk", "intake.received", n=11, minutes=45).startswith("Прийнято 11 файлів.")
    assert t("ru", "intake.received", n=2, minutes=45).startswith("Принято 2 файла.")
    assert t("ru", "intake.received", n=5, minutes=45).startswith("Принято 5 файлов.")
    assert t("en", "intake.received", n=1, minutes=45).startswith("Accepted 1 file.")
    assert t("en", "intake.received", n=2, minutes=45).startswith("Accepted 2 files.")
    with pytest.raises(I18nError):
        t("uk", "intake.received", minutes=45)  # plural key without n


def test_language_selection_falls_back_only_for_unknown_languages():
    assert normalize_language("uk-UA") == "uk"
    assert normalize_language("RU") == "ru"
    assert normalize_language("en_GB") == "en"
    for unknown in ("pt", "", None, "  ", "xx-YY"):
        assert normalize_language(unknown) == DEFAULT_LANGUAGE
    assert t("pt", "card.button.approve") == t("en", "card.button.approve") == "Approve"
    assert t("uk-UA", "card.button.approve") == t("uk", "card.button.approve")


def test_unknown_key_and_missing_parameter_fail_loudly():
    with pytest.raises(I18nError, match="unknown message key"):
        t("ru", "card.no_such_key")
    with pytest.raises(I18nError, match="needs parameter 'version'"):
        t("ru", "card.new_version")
    assert t("ru", "card.new_version", version="x1", unused="ignored").startswith("Новая версия #x1")


def test_parameter_values_are_never_interpreted_as_templates():
    hostile = "{version} {0} {text.__class__} %s"
    assert hostile in t("ru", "card.text", channel="IG", text=hostile)


def test_parse_catalog_rejects_malformed_files():
    ok = {"a": "x {n}", "b": {"c": {"one": "1", "few": "2", "many": "5"}}}
    assert parse_catalog("uk", yaml.safe_dump(ok)) == {"a": "x {n}", "b.c": {"one": "1", "few": "2", "many": "5"}}
    bad = [
        ("uk", ""), ("uk", "[1, 2]"), ("uk", "a: [1]"), ("uk", "a: ''"), ("uk", "a: ' x'"), ("uk", "a: 12"),
        ("uk", "a: yes"),  # YAML 1.1 bool, would silently become True
        ("uk", 'a: "line\\nbreak"'),
        ("uk", "A: x"), ("uk", "'a.b': x"), ("uk", "a: {b: ''}"),
        ("uk", "a: {one: x, other: y}"),  # uk needs one/few/many
        ("en", "a: {one: x, few: y, many: z}"),  # en needs one/other
        ("uk", "a: '{x.y}'"), ("uk", "a: '{x!r}'"), ("uk", "a: '{x:>5}'"), ("uk", "a: '{0}'"), ("uk", "a: '{}'"),
        ("uk", "a: 'broken {x'"), ("uk", "a: [unclosed"),
        ("xx", "a: x"),
    ]
    for language, text in bad:
        with pytest.raises(I18nError):
            parse_catalog(language, text)


def test_duplicate_keys_are_rejected_instead_of_silently_keeping_the_last():
    for text in ("a: first\na: second", "a:\n  b: x\n  b: y", "a: {b: x}\na: {c: y}"):
        with pytest.raises(I18nError, match="duplicate key"):
            parse_catalog("en", text)
    with pytest.raises(I18nError):
        parse_catalog("en", "? [1, 2]\n: x")  # unhashable key must be an I18nError too, not a TypeError


def test_plural_forms_of_one_entry_must_use_the_same_parameters():
    with pytest.raises(I18nError, match="different parameters"):
        parse_catalog("uk", "a: {one: '{n} f {minutes}', few: '{n} fs', many: '{n} fs {minutes}'}")
    assert parse_catalog("uk", "a: {one: 'one file {m}', few: '{n} f {m}', many: '{n} fs {m}'}")  # `n` may be omitted
    assert parse_catalog("en", "a: {one: 'a file', other: '{n} files'}")


def test_check_parity_reports_every_kind_of_drift():
    base = parse_catalog("en", "a: 'x {n}'\nb: {one: '{n} f', other: '{n} fs'}\nc: plain")
    good = parse_catalog("ru", "a: 'ы {n}'\nb: {one: '{n} ф', few: '{n} фа', many: '{n} фов'}\nc: обычный")
    check_parity({"en": base, "ru": good})
    drifted = {
        "missing key": parse_catalog("ru", "a: 'ы {n}'\nb: {one: '{n}', few: '{n}', many: '{n}'}"),
        "extra key": parse_catalog("ru", "a: 'ы {n}'\nb: {one: '{n}', few: '{n}', many: '{n}'}\nc: x\nd: y"),
        "shape": parse_catalog("ru", "a: {one: '{n}', few: '{n}', many: '{n}'}\nb: x {n}\nc: x"),
        "placeholder": parse_catalog("ru", "a: 'ы {m}'\nb: {one: '{n}', few: '{n}', many: '{n}'}\nc: x"),
    }
    for catalog in drifted.values():
        with pytest.raises(I18nError, match="parity"):
            check_parity({"en": base, "ru": catalog})


def literal_keys(source: str) -> list[str]:
    """Keys of every `t(lang, "literal", ...)` / `i18n.t(lang, "literal", ...)` call in the source."""
    keys = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and len(node.args) >= 2:
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
            key = node.args[1]
            if name == "t" and isinstance(key, ast.Constant) and isinstance(key.value, str):
                keys.append(key.value)
    return keys


def test_literal_key_scanner_finds_calls():
    source = 'a = t(lang, "card.approved", when=w)\nb = i18n.t(m.language, "plan.empty")\nc = t("x")\nd = s(l, "no")'
    assert literal_keys(source) == ["card.approved", "plan.empty"]


def test_bot_modules_only_use_keys_that_exist():
    """Catches a typo'd key in gateway, cards, ingress and any later bot module before it reaches a person."""
    known = set(raw_flat("en"))
    unknown = []
    for path in sorted(BOT_DIR.rglob("*.py")):
        if CATALOG_DIR in path.parents:
            continue
        unknown += [f"{path.name}: {key}" for key in literal_keys(path.read_text(encoding="utf-8")) if key not in known]
    assert not unknown, unknown
