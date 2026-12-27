# Контракт guard и фабрики (провод)

Единственный источник правды о проводе между guard форка Postiz (`postiz-cf`, патч P1) и policy API фабрики.
Решение: DECISIONS 2026-12-14 "Контракт guard и фабрики". Протокол взят у форка (FACTORY-PATCHES 13.3-13.4),
транспорт и ключ у фабрики. Расходится код с этим файлом, значит неправ код.

Код фабрики: `src/content_factory/api/policy.py` (транспорт), `admission.py` (решения), `guard_journal.py` (журнал
попыток, отчёт, состояние), миграция `012_guard_contract.sql`. Тесты: `tests/test_guard_contract.py`,
`tests/test_policy_api.py`, `tests/test_policy_automation.py`. Код форка: `factory-policy.client.ts`,
`factory-attempt.client.ts`, `factory-guard.ts`.

## 1. Транспорт

- `POST {CF_POLICY_URL}/policy/admit` и `POST {CF_POLICY_URL}/policy/report`, тело JSON (UTF-8), до 256 KiB.
  Больше = `413` без подписи. Редиректы не выполняются (клиент шлёт `redirect: error`).
- Заголовки запроса, все обязательны:

| Заголовок | Значение |
|---|---|
| `X-CF-Key-Id` | id организации Postiz (`Organization.id`) или `platform`. `[A-Za-z0-9_.:-]{1,128}` |
| `X-CF-Timestamp` | целые СЕКУНДЫ Unix, десятичные цифры, до 12 знаков. Миллисекунды дают `401` |
| `X-CF-Nonce` | `[A-Za-z0-9_-]{16,64}`, новый на каждый запрос (форк: 16 байт hex = 32 символа) |
| `X-CF-Signature` | hex HMAC-SHA256 (64 символа, строчные) |

- Строка подписи запроса, шесть строк через `\n` без `\n` в конце:

```
cf-policy-v1
<X-CF-Timestamp>
<X-CF-Nonce>
POST
<путь: /policy/admit или /policy/report>
<sha256(сырые байты тела), hex строчными>
```

- Ответ на подлинный запрос подписан ТЕМ ЖЕ ключом в заголовке `X-CF-Response-Signature` (не `X-CF-Signature`):

```
cf-policy-v1-response
<X-CF-Nonce запроса>
<HTTP-статус ответа, например 200>
<sha256(сырые байты тела ответа), hex строчными>
```

- Порядок проверки у фабрики: размер, заголовки, ключ по `X-CF-Key-Id`, HMAC по сырым байтам, свежесть
  `|часы транспорта - timestamp| <= 60 с`, одноразовость nonce (окно 120 с), разбор тела. Любой провал до nonce даёт
  `401` БЕЗ подписи ответа. Повтор nonce даёт `401` С подписью.
- Guard верит ответу, только если подпись ответа сошлась с его ключом и его nonce. Подпись привязана к nonce, статусу
  и байтам: чужой, старый или переписанный ответ не проходит.
- Клиент читает не больше 64 KiB ответа. При превышении лимита он закрывает чтение и возвращает ошибку политики.

### Ключ

| `X-CF-Key-Id` | Ключ HMAC | Что разрешено |
|---|---|---|
| id организации | `Organization.apiKey` этой организации. Фабрика берёт его из env-переменной с именем `postiz_api_key_ref` тенанта (та же переменная, что у адаптера Postiz) | reserve, step, report и `automation` для `agent_tool` своей организации (раздел 12) |
| `platform` | `CF_POLICY_HMAC_SECRET` фабрики = `CF_POLICY_PLATFORM_SECRET` форка, не короче 32 байт | Возможен `allow` для методов подключения Telegram из раздела 5 и для `automation` с `email`, `send`, `org: null` и `features: []` (раздел 12). `context: unclassified` и `phase: probe` всегда получают `deny`. На reserve, step по попытке и report всегда `403 platform_key` |

- Любой другой `allow` под ключом `platform` фабрика заменяет на подписанный `503`.
- Фабрика не стартует, если у тенанта с `postiz_org_id` нет ключа или он короче 16 байт, если ключ совпадает с
  платформенным или с ключом другой организации, если `postiz_org_id` равен `platform` или `cf-health-probe`.
- Ключ читается при старте. Владелец перевыпустил ключ в Postiz: подписи перестают сходиться, guard получает `401`,
  публикации стоят (fail-closed), пока фабрику не перезапустят с новым значением.
