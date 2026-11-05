# Policy API: `POST /policy/admit`

Задача T1.5. Основание: PLAN-PLATFORM 7.5 (L2 guard, п.1-6), раздел 4 (Attempt, GuardEvent), changelog C02, C03, H11.
Код: `src/content_factory/api/policy.py` (транспорт и подпись), `src/content_factory/admission.py` (решение),
`migrations/005_policy_admit.sql`. Тесты: `tests/test_policy_api.py`.

Guard форка Postiz (патч P1) зовёт этот endpoint перед КАЖДЫМ внешним вызовом поста: первая отправка, финализация,
каждый HTTP внутри цикла провайдера. Разрешить может только фабрика, по своему состоянию.

## Запуск

```
CF_POLICY_HMAC_SECRET=<не короче 32 байт>  CF_DB=.cf/content_factory.sqlite3  CF_TENANTS_ROOT=tenants \
  uvicorn content_factory.api.policy:app_from_env --factory --host 127.0.0.1 --port 8090
```

Старт падает (а не работает дальше), если секрет короче 32 байт, нет ни одного тенанта с `postiz_org_id`, имя каталога
тенанта не совпадает со `slug`, две организации совпадают. Тенанты читаются один раз при старте: правка YAML требует
рестарта. Секрет лежит в vault (`inv-add`), у guard и у фабрики один и тот же.
Процесс не берёт `Store.lock()`: тик держит этот замок, пока говорит с Postiz, а Postiz зовёт admit внутри этого вызова.

## Подпись (guard -> фабрика)

Заголовки: `X-CF-Timestamp` (целые секунды Unix), `X-CF-Nonce` (16-64 символа `[A-Za-z0-9_-]`, на каждый вызов новый),
`X-CF-Signature` = hex HMAC-SHA256 по секрету от строки из шести строк через `\n`:

```
cf-policy-v1
<timestamp>
<nonce>
POST
/policy/admit
<sha256(тело) hex>
```

Подпись проверяется по сырым байтам до разбора тела. Допуск по времени 60 секунд. Повтор nonce в окне двух допусков
даёт 401. Эталон: `sign_request()` в `api/policy.py`.

Ответ на подлинный вызов подписан обратно: `X-CF-Response-Signature` = HMAC от `cf-policy-v1-response`, nonce запроса,
HTTP-статуса и sha256 тела. Guard обязан проверить её до того, как поверит `allow: true`: так чужой или старый allow не
проходит. На 401 и 413 подписи нет, доверять там нечему.

## Запрос

```json
{"org_id": "…", "post_id": "…", "integration_id": "…", "step": "send|comment|finalize",
 "attempt_id": "…", "path": "ui|api|mcp|agent|unknown", "text": "…",
 "media": [{"path": "…", "sha256": "<hex>"}], "settings": {…}, "publish_date": "2026-11-09T15:00:00+00:00"}
```

Лишние поля запрещены. Поля берутся в момент вызова, из того, что Postiz отправит наружу.
- `attempt_id`: одна попытка workflow. Несколько вызовов с одним `attempt_id` это шаги одной попытки (цикл IG stories,
  альбом Telegram). Новая попытка workflow получает новый id.
- `text`: строка без изменений, ровно та, что фабрика положила как содержимое поста (она же `Slot.caption`). Правка в
  редакторе Postiz, подстановка тегов и очистка HTML, которые меняют строку, дадут `content_mismatch:…text`.
- `media[i].path`: путь загрузки, который фабрика записала в `link_post`. `sha256`: хеш байтов, которые guard сейчас
  отправит; guard считает его сам, потому что перезаписываемость хранилища Postiz не проверена. Для актива с известным
  sha256 он обязателен. Для URL-актива без sha256 фабрика сверяет только путь.
- `settings`: объект settings поста как есть, включая `__type` и `post_type`.
- `publish_date`: дата поста в Postiz. Сравнивается с `Slot.at` с точностью до минуты (хеш v2).
- Комментарии, plugs и repeat guard отправляет шагом `comment`: он запрещён всегда.

## Ответ

| HTTP | `allow` | Когда |
|---|---|---|
| 200 | true | все условия выполнены, `Attempt` записан как `sent` |
| 403 | false | политика отказала, `reasons` называет причины |
| 401 | false | нет подписи, плохая подпись, устаревшее время, повтор nonce |
| 400 | false | тело не разобралось (подписано) |
| 413 | false | тело больше 256 KiB |
| 503 | false | любая наша ошибка: база недоступна, нет таблицы, баг (подписано) |

Allow это ровно `200` и `allow: true` и верная подпись. Любой другой исход guard читает как запрет, а отказ политики
нарочно не 2xx: клиент, забывший прочитать тело, тоже остаётся закрытым. Тело allow:
`{"allow":true,"code":"ok","reasons":[],"tenant":…,"slot_id":…,"attempt_id":…,"content_hash":…}`.

## Что проверяется

Любая причина запрещает. Причины перечисляются все сразу, значений контента в них нет (только пути полей).

