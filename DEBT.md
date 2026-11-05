# DEBT - Content Factory

## Открыто после phase 1
- Реальные staging smoke-тесты адаптеров и прав приложений не выполнялись по условиям задачи.
  Перед продом проверить нужные форматы, media limits и фактические внешние ID на отдельных тестовых каналах.
- Нужен операторский процесс сверки unknown с аудитом решения; сейчас доступны read-only hooks и журнал.
  Telegram Bot API не восстанавливает потерянные message_id, IG container ID не заменяет media ID.
- Postiz delete не удаляет опубликованный социальный объект; метод явно возвращает UnsupportedOperation.
- Pending job, принятый внешним сервисом до blackout, может завершиться позже независимо от фабрики.
  Перед продом определить допустимый запас до blackout и проверять задержки исполнителя.
- Медиа пока представлены путями/URL и метаданными. Приватный object storage, signed derivatives,
  согласия и QA относятся к следующим фазам; локальные оригиналы автоматически не раздаются.
- Авторизация операторов, AI-куратор, intake, UI, уведомления и webhook-сверка остаются вне первой фазы.

## Open from phase-1 cross-model review (2026-10-25)
Fixed in round 2: findings 1-4, 10, 12, 13, 14. Still open, P2:
- 5: interruptions that provably produced nothing public still end as failed/unknown (could be safely deferred).
- 6: Postiz adapter does not enforce documented media limits; `ERROR` with partial publication; `QUEUE` without deadline.
- 7: IG container polling sleeps inside the global lock.
- 8: `history()`/`slots()` unbounded and N+1.
- 9: reconcile rewrites state each tick, original error text lost, stuck deliveries need alerting.
- 11: tenant isolation is enforced at the database layer only; add service-layer checks with the admin/bot phases.

## Открыто после T1.2, платформенная схема (2026-11-05)
- `shabbat_locations` обязательны, но `planner.admit` и `send_gate` пока читают только `schedule.blackout`. Окно по
  локациям считает `shabbat.py` (T1.1); подключить его и убрать дубль координат в `blackout.sunset_shabbat`, иначе
  у тенанта два источника места шабата.
- `approval_mode` выводится из блока `approval`, класс для `required_for` пока только `Kind` (post, reel, story).
  Классы `donation` и `offer` требуют расширить `Slot.kind` (пересборка CHECK в `slot`), отдельным шагом.
- `member` без `postiz_user_id`: сопоставление пользователя Postiz из JWT добавит T5.1 через ALTER.
- `active_publisher`: значение в YAML только seed, расхождение YAML и базы молча игнорируется и не видно в `cf status`.
  Передача канала от legacy к фабрике слоты не дренирует: публикации legacy не попадают в `history()`, лимиты их не
  видят, а слоты, накопленные за теневой режим, могут уйти сразу после cutover. Закрывает T8.1 (generation/lease, drain).
- `schedule.per_channel_caps`: при планировании (L0) слот считается для всех его каналов, даже если доставлены не все (консервативно). При отправке (L1) счёт идёт по `Store.channel_attempts`, по времени доставки самого канала.
- `postiz_api_key_ref` и канал связаны конфигом (канал Postiz обязан брать ключ организации тенанта), но принадлежность `integration` этой организации публикатор не проверяет: сверка с API Postiz при подключении канала, T1.9.
- Журнал `attempt` защищён триггерами (идентичность неизменна, состояния идут вперёд, удаление запрещено), но резервацию и переход `sent -> denied` по доказательству отсутствия эффекта ещё никто не выполняет: T1.5.
- `attempt` и `ingress_update`: пока схема и модели. Протокол резервации (T1.5), `sent` до HTTP и перевод в `denied`
  только при доказанном отсутствии эффекта, как и приём апдейтов до ACK (T2.7), реализуют потребители.
- `bot_binding` и `ingress_update` вне правила "tenant_slug NOT NULL в каждой таблице" (список в `tests/test_storage.py`).
  Изоляцию там держат `bot_binding_tenant` и составной FK `ingress_update`; проверить на ревью T1.8.

## Open from T1.3 cross-model review (2026-11-05)
- Approval hash v2 is computed over the factory model, not over the post-Postiz execution payload (PLAN 4 п.1, H08).
  Missing inputs arrive with: facts digest (T1.4), kind/commerce gate (T1.2), draft-upsert with media normalized
  before approval, cover/alt, comments/thread, repeat (T1.9), guard recompute (T1.5). Each addition bumps
  `HASH_VERSION`. Until then a commerce slot must not be treated as guard-verified.
