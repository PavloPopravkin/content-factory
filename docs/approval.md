# Апрув: хеш v2, актор, nonce

Реализация: `src/content_factory/storage.py`, миграция `migrations/004_approval_v2.sql`.
Основание: `research/2026-11-05/PLAN-PLATFORM.md` разделы 4 (п.1-2), 7.2, changelog C04 и H08.

## Хеш v2

`execution_payload(slot, channels, media)` собирает канонический JSON, `payload_hash()` берёт его sha256.
Формат зафиксирован тестом `test_approval_hash_v2_format_is_frozen`: менять его можно только с новой версией
(`HASH_VERSION`), иначе все сохранённые апрувы и пересчёт в guard перестанут совпадать.

В хеш входит:
- `v`, `tenant`, `kind`, `when_utc` (UTC, до минуты);
- по каждому каналу (сортировка по id): весь конфиг канала (id интеграции, settings, publisher, `secret_ref`),
  `text`, список медиа по порядку;
- медиа: `sha256`, `size`, `kind`, `width`, `height`, `duration`. Путь файла не входит, URL входит только когда
  sha256 неизвестен (тогда апрув закрепляет адрес, а не байты за ним).

Не входит, потому что в модели нет такого поля: digest файла фактов (T1.4), обложка и alt, comments и thread, repeat.
Когда поле появится, оно добавляется в `execution_payload` вместе с повышением `HASH_VERSION`.
Пересчёт в guard (T1.5) вызывает те же `execution_payload` и `payload_hash` с данными, которые прислал Postiz.

## Актор и канал

`Store.approve(tenant, slot_id, *, actor, via, nonce=None, at=None)`:
- `actor` обязателен (`tg:12345`, `postiz:uid`, без пробелов) и обязан быть в реестре `approver` этого тенанта
  (`add_approver`, `cf approver add`). Admin, куратор и импорт сами по себе апрувером не считаются.
  Отказ пишет событие `approval_denied`.
- `via`: `bot`, `admin`, `grant`, `cli`. `bot` и `admin` отвечают на карточку и без nonce не принимаются.
  `grant` допустим только для тенанта с `kind: charity`, для остальных (включая неизвестный kind) отказ.
  `import` бывает только строкой истории (`nonce` пустой), апрувить им нельзя и слот он не открывает.
- Запись идёт в `approval` (append-only): актор, via, версия слота, хеш, nonce, время; плюс событие `slot_approved`.

## Nonce

`issue_approval_nonce(tenant, slot_id, expires_at=...)` выдаёт карточку под текущие версию слота и хеш.
`approve(..., nonce=...)` принимает её один раз: повторное нажатие даёт `already used`, чужой слот или тенант даёт
`unknown`, срок вышел даёт `expired`. Любая правка (новая версия через `revise`, правка контента, подмена байтов
медиа) делает карточку устаревшей: `changed since the approval card`. Отказ по правам nonce не сжигает.
Для `cli` и `grant` nonce выдаётся и гасится внутри самого вызова, поэтому у каждого живого апрува он есть.

## Сброс

- `revise()` поднимает версию и снимает апрув.
- `check_approval()` (шлюз перед каждым HTTP фабрики) снимает апрув, если хеш не совпал или нет живой строки
  `approval` под ним. Колонки `slot.approved_*` только кэш журнала.

## Что осталось

- Реестр `approver` временный. После T1.2 источником должен стать `Member(role=approver)`; читает его только
  `Store.is_approver`.
- Тип тенанта для правила `grant` читается из `tenant.config` (`kind`). Поле `kind` добавляет T1.2, до него `grant`
  всегда отклоняется.
