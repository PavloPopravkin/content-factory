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

## Открыто после T3.2, derivatives (2026-11-05)
- Если процесс, который держит ffmpeg, убит жёстко (SIGKILL, OOM), ffmpeg-потомок не увидит границу шабата и доживёт
  до конца кодирования. SIGTERM и SIGHUP закрыты (`SystemExit` и `finally`), SIGKILL нет. Лечится запуском пачки под
  systemd-юнитом/cgroup с остановкой по таймеру шабата (T1.10) или `PR_SET_PDEATHSIG`; в модуле пока нет.
  Остаточные `out_dir/.tmp-*` после такого падения чистит оператор.
- Запуск на S2 фоном и очередь вне модуля: он считает одну пачку последовательно (`python -m content_factory.library.derivatives`).
  По инварианту I4 из `docs/automation-inventory.md` долгие работы идут через общий раннер с дедлайном (T3.8), поэтому
  правило LEASE "старт запрещён, если `now + max_runtime > W.start`" и lease/очередь появятся там. Здесь ffmpeg стартует
  при любом `now < W.start` и убивается на границе; повтор после паузы безопасен за счёт индекса по sha256.
- Derivative не записывается в таблицу `Derivative` и не получает `postiz_media_path`: привязку к Asset делает
  импорт библиотеки (T3.1) и бот, этот модуль возвращает только sha256, путь и ffprobe-факты.
- Кроп 4:5 всегда по центру, без поиска лиц и объекта; рилс из ландшафта ставится на размытый фон. Если куратору
  понадобится точка фокуса, добавляется параметром `focus`, не отдельным профилем.
- Профили `gbp_1200`, `tg_doc` из раздела 4 плана не реализованы (в задаче T3.2 их нет).
- `source_sha256` теперь проверяется, поэтому оригинал читается целиком на каждый вызов, и на кэш-хите тоже. Для
  многогигабайтных видео это секунды чтения диска; если станет узким местом, нужен проверенный снимок оригинала.
- Входной контейнер видео ограничен MOV/MP4/Matroska. MPEG-TS, AVI и прочее отвергаются; добавлять по запросу, только
  форматы без ссылок на другие файлы.
