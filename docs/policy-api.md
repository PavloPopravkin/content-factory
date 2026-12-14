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

## Продвижение черновика фабрикой

1. Тик открывает доставку и подключает `admission.link_post` к `PostizPublisher`. Адаптер создаёт или обновляет
   черновик с `publish_date = Slot.at` и проверяет его.
2. Адаптер сохраняет связь тенант × слот × канал × пост в `postiz_post` и пути фактических загрузок по порядку
   активов в `postiz_post_media`. Повторная привязка того же поста заменяет пути. Второй пост для той же пары
   слот × канал отклоняется.
3. После записи связи адаптер сохраняет `post_id` и `stage: promoting` в `delivery.external_ids`, затем
   вызывает `PUT /posts/:id/status` без смены даты. Сбой любой из двух записей останавливает PUT. Подтверждение
   очереди даёт `promoted`. Окончательный отказ последнего гейта или PUT сохраняет `promotion_rejected: true`.
   Неопределённый исход PUT сохраняет `promoting`. При явном rate limit повтор использует тот же черновик.

Резервация и каждый шаг требуют совпадения связи и `external_ids.post_id` для того же тенанта, слота и канала
фабрики, стадии `promoting` или `promoted` и отсутствия отметки отказа. Связанный черновик с доставкой,
которая не дошла до продвижения, получает `promotion_unproven`. Без строки доставки причина `delivery_missing`.
Состояние и ошибка доставки служат оператору. Повтор попытки ограничивает журнал guard, в том числе старый fence.

Тик подключает журнал попыток к адаптеру Postiz (`scheduler._wire_guard_journal`). Сверка читает `ERROR` как
`failed` только при доказанном отсутствии эффекта и держит пост `unknown`, пока его попытка в сомнении.

## Проба живости

Watchdog (`health.py`, [health.md](health.md)) раз в минуту шлёт `{"phase":"probe"}` под ключом `platform` и ждёт
подписанный `403 health_probe` (guard-contract.md, раздел 6). Решения и `GuardEvent` нет.

## Не в этой задаче

- Шаттер OPS-3 (Caddy `forward_auth` на `/cf/auth`): в инвентаре строка OPS-3 по-прежнему `plan:T1.5`. Список
  разрешённых путей фиксирует T0.3 по реальному Caddy.
- Клиент guard в форке: перевод на этот транспорт (NEXT п.3б), список правок в guard-contract.md, раздел 10.