| Причина | Значение |
|---|---|
| `unknown_org` | организация не привязана ни к одному тенанту (`tenant.postiz_org_id`) |
| `unknown_post` | поста нет в `postiz_post`: он не прошёл через фабрику (UI, Public API, MCP, агент) |
| `post_tenant_mismatch` | пост привязан к слоту другого тенанта |
| `delivery_missing` | фабрика не начинала доставку (нет fence в `delivery`): пост запущен мимо неё |
| `delivery_published`, `delivery_unknown`, `delivery_failed`, `delivery_deferred` | доставка не открыта, повторно не допускается |
| `step_disabled:comment` | комментарии, plugs, repeat выключены для организаций фабрики |
| `content_mismatch:<путь>` | то, что отправит Postiz, не совпадает с утверждённым payload (`Store.payload`): `when_utc`, `channels.<id>.text`, `…config.external_id`, `…config.settings.unverified_wire_settings`, `…media[i].postiz_path`, `…media[i].sha256`, `…media` (число файлов) |
| `approval_hash_mismatch` | хеш, пересчитанный по данным guard, не равен хешу апрува |
| `media_link_stale` | загрузки в `postiz_post_media` не соответствуют активам слота |
| `policy:<текст>` | отказ `planner.admit`: апрув обязателен для текущей версии, дневной лимит, лимит канала, минимальный интервал, часы работы, отмена, `missed`, capability канала, старый `blackout` |
| `shabbat_window` | сейчас окно шабата |
| `shabbat_deadline` | до окна меньше `lead` (15 минут для фото, 60 для видео) |
| `shabbat_unknown` + `shabbat_error:<код>` | окно не вычислилось (плохая tz, координаты, нет заката): запрет, причина отличима от шабата |
| `max_lateness` | слот опоздал больше `schedule.max_lateness_minutes` |
| `channel_owner:<кто>` | канал ведёт другой публикатор (`active_publisher`), второй отправки быть не должно |
| `slot_changed` | слот или медиа поменялись, пока шёл расчёт |
| `attempt_in_effect` | по этому шагу поста другая попытка уже началась, закончилась или потерялась |
| `attempt_closed`, `attempt_denied` | этот `attempt_id` уже `unknown`/`done` или отклонён: нужна новая попытка |

Хеш v2 пересчитывается так: берётся утверждённый payload слота из базы (`Store.payload`), в записи канала guard
заменяются текст, интеграция, settings, пути и sha256 медиа и дата на то, что показал guard, и от результата берётся
`payload_hash`. Равенство хешей и есть "то, что уйдёт, равно тому, что утвердили". Пути полей в причинах дают
расхождение построчно. Сверка `settings` идёт по тому виду, который отправляет адаптер
(`admission.postiz_wire_settings`); тест `test_what_the_real_adapter_sends_is_what_admit_expects` гоняет настоящий
`PostizPublisher` и ловит расхождение при любой правке адаптера.

## Попытки (`attempt`)

Allow и `sent` пишутся одной транзакцией, до ответа. Что бы ни случилось дальше (падение guard, потерянный ответ), шаг
читается как "мог произойти" и второй попытке не выдаётся: частичный unique-индекс `attempt_single_effect` и триггеры
из миграции 003 держат это в базе, а не в коде вызывающего.

| Событие | Состояние `attempt` |
|---|---|
| allow, новая попытка | вставка `sent` |
| allow, следующий вызов той же попытки | остаётся `sent` (проверки повторяются полностью, шабат тоже) |
| deny, первый вызов попытки | вставка `denied`: эффекта не было, шаг свободен |
| deny внутри уже начатой попытки (`sent`) | `unknown`: частичный успех, автоповтора нет |
| deny при чужой попытке в `sent`/`unknown`/`done` | вставка `denied`, причина `attempt_in_effect` |

Освободить шаг может только доказательство отсутствия эффекта: `sent -> denied` делает сверка, не guard. Переходы
`sent -> done` и `unknown -> done` тоже за сверкой (L4, T6.3). `GuardEvent` в `guard_event` пишется на каждый подлинный
вызов в той же транзакции, что и `attempt`. Если журнал записать нельзя, allow не выдаётся и `sent` не остаётся.

## Что фабрика обязана делать на своей стороне (интерфейс для T1.9)

1. До того как Postiz-workflow может стартовать, вызвать `admission.link_post(store, tenant, slot_id, channel_id,
   postiz_post_id, media_paths)`: пост появляется в `postiz_post`, пути загрузок по порядку активов слота в
   `postiz_post_media`. Повтор для того же поста заменяет пути (перезагрузка черновика). Второй пост для той же пары
   слот x канал отклоняется.
2. До продвижения черновика вызвать `store.begin_delivery(...)`: без открытого fence (`submitting`/`accepted`) admit
   отвечает `delivery_missing`. Так "Опубликовать сейчас" в UI на черновике фабрики не проходит.
3. Создавать черновик с `publish_date = Slot.at` и продвигать через `PUT /posts/:id/status`, не меняя дату. Текущий
   адаптер шлёт `type: now` с датой "сейчас", и admit ответит `content_mismatch:when_utc` до перехода на draft-upsert.

## Не в этой задаче

- Шаттер OPS-3 (Caddy `forward_auth` на `/cf/auth`): в инвентаре строка OPS-3 по-прежнему `plan:T1.5`. Список разрешённых
  путей фиксирует T0.3 по реальному Caddy.
- Клиент guard на TypeScript (T4.2, T4.9) и endpoint, которым guard сообщает `done`/`unknown` после вызова: пока их
  заменяет пессимистичная запись `sent` при allow.