- Тело reserve несёт `org`. Он обязан совпасть с `X-CF-Key-Id`, иначе `403 org_key_mismatch`.

### Часы

Две разные функции времени у `create_app(clock=..., transport_clock=...)`, обе по умолчанию настоящие:
- часы транспорта: свежесть подписи и чистка nonce;
- часы решения: окно шабата, запас перед окном, опоздание слота, аренда, время записей журнала.

Стенд, который двигает часы решения в окно шабата, получает `403 shabbat_window`, а не `401`.

Журнал попыток написан часами решения, поэтому тик читает его теми же часами: `scheduler.tick(clock=...,
decision_clock=...)`. `clock` тика решает только его собственные ворота (срок слота, опоздание, blackout).
У `create_app(clock)` и `tick(decision_clock)` одно значение по умолчанию, `guard_journal.decision_clock`.
Стенд, который подменяет часы решения, передаёт одну и ту же функцию в оба места.

## 2. Ответы

| HTTP | Тело | Когда |
|---|---|---|
| 200 | `verdict: "allow"`, `allow: true` | admit разрешил; report принят |
| 403 | `verdict: "deny"`, `allow: false`, `reasons` | отказ политики |
| 401 | `code: "unauthorized"` | нет или плохая подпись, чужой ключ, старое время, повтор nonce |
| 400 | `code: "bad_request"` | тело не разобралось (подписано) |
| 404 | report: `code: "unknown_attempt"` | попытки нет или она чужой организации (подписано) |
| 409 | report: `code: "report_conflict"` | второй отчёт с другим содержимым (подписано) |
| 413 | `code: "too_large"` | тело больше 256 KiB (без подписи) |
| 503 | `code: "unavailable"`, `reasons: ["internal_error"]` | любая ошибка фабрики, база недоступна (подписано) |

Allow = ровно `200` + `verdict: "allow"` + верная подпись ответа. Для reserve ещё `attempt_id` и ключ организации.
Всё прочее guard читает как запрет. Отказ политики нарочно не 2xx: клиент, не прочитавший тело, остаётся закрытым.
Тело ответа: JSON с ключами по алфавиту, без пробелов. Ошибки admit: `{"allow":false,"code":…,"reasons":[…],"verdict":"deny"}`.

## 3. `POST /policy/admit`, `phase: "reserve"`

Перед каждым изменяющим методом провайдера. Лишние поля в теле запрещены (кроме содержимого `payload`).

```json
{"phase":"reserve","org":"<org id>",
 "integration":{"id":"<Integration.id>","providerIdentifier":"instagram","internalId":"<id канала>"},
 "post":{"id":"<Post.id>","organizationId":"<org id>","publishDate":"2026-11-04T11:55:00.000Z",
         "intervalInDays":null,"state":"QUEUE","creationMethod":"API","deletedAt":null},
 "method":"post",
 "payload":{"internalId":"<id канала>","posts":[{"id":"…","message":"…","settings":{…},
            "media":[{"type":"image","path":"<путь загрузки Postiz>"}]}]},
 "temporal":{"workflowId":"post_<id>","runId":"…","activityId":"…","attempt":1},
 "guard_flags":[]}
```

- Обязательны все восемь ключей верхнего уровня. `post` и `temporal` могут быть `null`. В `post` обязателен только `id`;
  даты с часовым поясом. `integration.id` и `integration.internalId` могут быть `null`.
- Шаг попытки по методу: `post`, `postPending` = `send`; `finalizePost` = `finalize`; `comment` = отказ
  `step_disabled:comment`; любой другой метод (plugs, `changeNickname`, `changeProfilePicture`) = отказ
  `method_disabled:<метод>`.
- `payload` для `send`: ровно один элемент `posts`. Сверяются `message` (строка как есть), `settings` (как есть,
  с `__type` и `post_type`), `media[i].path` (путь загрузки, который фабрика записала в `link_post`), пустота `alt`, `thumbnail`, `poll`. `media[i].sha256` необязателен; если guard его прислал, он
  должен совпасть с байтами актива. `media[i].type` не сверяется: upstream `updateMedia` ставит `image` любой загрузке
  (`posts.service.ts:556`), вид файла берётся из актива, привязанного по пути и sha256 (BM11, 15.12.2026). Дата берётся из `post.publishDate` с точностью до минуты, интеграция из
  `integration.id`. Для `finalize` содержимое не сверяется (`payload` = `{"pendingDigest":…}`). Сверяются версия слота
  опубликованного `send` этого тенанта и интеграция: `integration.id` finalize обязан совпасть с интеграцией этого
  `send` (форк берёт адресата финальной отправки из интеграции), иначе `integration_mismatch`; `null` тоже отказ.
  Организация: `org` = ключ (`org_key_mismatch`), `post.organizationId` = ключ, если guard его прислал
  (`post_org_mismatch`).