- `Store.approve(via=cli)` trusts the operator-supplied actor (local shell = DB trust). Real identity (tg_user_id,
  Postiz JWT) arrives with the bot and guard; commerce approvals must not rely on `cli` after that.
- Remote (URL) media bytes are never verified against `sha256`; only the address is pinned by the hash. Fixed
  properly by immutable derivatives with a verified digest (plan Derivative / T3.x).

## Открыто после T1.9, адаптер Postiz (2026-11-05)
Протокол и таблица исходов: `docs/postiz.md`. Закрыто: DRAFT, затем promote через `PUT status` (дата не меняется), связь журналится до promote, `ERROR` без доказанного отказа guard это `unknown`, `gmb` в `PROVIDERS` и в `Channel.type`, принадлежность интеграции организации (сервер отдаёт 400 на чужой id, адаптер сверяет провайдера по `providerIdentifier`).
- Всё про Postiz смоделировано по чтению кода `postiz-cf` (v2.25.3), а не живым вызовом: семантика `type=update`, неизменность `publishDate` при `PUT status`, окно `GET /posts`, очистка HTML. Первый тест фазы F2 на отдельном инстансе обязан это подтвердить; фейк `tests/postiz_fake.py` доказывает логику адаптера, а не Postiz.
- `guard_denied` не подключён: нужен читающий метод `Store` по таблице `attempt` (есть `denied`, нет `sent`/`unknown`/`done` для шага `send`) и установка в `scheduler.publisher_for`. Пока `ERROR` всегда `unknown`, это безопасно, но шумно. Закрывает T1.5.
- `lookup_draft` и `upsert_draft` пока никто не вызывает, зеркало заранее не создаётся: нужны `Slot.postiz_post_ids` (миграция) и шаг в конвейере слота (F2/F4). До этого `publish` создаёт черновик в момент слота.
- `Store.retry_delivery` обнуляет `external_ids`. Если 429 приходит после создания черновика (на update или PUT), слот откладывается, а повтор создаёт второй черновик; первый остаётся сиротой в Postiz. Он инертен (DRAFT, guard не знает его id), но виден в календаре. Лечится durable-связью слот-канал-пост из строки выше.
- Публичный `GET /posts` не отдаёт медиа (`image` не в select), поэтому адаптер не видит нормализацию Postiz (PNG в JPEG, `posts.service.ts:522-583`). `DraftRef.fingerprint` покрывает текст, settings, дату и интеграцию. Подмену картинки в зеркале закрывает перезапись из слота перед promote (ревью T1.9); окно между этим `update` и `PUT status` остаётся за guard (7.5 п.4), байты медиа в Postiz адаптер по-прежнему не читает. Хеш v2 пока не использует `fingerprint` (вместе с долгом T1.3 выше).
- Бюджет Postiz считает один токен на `publish`, а лимит `API_LIMIT` в форке считает каждый `POST /public/v1/posts` (`throttler.provider.ts:15`), то есть два: draft и update. При публикации чаще раза в 240 с Postiz ответит 429 на втором POST, после чего планировщик отложит доставку, а повтор создаст второй черновик (сирота, см. выше). Чинится ценой токена в `Store.consume_postiz_token` (долг отрицательными токенами, как в `postpone_postiz`) и вызовом `reserve_post` с ценой 2. Не сделано в T1.9: правка `storage.py` и `scheduler.py` пересекается с параллельными ветками T1.3 и T1.5 и сдвигает тайминг трёх тестов `test_review_round2.py`. Взять вместе со сверкой L4.
- Ответ `QUEUE` после promote не имеет дедлайна: `changePostStatus` глотает ошибки `startWorkflow` (`posts.service.ts:1403`), пост может стоять в `QUEUE` без workflow. Повторяет пункт 6 "phase-1 cross-model review", закрывается сверкой L4 со сроком.
- Адаптер без `gate` не пишет в Postiz, а `DryPublisher`, `TelegramPublisher`, `MetaPublisher` по-прежнему допускают пустой гейт. Выровнять отдельным шагом, когда гейт на базе `shabbat.py` станет общим.
