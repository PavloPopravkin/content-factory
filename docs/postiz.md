# Адаптер Postiz: draft, mapping, promote, reconcile

Источник: PLAN-PLATFORM F1 T1.9, 7.5 п.2b, 3, 3a; changelog H07, C02. Код: `publishers/postiz.py`, тесты: `tests/test_postiz.py` с фейком Postiz `tests/postiz_fake.py`. Строки Postiz даны по `postiz-cf` на v2.25.3.

## Почему так
Раньше адаптер слал `POST /posts type=now`. Это создаёт пост и запускает workflow одним вызовом, до того как фабрика могла записать связь "слот, канал, id поста". Guard Postiz не узнал бы пост и отказал бы (7.5 п.3). `type=now` ещё и перезаписывает дату текущим временем (`posts.service.ts:1190`), а хеш апрува v2 содержит `when_utc` до минуты (раздел 4, п.1).

Теперь пост сначала лежит в Postiz как DRAFT. DRAFT workflow не запускает (`posts.service.ts:964-966`), поэтому всё до promote не имеет публичного эффекта.

## Шаги

| # | Вызов | Журнал (`delivery.external_ids`) | Эффект |
|---|---|---|---|
| 1 | `POST /upload*` для каждого медиа | `uploads` | нет, файл в хранилище Postiz |
| 2 | `POST /posts type=draft` | `post_id`, `publish_date`, `stage=draft` сразу после ответа | DRAFT, workflow нет |
| 3 | `POST /posts type=update` с id | | то же состояние; контроллер проверяет пост как настоящую публикацию (длина, правила провайдера), чего DRAFT-create не делает (`public.integrations.controller.ts:209`) |
| 4 | `GET /posts` | `fingerprint`, `stage=verified` | чтение: состояние DRAFT, интеграция и провайдер совпадают, дата равна слоту |
| 5 | `PUT /posts/:id/status schedule` | `stage=promoting` ДО вызова, `promoted` после | единственный вызов, который запускает workflow |
| 6 | `GET /posts` в `reconcile` | | чтение |

`type` в `POST /posts` бывает только `draft` и `update` (`STATE_NEUTRAL_TYPES`, проверяется в `_body`). `update` не меняет состояние и не запускает workflow (`posts.service.ts:1210`, `posts.repository.ts:682`).

Заранее созданное зеркало (`lookup_draft`) проходит тот же путь: `publish` не доверяет его содержимому, а перезаписывает текст, медиа, settings и дату из слота через state-neutral `update` и только потом делает promote. Причина: после создания зеркала слот могли отредактировать и заново одобрить, а `GET /posts` не отдаёт медиа (`posts.repository.ts`), так что fingerprint подмену картинки не увидит (ревью T1.9, находки 1 и 3). Перед перезаписью черновик должен совпасть с записанным fingerprint: фабрика переписывает только то, что написала сама.

Обновление по id безопасно только после чтения: `POST /posts` ищет пост по id без фильтра организации (`posts.repository.ts:698`). Поэтому `upsert_draft(existing=...)` сначала читает черновик ключом своей организации и трогает только пост в состоянии DRAFT: чужой, опубликованный, поставленный в очередь или упавший пост получает отказ до любого `POST`.

## Выбранный путь promote
`PUT /posts/:id/status` со `schedule`. Он не трогает ни дату, ни текст (`posts.service.ts:1384`), значит хеш не меняется. Дата черновика равна времени слота с точностью до минуты, поэтому после promote workflow сразу просыпается: дата в прошлом даёт `sleep(0)`.

Отвергли:
- `type=now` на новом посте: перезаписывает дату, создаёт пост и стартует workflow раньше связи.
- Удалить DRAFT и создать `now`: то же плюс потеря id и превью `/p/<id>`.
- Повторный `POST /posts type=schedule` с id: заново отправляет весь payload, то есть смешивает "изменить содержимое" и "запустить". PUT status разделяет их.

## Что считается чем

| Ситуация | Результат |
|---|---|
| Отказ (4xx кроме rate limit), `PolicyBlocked`, расхождение черновика на любом шаге до promote включительно, пост зеркала не найден | `failed`. Пост остаётся DRAFT, повторять нечего: до PUT ничего публичного не было, а отклонённый PUT ничего не меняет |
| 429 с `Retry-After` на любом вызове | `PublishDeferred`, планировщик повторит |
| Обрыв, 5xx, мусор в ответе | `unknown` (`UnknownResult`), без повтора |
| Postiz `ERROR` и release id есть | `unknown`, id сохранён как part: пост опубликован, упал поздний шаг |
| Postiz `ERROR`, release id нет, журнал фабрики доказывает отказ guard | `failed` |
| Postiz `ERROR`, release id нет, доказательства нет | `unknown` (`markUnconfirmed` тоже пишет `ERROR`, `post.workflow.v1.1.2.ts:312`) |
| Зеркало найдено не в `DRAFT` (`QUEUE`, `PUBLISHED`, `ERROR`) при `publish` | `unknown` (`DraftMoved`): другой маршрут мог дать публичный эффект. Id записан в журнал до чтения, дальше его читает `reconcile` и сохраняет release id |
| `DRAFT` при `stage` draft/verified | `failed`: promote не запрашивался |
| `QUEUE` при `stage` draft/verified | `unknown`: поставлен не нашим promote |
| `QUEUE` при `promoting`/`promoted` | `accepted` |

Для `ERROR` по умолчанию получается `unknown`, потому что `guard_denied` по умолчанию возвращает `False` (fail-closed).

## Шабат и гейт
Адаптер без `gate` не пишет в Postiz: `publish`, `upsert_draft`, `promote` отказывают с `PolicyBlocked`. Адаптер без `checkpoint` не публикует: связь с постом осталась бы только в памяти, а PUT запустил бы workflow, о котором журнал не знает (`publish` отказывает с `PolicyBlocked` до первого запроса). `upsert_draft` до первого запроса проверяет, что слот, канал и медиа принадлежат друг другу и одному тенанту (`validate_slot_context`). Гейт вызывается перед каждым HTTP (`HttpPublisher.request`), в том числе между шагами протокола: окно шабата, начавшееся после проверки черновика, останавливает PUT. Исключение при вычислении гейта не глотается, шагов не будет. Список запретов в окне: `docs/automation-inventory.md`, строки про исходящие вызовы к Postiz.

## Крюки для остальных задач
- `reserve_post` ставит планировщик (rate budget и `send_gate`). Вызывается один раз за `publish`, до первого запроса.
- `lookup_draft(slot, channel) -> DraftRef | None` вернёт DRAFT-зеркало, созданное заранее через `upsert_draft`. Источник связи после T2/T4: `Slot.postiz_post_ids` (раздел 4). Пока крюк пуст, `publish` создаёт черновик сам. Крюк обязан вернуть зеркало именно этого слота и канала: `publish` перезапишет его содержимое из слота и не проверяет, чьё оно.
- `guard_denied(post_id) -> bool` должен вернуть `True` только если журнал `attempt` (миграция 003) доказывает отказ guard на шаге `send` и нет ни одной попытки `sent`/`unknown`/`done`. Подключает T1.5.
- `DraftRef.fingerprint` это sha256 того, что Postiz сам хранит (текст после очистки HTML, settings с `__type`, дата, интеграция). Хеш v2 и `/policy/admit` должны сверять с ним, а не с исходным `caption`.