- Интеграция резервации записывается в попытку (`guard_attempt.integration_id`).
- Непустой `guard_flags` = `403` с причинами `guard_flag:<флаг>`. Ничего не резервируется, `GuardEvent` пишется.

Ответ allow (200):

```json
{"allow":true,"attempt_id":"<uuid>","code":"ok","content_hash":"<sha256>","lease_expires_at":"2026-11-04T12:05:00+00:00",
 "reasons":[],"slot_id":"…","step":"send","tenant":"…","verdict":"allow"}
```

Резервация (попытка) создаётся в той же транзакции, что и ответ, со статусом `in_flight` и арендой.

### Подтверждение продвижения

- Тик через `admission.link_post` сохраняет связь тенант × слот × канал × пост и пути фактических загрузок
  после проверки черновика. Следующая запись сохраняет `post_id` и стадию `promoting` в `delivery.external_ids`.
  PUT, который запускает workflow, возможен после обеих записей.
- Резервация и каждый шаг требуют доставку той же тройки тенант × слот × канал, совпадение `post_id` с постом
  резервации, стадию `promoting` или `promoted` и владельца канала `factory`. Стадии `draft` и `verified`
  оставляют guard закрытым. Окончательный отказ гейта или PUT закрывает доступ через `promotion_rejected: true`.
  При неопределённом исходе PUT стадия `promoting` сохраняется, поскольку workflow мог начаться.

### Аренда и fence

- Fence: на пару (пост, шаг) не больше одной живой резервации. Это частичный уникальный индекс в базе
  (`guard_attempt_fence`), а не соглашение кода.
- Аренда (`lease_seconds`, по умолчанию 300 с) держит только резервацию БЕЗ разрешённого шага (как у форка,
  FACTORY-PATCHES 13.3). Резервация без шага с живой арендой держит fence: вторая резервация получает
  `attempt_in_flight`.
- Аренда вышла без единого разрешённого шага: попытка `none`, fence свободен. Новая резервация забирает его и
  помечает старую `superseded_by` (составной ключ: та же организация, пост и шаг); шаги старой получают
  `attempt_superseded` навсегда, шаг до перехвата получает `lease_expired`.
- После первого разрешённого шага медленный запрос сам по себе не обрывает попытку. Каждый разрешённый шаг переносит
  `lease_until` на `шаг + 300 с`. Если к этому сроку отчёта ещё нет, попытка читается как `unknown` и блокирует
  новую резервацию.
  Часы тишины начинаются заново с каждым разрешённым шагом: попытка, которую тишина уже записала `unknown` (без
  отчёта), после нового разрешённого шага снова читается `in_flight`.
- Тишина и доставка (решение 14.12, раунд 3). `guard_journal.effective_state` вычисляет тишину по журналу для
  резервации и тика. Пока попытка молчит, журнал закрывает новые резервации пары (`attempt_already_used`).
  Владелец начатой попытки продолжает шаги по правилам раздела 4. Состояние и ошибка доставки служат оператору
  и проверкам здоровья. По отчёту `ok` без оставшегося сомнения обычная сверка переводит доставку из `unknown`
  в `published` (Postiz `PUBLISHED` с `releaseId`) или в `accepted` (пост ещё в очереди).
- Поздний эффект. Поздний отчёт с признаком неясного эффекта оставляет пару в `unknown` (раздел 7). Все следующие шаги
  замены и уже зарезервированной следующей фазы этого поста получают `attempt_superseded_late_effect`. Статус
  `PUBLISHED` в Postiz подтверждает наличие объекта, а поздний эффект оставляет доставку в `unknown` (раздел 7).
- Fence читает и журнал однофазного протокола (миграции 003/005, таблица `attempt`): строка `sent`, `unknown` или
  `done` того же шага даёт `attempt_already_used`, строка `sent`/`unknown` другого шага даёт `post_unknown`.
  `reserved` и `denied` ничего не отправили и fence не держат.

