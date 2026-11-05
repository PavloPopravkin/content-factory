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

## Открыто после T2.5, мост в легаси autopost (2026-11-05)
- Движок autopost проверяет шабат и апрув один раз перед слотом (`engine.py:352-368`) и считает отпечаток по путям. Мост
  сужает это копиями по sha256 и хешем фабрики в записи (`cf.hash`), но полная гарантия требует общего `send_gate` в движке
  перед каждым каналом: T8.1. Пока его нет, обещание "доказанный шабат и апрув" до cutover на Postiz не даём (PLAN 10 п.5, H02).
- `media/cf` только растёт: мост ничего не удаляет. Уборка копий, на которые не ссылается ни одна запись плана и ни один
  `state.json`, нужна отдельной задачей (нельзя трогать файл, который ещё читает публикация).
- Мост экспортирует только `legacy_autopost`. Формат `yourhelp/autopost/slots.py` и шаг M4 для YourHelp этим не закрыты.
- Типа канала gbp в `config.Channel.type` нет (PLAN раздел 8): токен `gbp` для моста задаётся явно (`--map ID=gbp`).
  После появления типа добавить его в таблицу соответствия по умолчанию.
- Результаты движка (`state.json`, `posted.jsonl`) мост в `Delivery` не возвращает: фабрика не видит, что вышло через мост,
  и лимиты её `history()` их не считают. Импорт состояния: T8.3.
- Назначение (аккаунт) входит в хеш апрува только для `fb_page` и `ig`: токен следует из типа канала, `external_id` сверяется с `facebook.page_id`/`ig_id` конфига движка. Для gbp ни типа, ни id локации у канала нет, поэтому `--map ID=gbp` и локацию из конфига движка проверяет человек. Привязки пути рантайма к тенанту фабрики нет: `--target` указывает оператор, мост сверяет только аккаунты и часовой пояс (ревью T2.5, находка 2).
- Отмена в движке (`engine.py cancel`) не доходит до фабрики: следующий запуск моста вернёт запись, пока слот в фабрике одобрен. Один писатель плана это решение M4; выключить `cancel`/`text` движка или направить их в фабрику входит в T8.2. До этого останавливать пост нужно в фабрике.
- Порядок cutover канала: после `set_active_publisher(..., FACTORY)` до первого тика фабрики запустить `--apply` моста, он отзовёт запись из плана движка. Мост ловит смену владельца только в момент записи; запись, уже стоящая в плане, ждёт его следующего запуска. Это шаг T8.1.
- Слот, экспортированный позже `max_lateness_minutes` после своего времени, движок отметит `missed` с алертом Pavel'ю. Мост такие слоты не отсекает: отсечение сняло бы алерт у уже стоящих в плане записей.
- Слот, у которого часть каналов под фабрикой, а часть под легаси, получает в плане движка только легаси-каналы. Хеш
  в `cf.hash` относится ко всему слоту, отпечаток движка к экспортированной части.
