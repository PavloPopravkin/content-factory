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

## Шлюз Postiz OPS-3

Схема T0.3 в [DECISIONS.md](../DECISIONS.md). Внутренний `GET /policy/gate` ещё предстоит реализовать. Он решает, разрешён ли исходный запрос к Postiz в окне шабата. Вход человека остаётся на `POST /cf/sso`.

Прод Caddy на S2 отправляет `/_next/*`, `/api/*`, `/uploads/*` и `/favicon*` прямо на `4007`. Остальные запросы идут через `fanout_server.py` на `8912`. Эталон `/home/claude/caddy-sites/croscor-infra.caddy:34-43`. На стенде надо сохранить обе ветки и проверить, что решение шлюза применяется к обеим.

| Поведение в окне | Источник |
|---|---|
| Сохранить чтение публичного превью `/p/{id}`, его API и разрешённых производных медиа. Методы и пути перечислить явно. | Форк `de0f8f45`, `apps/frontend/src/app/(app)/(preview)/p/[id]/page.tsx:42`, `apps/backend/src/api/routes/public.controller.ts:54`, `var/docker/nginx.conf:20,36` |
| Закрыть запись комментариев на том же ресурсе. | Форк `de0f8f45`, `apps/backend/src/api/routes/public.controller.ts:81` |
| Закрыть аналитику Public API и управление webhook Postiz. GET аналитики может обновлять токен и обращаться к провайдеру. | Форк `de0f8f45`, `apps/backend/src/public-api/routes/v1/public.integrations.controller.ts:708`, `libraries/nestjs-libraries/src/database/prisma/integrations/integration.service.ts:596`, `apps/backend/src/api/routes/webhooks.controller.ts:22` |
| Сохранить пассивный вход Telegram `POST /cf/tg/{bot_id}` по действующему контракту. Остальные входящие webhook проверять по отдельности. | `src/content_factory/bot/gateway.py:398`, [инвентарь, раздел 3](automation-inventory.md#3-что-разрешено-в-окне-и-четыре-структурных-инварианта) |

Приёмка на стенде `postiz-cf-test` по M2 из инвентаря. Проверка `/launches` без сессии должна вернуть отказ во входе или перенаправление на экран входа. На прод 19.12 этот запрос вернул 307. Открыть превью выдуманного поста. В окне шлюз должен блокировать действия с внешним эффектом. При недоступной фабрике запрос к Postiz должен завершиться отказом. На этих проверках провайдеры остаются заглушками.

## Не в этой задаче

- Клиент guard в форке: перевод на этот транспорт (NEXT п.3б), список правок в guard-contract.md, раздел 10.
