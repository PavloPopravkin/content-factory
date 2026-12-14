# Policy API: `POST /policy/admit` и `POST /policy/report`

Провод (транспорт, ключи, тела запросов и ответов, вердикты и причины, аренда, состояния попыток, коды ошибок, золотые
векторы) описан в одном месте: [guard-contract.md](guard-contract.md). Этот файл только о запуске и о том, что фабрика
обязана сделать на своей стороне. Однофазный протокол T1.5 (`AdmitRequest` с `op_id`, общий секрет) заменён
14.12.2026 (DECISIONS "Контракт guard и фабрики").

Код: `src/content_factory/api/policy.py`, `admission.py`, `guard_journal.py`, миграции `005_policy_admit.sql` и
`012_guard_contract.sql`. Тесты `tests/test_policy_api.py`, `tests/test_guard_contract.py` и `tests/test_policy_automation.py`.

## Сквозная проверка контракта

Запусти проверку с тестовыми зависимостями фабрики и зависимостями форка Postiz.

```bash
.venv/bin/python -B scripts/check_postiz_policy.py /path/to/postiz-cf
```

Тест поднимает policy API на loopback. `PolicyClient` резервирует слот, разрешает шаг и отправляет отчёт.
Тест читает внешние ID из SQLite и проверяет отказы по ключам. После перевода часов агент и письмо получают отказ по шабату.

## Запуск

```
CF_POLICY_HMAC_SECRET=<не короче 32 байт>  CF_DB=.cf/content_factory.sqlite3  CF_TENANTS_ROOT=tenants \
  <для каждого тенанта с postiz_org_id: переменная с именем его postiz_api_key_ref = Organization.apiKey> \
  uvicorn content_factory.api.policy:app_from_env --factory --host 127.0.0.1 --port 8090
```

Старт падает, если секрет платформы короче 32 байт, нет ни одного тенанта с `postiz_org_id`, имя каталога тенанта не
совпадает со `slug`, две организации совпадают, у организации нет ключа или он короче 16 байт, ключи совпадают между
собой или с секретом платформы, `postiz_org_id` равен `platform` или `cf-health-probe`. Тенанты и ключи читаются один
раз при старте: правка YAML или перевыпуск ключа в Postiz требуют рестарта. Секреты лежат в vault (`inv-add`).
Процесс не берёт `Store.lock()`: тик держит этот замок, пока говорит с Postiz, а Postiz зовёт policy API внутри этого
вызова.

## Что фабрика обязана делать на своей стороне

1. До того как Postiz-workflow может стартовать, вызвать `admission.link_post(store, tenant, slot_id, channel_id,
   postiz_post_id, media_paths)`: пост появляется в `postiz_post`, пути загрузок по порядку активов слота в
   `postiz_post_media`. Повтор для того же поста заменяет пути (перезагрузка черновика). Второй пост для той же пары
   слот x канал отклоняется.
2. До продвижения черновика вызвать `store.begin_delivery(...)`: без открытого fence (`submitting`/`accepted`)
   резервация получает `delivery_missing`. Так "Опубликовать сейчас" в UI на черновике фабрики не проходит.
3. Создавать черновик с `publish_date = Slot.at` и продвигать через `PUT /posts/:id/status` без смены даты.
4. Тик подключает журнал попыток к адаптеру Postiz (`scheduler._wire_guard_journal`): сверка читает `ERROR` как
   `failed` только при доказанном отсутствии эффекта и держит пост `unknown`, пока его попытка в сомнении.

## Проба живости

Watchdog (`health.py`, [health.md](health.md)) раз в минуту шлёт `{"phase":"probe"}` под ключом `platform` и ждёт
подписанный `403 health_probe` (guard-contract.md, раздел 6). Решения и `GuardEvent` нет.

## Не в этой задаче

- Шаттер OPS-3 (Caddy `forward_auth` на `/cf/auth`): в инвентаре строка OPS-3 по-прежнему `plan:T1.5`. Список
  разрешённых путей фиксирует T0.3 по реальному Caddy.
- Клиент guard в форке: перевод на этот транспорт (NEXT п.3б), список правок в guard-contract.md, раздел 10.