Двойная публикация одной пары возможна только при поломке guard, когда запрос ушёл без записанного `allow`.
Фабрика блокирует следующие шаги после позднего отчёта. Защиту от запросов вне журнала проверяет release gate
форка (behavior matrix BM06–BM08).

### Продолжение фазы

Продолжается только `finalize`. Новая резервация `finalize` допустима, только если все прошлые начатые попытки пары
`published` с отчётом `continuation: pending|ready`, и их не больше 20 (`continuation_limit`). Любой другой исход
(`unknown`, `partial`, `failed`, `published` без продолжения) для пары финален: `attempt_already_used`. `send` не
продолжается никогда, даже если отчёт прислал `continuation`. Пример: карусель Instagram зовёт `finalizePost` дважды
(контейнер, потом `media_publish`). Продолжение засчитывается только после разрешённого шага: отчёт с
`continuation` без единого разрешённого шага = `unknown` (фаза "идёт дальше", но фабрика ничего не разрешала), пара
закрыта.

## 4. `POST /policy/admit`, `phase: "step"`

ДО каждого не-GET/HEAD запроса внутри метода. Фабрика пишет шаг и вердикт в журнал в одной транзакции до ответа.

```json
{"phase":"step","attempt_id":"<uuid из reserve>","seq":1,
 "request":{"method":"POST","host":"api.telegram.org","path":"/sendMessage"},"prev_outcome":null}
```

- `seq` от 1, растёт на каждый вопрос. `path` без query и без токенов. `prev_outcome` = исход шага `seq-1`:
  `ok|throttled|rejected|ambiguous|denied|pending|null`.
- Ответ allow: `{"allow":true,"attempt_id":…,"code":"ok","reasons":[],"seq":1,"verdict":"allow"}`. Deny несёт те же
  `attempt_id` и `seq`.
- Попытка чужой организации или несуществующая: `403 unknown_attempt` (существование не раскрывается).
- Каждый шаг заново проходит правила резервации, которые могут измениться между запросами, тем же кодом
  (`_live_rules`). Он проверяет подтверждение продвижения, окно шабата и запас `send`, владельца канала и
  правила планировщика (`policy:*`). В них входят апрув текущей версии, лимиты, интервал, часы работы, blackout и
  отмена. Апрув перепроверяется по файлам (`Store.check_approval`):
  снятый или сброшенный из-за других байтов апрув даёт `approval_withdrawn`. Хеш канонического payload слота
  сверяется с хешем резервации: другой слот, медиа или конфиг канала дают `slot_changed`. `max_lateness` только у
  резервации `send`.
- Всё, что хранит база (слот, апрув, активы, конфиг канала, подтверждение продвижения), шаг читает ВНУТРИ той же
  транзакции `BEGIN IMMEDIATE`, что пишет шаг в журнал: запись, закоммиченная после любого раннего чтения, не
  проскочит. До замка идёт только перехеширование файлов (`Store.check_approval`): байты на диске вне базы, а хеш
  видео под замком держал бы всех писателей. Сброшенный им апрув чтение под замком видит.
- Fence шага опирается на `guard_attempt`, `guard_step` и поздние отчёты по посту. Состояние и ошибка доставки
  могут отставать от этих записей, если отчёт или разрешённый шаг пришёл во время сверки тика.

## 5. `phase: "step"` с `context`

```json
{"phase":"step","context":"connect","request":{"method":"POST","host":"api.telegram.org","path":"/sendMessage"}}
{"phase":"step","context":"unclassified","provider":"instagram","method":"newMethod",
 "request":{"method":"POST","host":"graph.facebook.com","path":"/v21.0/1/x"}}
```

- `connect`: изменяющий вызов Bot API при подключении канала, вне поста (`telegram.provider.ts`: сообщение
  "Connection Successful" и удаления вокруг него). Разрешены ровно `POST` на хост `api.telegram.org` с путём
  `/sendMessage` или `/deleteMessage`; любой другой запрос под `connect` = `403 connect_method_disabled`. Подпись
  только `platform`, под ключом организации `403 connect_needs_platform_key`. Решает окно шабата платформы:
  объединение мест ВСЕХ тенантов (и тех, у кого нет `postiz_org_id`) и базы платформы (файл мест установки, читает
  только фабрика: [shabbat.md](shabbat.md)). Вне окна `200 allow`, в окне `403 shabbat_window`.
- `unclassified`: метод провайдера без класса сделал не-GET. Всегда `403 unclassified_method:<method>`; запрос нужен для
  `GuardEvent` (`step = unclassified`, `path = unknown`).

