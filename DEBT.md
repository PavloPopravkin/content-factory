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
- Журнал `attempt` защищён триггерами (идентичность неизменна, состояния идут вперёд, удаление запрещено). `sent` при allow и `denied`/`unknown` при отказе пишет `/policy/admit` (T1.5); перевод `sent -> denied` по доказательству отсутствия эффекта и `-> done` ещё никто не выполняет: сверка T6.3.
- `ingress_update`: пока схема и модели. Приём апдейтов до ACK реализует T2.7.
- `bot_binding` и `ingress_update` вне правила "tenant_slug NOT NULL в каждой таблице" (список в `tests/test_storage.py`).
  Изоляцию там держат `bot_binding_tenant` и составной FK `ingress_update`; проверить на ревью T1.8.

## Open from T1.3 cross-model review (2026-11-05)
- Approval hash v2 is computed over the factory model, not over the post-Postiz execution payload (PLAN 4 п.1, H08).
  Missing inputs arrive with: facts digest (T1.4), kind/commerce gate (T1.2), draft-upsert with media normalized
  before approval, cover/alt, comments/thread, repeat (T1.9), guard recompute (T1.5, done for the fields the model has). Each addition bumps
  `HASH_VERSION`. Until then a commerce slot must not be treated as guard-verified.
- `Store.approve(via=cli)` trusts the operator-supplied actor (local shell = DB trust). Real identity (tg_user_id,
  Postiz JWT) arrives with the bot and guard; commerce approvals must not rely on `cli` after that.
- Remote (URL) media bytes are never verified against `sha256`; only the address is pinned by the hash. Fixed
  properly by immutable derivatives with a verified digest (plan Derivative / T3.x).

## Открыто после T1.5, `/policy/admit` (2026-11-05)
- Пока никто не вызывает `admission.link_post` и не начинает fence до продвижения поста: это T1.9 (draft-upsert). До него
  каждый вызов guard получит `unknown_post`/`delivery_missing`, а текущий адаптер шлёт `type: now` с датой "сейчас" и даст
  `content_mismatch:when_utc`. Это ожидаемо: guard нигде не развёрнут.
- Таблица `postiz_post` и `postiz_post_media` написана здесь, потому что admit без неё не может отличить свой пост от чужого.
  Если T1.9 заведёт свою связь слот-пост, при интеграции остаётся одна (номер миграции 005 тоже может столкнуться).
- `sent` пишется при allow, до реального вызова (пессимистично). Падение guard между allow и HTTP оставляет шаг в `sent`,
  его снимает только сверка; двухфазный вариант (`reserved` -> `sent` по отчёту guard) требует endpoint и клиент T4.9.
- `/policy/admit` не знает шагов `plug` и `repeat`: guard обязан слать их как `comment` (запрещён). Отдельный шаг
  потребует пересборки CHECK в `attempt`.
- Общий секрет HMAC на все организации, ротация только рестартом обеих сторон. Это отклонение от PLAN 7.5 п.5 ("секрет
  организации"): guard живёт в одном процессе Postiz и держал бы ключи всех организаций, отдельной границы это не даёт
  (DECISIONS 2026-11-05, `op_id`, пункт д). Пересмотреть, если guard разнесут по процессам организаций.
- `op_id` придумывает клиент guard (T4.2, T4.9). Если retry-обёртка возьмёт его из счётчика HTTP, повтор мутации
  пройдёт как новая. Это проверка клиента: тест стенда "500 от провайдера даёт `unknown` и один внешний объект" (T4.9).
- Нет нижней границы времени: admit не отказывает, если `now` раньше `Slot.at` (дата в хеше совпадает со слотом, а лимиты и
  шабат считаются по реальному `now`). Решит T1.9, когда станет ясно, продвигает ли фабрика черновик ровно в слот.
- `attempt` (003) не привязан внешним ключом к `postiz_post`: тенант строки там верен потому, что его берёт admit из связи.
  Если строки `attempt` начнёт писать кто-то ещё (сверка T6.3), добавить проверку.
- `Store.check_approval` перехеширует локальные файлы на каждом вызове admit (как и `send_gate`). Для больших видео это
  секунды на шаг; закрывает кеш пина по (путь, mtime, size) вместе с неизменяемыми derivatives (T3.2).
- Хеш v2 по-прежнему не видит преобразований Postiz (теги, HTML, нормализация медиа), обложки и alt, comments, repeat и
  digest файла фактов: сверка идёт со строкой `caption`, которую фабрика сама положила в пост. Появление полей поднимает
  `HASH_VERSION` и `admission.observed_payload`.
- Тенанты читаются при старте процесса; правка YAML требует рестарта API. Таблица `policy_nonce` чистится при вызовах, а
  не по таймеру.
- OPS-3 (forward_auth `/cf/auth`) помечен в инвентаре как `plan:T1.5` и здесь не сделан: список разрешённых путей зависит
  от T0.3 по реальному Caddy.