## 6. `phase: "probe"`

`{"phase":"probe"}` под ключом `platform` (watchdog `health.py`). После подписи, записи nonce и разбора всегда
`403 {"allow":false,"code":"denied","reasons":["health_probe"],"verdict":"deny"}` с подписью. Решения и журнала нет.

## 7. `POST /policy/report`

После метода провайдера, успех или ошибка. Тело ровно как `ReportBody` форка, лишние поля запрещены.

```json
{"attempt_id":"<uuid>",
 "steps":[{"seq":1,"method":"POST","host":"api.telegram.org","path":"/sendMediaGroup","outcome":"ok","status":200,
           "ids":["101","102"]},
          {"seq":2,"method":"POST","host":"api.telegram.org","path":"/sendMediaGroup","outcome":"denied",
           "reasons":["shabbat_window"]}],
 "result":"error","error_class":"factory_denied","error_message":"…",
 "release":null,"releases":[],"continuation":null}
```

- `steps[].outcome`: `ok|throttled|rejected|ambiguous|denied|null`; `status`, `reasons`, `ids` необязательны;
  `seq` уникален. `ids` до 50 строк, `releases` до 50.
- Ответ `200 {"attempt_id":…,"ok":true,"state":"<состояние>"}` подтверждает отчёт после проверки подписи форком.
- Идемпотентность: тот же отчёт повторно = `200` с тем же `state`. Другой отчёт по той же попытке = `409
  report_conflict`, первый остаётся.
- Ключ `platform` = `403 platform_key`. Чужая или неизвестная попытка = `404 unknown_attempt`.
- Guard, отказавший сам после `allow` (сломан локальный инвариант), шлёт отчёт `steps: []`, `result: "error"`,
  `error_class: "factory_denied"`: попытка `none`, fence свободен сразу.

### Состояния попытки

Выводятся из того, что фабрика РАЗРЕШИЛА (журнал шагов), и исходов из отчёта:

| Состояние | Условие |
|---|---|
| `in_flight` | отчёта нет; без шага аренда жива, после последнего разрешённого шага не прошёл срок тишины |
| `none` | аренда вышла до первого разрешённого шага либо отчёт подтверждает отсутствие эффекта. Для `throttled` отчёт должен прийти вовремя. Локальный `denied` подтверждает отсутствие эффекта и после срока тишины. |
| `unknown` | у разрешённого шага нет исхода, исход `ambiguous` или к сроку тишины всё ещё нет отчёта. Сюда же относятся ушедший запрос без записанного разрешения, поздний `throttled` или `denied` с признаком отправки, `ids` либо `release` без разрешённого `ok` или в позднем отчёте, и `continuation` без разрешённых шагов. |
| `partial` | был разрешённый `ok`, потом `rejected`, `denied` или `result: "error"` |
| `published` | все разрешённые шаги `ok` (`throttled` между ними допустим), хотя бы один `ok`, `result: "ok"` |
| `failed` | есть `rejected`, без `ok`, `ids`, `release` и других признаков `unknown` |

Отчёт утверждает только то, что фабрика разрешила. Если шаг без разрешения с `outcome: null` содержит HTTP-статус или
`ids`, запрос мог уйти и попытка получает `unknown`. Для `published` или `partial` с `ids`, `release` или `releases`
нужен разрешённый шаг с исходом `ok` и отчёт до `lease_until`. При наступлении срока или позже такой отчёт даёт
`unknown` даже с разрешённым `ok` и `continuation: pending` или `ready`. Все полученные id сохраняются.
`result: "error"` при всех `ok` даёт `partial`, если отчёт не оставил сомнения. Чистый поздний отчёт `ok` без
id платформы и релизов разрешает сомнение из-за тишины. Поздний отчёт с признаком эффекта по истёкшей резервации
`none` переводит её в `unknown`. Этот `unknown` удерживает fence и закрывает следующие шаги, в том числе у замены
и уже зарезервированной следующей фазы (раздел 3). `partial`, `published`, `failed` и `none` по отчёту финальны
(триггер базы).

### Журнал доставки

- Каждый `steps[].ids` и каждый `release`/`releases[].postId` сразу становится строкой `part` доставки слот x канал
  (`kind = step` или `post`). `part` = публичный эффект: `Store.defer` такую доставку не откладывает, сбой после неё
  читается как `unknown`.
- Состояние доставки пишет тик, не отчёт (иначе гонка с `PostizPublisher.publish`: `published` терминален).
  `scheduler._wire_guard_journal` подключает журнал к адаптеру: `ERROR` Postiz становится `failed`, только если все
  попытки поста `none` или `failed`; пост, который Postiz ещё показывает живым, становится `unknown`, пока попытка
  поста `unknown` или `partial`. Поздний эффект оставляет сверяемую доставку `unknown` даже при `PUBLISHED` с
  `releaseId`. Сверка читает и старый журнал `attempt` (`sent`/`unknown` = `unknown`, `done` = `published`),
  аренду считает по часам решения (раздел 1, "Часы").
- После сверки и до планирования отправок тик проверяет завершённые (`published` и `failed`) доставки Postiz.
  Допуск шага, сверка и эта проверка считают эффект поздним, если в журнале записан `unknown` с `reported_at`
  и при этом заполнено `superseded_by` либо `reported_at >= lease_until`. Попытка должна совпадать с доставкой
  по тенанту, слоту, каналу и id поста Postiz в квитанции. Импортированные доставки пропускаются. Тик переводит
  подходящую доставку в `unknown` и в той же транзакции пишет событие `delivery_guard_late_effect`, сохраняя квитанции и части.
  Отчёт, записанный после этой проверки, увидит следующий тик. Доставка в `unknown` доступна для сверки чтением
  и исключена из повторных отправок.

## 8. Причины отказа

Причины перечисляются все сразу; значений контента в них нет, только пути полей.

| Причина | Где | Значение |
|---|---|---|
| `platform_key` | reserve, step, report, agent_tool | операция требует ключ организации |
| `org_key_mismatch` | reserve, agent_tool | `org` в теле не равен `X-CF-Key-Id` |
| `comments_disabled` | agent_tool | в `features` запрошены комментарии |
| `email_needs_platform_key` | email | email подписан ключом организации |
| `email_request_disabled` | email | под ключом `platform` нарушена комбинация `org: null`, `action: "send"`, `features: []` |
| `guard_flag:<флаг>` | reserve | guard нашёл сломанный инвариант сам |
| `step_disabled:comment`, `method_disabled:<метод>` | reserve | комментарии, plugs, смена ника и аватара выключены |
| `unknown_post` | reserve | поста нет в `postiz_post` (не прошёл через фабрику) или `post: null` |
| `post_tenant_mismatch` | reserve | пост принадлежит другому тенанту |
| `post_org_mismatch`, `post_deleted`, `post_repeat` | reserve | строка `Post` другой организации, удалена, повторяется (`intervalInDays`) |
| `content_mismatch:<путь>` | reserve send | отправляемое не равно утверждённому payload (`Store.payload`) |
| `content_mismatch:posts`, `content_mismatch:media` | reserve send | `payload.posts` не один элемент; медиа без `path` |
| `media_link_stale` | reserve send | загрузки в `postiz_post_media` не соответствуют активам слота |
| `approval_hash_mismatch` | reserve | хеш по данным guard не равен хешу апрува |
| `policy:<текст>` | reserve, step | `planner.admit`: апрув, лимиты, интервал, часы работы, blackout, отмена, `missed` |
| `max_lateness` | reserve send | слот опоздал больше `schedule.max_lateness_minutes` |
| `slot_changed` | reserve, step | слот, медиа, конфиг канала или связи поменялись (на шаге: хеш payload не равен хешу резервации); finalize после `send` другой версии |
| `integration_mismatch` | reserve finalize | `integration.id` не равен интеграции опубликованного `send` или `null` |
| `delivery_missing` | reserve, step | нет доставки для тенанта, слота и канала поста |
| `promotion_unproven` | reserve, step | отсутствует подходящая стадия продвижения, ID поста отличается либо адаптер записал окончательный отказ |
| `channel_owner:<кто>` | reserve, step | канал ведёт другой публикатор |
| `shabbat_window`, `shabbat_deadline`, `shabbat_unknown` + `shabbat_error:<код>` | reserve, step, connect, automation | `shabbat_window` означает закрытое окно, `shabbat_unknown` ошибку вычисления. Код `error_no_baseline`: файл мест платформы не читается, отказ получает каждый вызов. `shabbat_deadline` применяется к публикации с медиа (15 мин фото, 60 видео) |
| `attempt_in_flight` | reserve | живая резервация держит fence |
| `attempt_already_used` | reserve | пара уже начата и не продолжается (в том числе по старому журналу `attempt`) |
| `continuation_limit` | reserve | больше 20 продолжений |
| `post_unknown`, `post_partial` | reserve | другой шаг поста в сомнении (в том числе по старому журналу) |
| `finalize_without_send` | reserve finalize | нет опубликованного `send` этого поста |
| `unknown_attempt` | step | попытки нет или она чужая |
| `attempt_closed` | step | отчёт уже пришёл |
| `attempt_superseded` | step | аренда вышла, fence забрала другая резервация |
| `attempt_superseded_late_effect` | step | поздний отчёт оставил эффект поста в `unknown`, включая случай с вытесненной резервацией предыдущей фазы |
| `lease_expired` | step | аренда вышла до первого разрешённого шага |
| `prior_step_ambiguous` | step | у прошлого шага исход `ambiguous` |
| `step_repeated` | step | этот `seq` уже спрашивали |
| `slot_cancelled`, `approval_withdrawn` | step | оператор отменил слот; апрув снят или сброшен (байты не те) |
| `connect_method_disabled` | connect | запрос не `POST api.telegram.org /sendMessage` или `/deleteMessage` |
| `connect_needs_platform_key` | connect | `connect` подписан ключом организации |
| `unclassified_method:<метод>` | context | метод без класса |
| `health_probe` | probe | проба watchdog |

## 9. Золотые векторы

Проверяет `tests/test_guard_contract.py`; форк должен проверить те же байты в своём jest.

Вектор A, шаг под ключом организации:

```
key        golden-org-key-do-not-use-0001
timestamp  1793793600
nonce      00112233445566778899aabbccddeeff
path       /policy/admit
body       {"phase":"step","attempt_id":"0b7e3c1a-golden","seq":1,"request":{"method":"POST","host":"api.telegram.org","path":"/sendMessage"},"prev_outcome":null}
sha256     ba49ab1738360fd4a10fc916e4beab5ede7e083f0ca3876e4bc0b64fbb3f3c9d
signature  4ae8d99b1ef9bd615d58439f39e7726c6aac24d10ec6796e5fd3d47875b8f6b4

response status  200
response body    {"allow":true,"attempt_id":"0b7e3c1a-golden","code":"ok","reasons":[],"seq":1,"verdict":"allow"}
response sha256  5b06153e498230dca92c9ae74206a355435370f72cd4e1d579b48310288b048a
response signature (X-CF-Response-Signature)  66912f1c36ae30b0183e3460104b768061a000bae8617234d6fb58a3d95bf85a
```

Вектор B, проба под ключом `platform` (настоящий сервер отвечает этими байтами при `transport_clock` = 1793793600):

```
key        golden-platform-secret-do-not-use-000001
timestamp  1793793600
nonce      00112233445566778899aabbccddeeff
path       /policy/admit
body       {"phase":"probe"}
sha256     b065a7ff3c7c432a9ade26ca4a7c14e44770245af09d8d1bfbc2a3b324d4845f
signature  a3a6032cab6b55274891c5cee8fd64fe0bc14109cec7c9c07b023c967756ed3e

response status  403
response body    {"allow":false,"code":"denied","reasons":["health_probe"],"verdict":"deny"}
response sha256  8a67a1b4ca0b23221e0c444818ea81659d9cf5139f3c57dfc9768f76c801099e
response signature  219713bfb386cfefb8c96258d249146b5c29e325389e4b17852a190482421fc7
```

## 10. Что меняется в форке (вход для шага NEXT 3б)

1. `signRequest`: строка из раздела 1 вместо `{timestamp}.{nonce}.{тело}`; `path` = `/policy/admit` или
   `/policy/report`; sha256 тела, а не само тело.
2. `x-cf-timestamp` в секундах (`Math.floor(now() / 1000)`), не в миллисекундах.
3. Подпись ответа читать из `x-cf-response-signature`; `signResponse` = строка из раздела 1 со статусом ответа.
4. `admit`: `403` с верной подписью ответа читать как `deny` с `reasons` из тела (сейчас `policy_http_403`); allow
   только при `200`, `verdict: "allow"` и верной подписи. `401`, `413` и любой ответ без верной подписи = deny.
5. `report`: успех = `200` и `ok: true`; `409 report_conflict` не повторять. Желательно проверять подпись ответа.
6. `CF_POLICY_PLATFORM_SECRET` = тот же секрет, что `CF_POLICY_HMAC_SECRET` фабрики, не короче 32 байт (сейчас форк
   требует 16).
7. Тестовую фабрику `FakeFactory` перевести на тот же транспорт и коды: `403` на deny, `attempt_already_used`,
   `attempt_in_flight`, `attempt_superseded`, `attempt_superseded_late_effect`, `lease_expired` (только до первого
   шага), `prior_step_ambiguous`, `integration_mismatch`, `connect_method_disabled`; состояние `partial` при
   `result: "error"` с `ok`-шагами; `release` без разрешённого шага с `ok` и `continuation` без разрешённого шага =
   `unknown`, не `published` и не `none`; шаг с `outcome: null`, но со статусом или `ids` = запрос ушёл; продолжение только у `finalizePost`.
8. jest: оба золотых вектора раздела 9 байт-в-байт.
9. FACTORY-PATCHES 13.3: ссылка на этот файл вместо своего описания подписи.
10. Connect-ворота шлют `host` настоящего Bot API. Если на стенде `baseApiUrl` указывает на заглушку, заглушка
    должна отвечать под алиасом `api.telegram.org`: другой хост фабрика отклонит (`connect_method_disabled`).
    Правки кода форка это не требует, это правило стенда.

## 11. Открытые риски

- Медиа привязаны к пути загрузки Postiz, а не к байтам: опора на то, что хранилище Postiz не перезаписывает путь
  (FACTORY-PATCHES 13.6.4, 13.6.12). Если окажется иначе, `sha256` в `media[i]` станет обязательным.
- `message` сверяется строкой: если Postiz нормализует HTML перед провайдером, фабрика ответит
  `content_mismatch:...text` (fail-closed). Проверить на стенде T4.7.
- Путь `media[i].path` в аргументах провайдера должен совпасть с тем, что вернул `/upload` (после `updateMedia`).
  Проверить на стенде.
- Админка (`/factory/journal`, счётчик зависших попыток) читает старую таблицу `attempt`, которую новый протокол не
  пишет (DEBT).

## 12. `POST /policy/admit`, `phase: "automation"` (NEXT 3d)

Запрос перед запуском инструмента агента или отправкой непубликационного письма Postiz.
Применяются подписи, одноразовый nonce в `X-CF-Nonce`, часы решения и формат ответа из разделов 1 и 2.

```json
{"phase":"automation","org":"<org id>","surface":"agent_tool","action":"<имя инструмента>","features":[]}
{"phase":"automation","org":null,"surface":"email","action":"send","features":[]}
```

Все пять полей обязательны. `org` имеет тип `string` (до 128 символов) или `null`, `action` является непустой
строкой, `features` является массивом, допустимый элемент которого `"comments"`. Лишние поля, в том числе `nonce`,
и значения вне схемы дают подписанный `400 bad_request`.

- `agent_tool` разрешён только с ключом существующей организации и её `org` в теле. `"comments"` в `features`
  даёт `403 comments_disabled`. Окна шабата берутся у тенанта этой организации и у платформы.
- `email` разрешён только с ключом `platform` и ровно с параметрами из примера. Решение учитывает объединение окон
  всех тенантов, включая тенантов без `postiz_org_id`, и платформы. Для обеих поверхностей проверяется само окно,
  без запаса на загрузку медиа.
- Разрешение на `email` распространяется только на непубликационную почту, например дайджест. Публикация постов и
  изменяющие вызовы провайдеров проходят свои проверки `reserve` и `step`. Для подключения Telegram действует
  отдельное правило раздела 5. Разрешение `automation` действует на проверенный инструмент или отправку письма и
  не создаёт попытку публикации или право на `/policy/report`.
- Ответ `200` содержит `allow: true`, `verdict: "allow"`, `code: "ok"` и `reasons: []`. Подтверждённый подписью
  `403` с `code: "denied"` означает, что текущую отправку письма следует пропустить. Ошибки транспорта и фабрики
  идут по пути ошибок и повторов клиента. Ошибка проверки подписи запроса даёт неподписанный `401`, а повтор nonce
  с подлинной подписью даёт подписанный `401`.
- Каждый `403` этой фазы записывается в `guard_event` с ключом из `X-CF-Key-Id`, тенантом подписавшей организации
  (или `null` для `platform`), причинами и временем решения. `path` равен `agent` для `agent_tool` и `unknown` для
  `email`, `step` равен `unknown`. Идентификаторы поста и попытки пусты, `slot_id` равен `null`.
