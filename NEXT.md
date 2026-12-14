# NEXT - content-factory

Смотритель ведёт с 14.12.2026. С 14.12 очередь и чаты ведёт Codex. Правила цикла в брифе смотрителя. "Сделано" старше суток уходит в NEXT-DONE.md.

## Курс (обновлено 2026-12-14)
- Последнее слово Pavel'я 05.11.2026: одна большая система через Postiz, админка в Postiz, бот как Your Help, рой агентов, после работы проверять и доделывать (MANIFEST "Правила проекта").
- Сделано к 14.12: ядро политики F1 (без T1.7, T1.8), бот и апрув F2 (без T2.3, T2.6), библиотека и куратор F3 (без T3.5, T3.6), форк Postiz F4 (P1-P6, без T4.7, T4.8, T4.11), админка F5 целиком. Ветка `platform`, форк `~/www/postiz-cf` ветка `cf`, кандидат `cf-v2.26.0`.
- Запустили изолированный стенд `postiz-cf-test`. Слот фабрики прошёл черновик, guard и публикацию в заглушку Telegram.
- Следующее крупное: подключить BM02-BM15 к стенду (T4.7). BM01 прошёл через четыре входа. Начаты BM02-BM04.
- Импорт YourHelp и журнала WWG (T1.6) уже в `platform`. После стенда идёт shadow WWG (F7). Вопросы раздела 13 PLAN-PLATFORM считаю решёнными по рекомендациям плана (правило 24.11).

## Одобрено

### 5. Тестовый стенд postiz-cf-test (T4.7) и сквозной прогон
- ведёт к: цель манифеста "Postiz как исполнитель... smoke всех типов постов"; слово Pavel'я 05.11 "через Postiz".
- план: Fable 14.12, вариант A. Тонкий образ `postiz-cf-test:v2.26.0-cf1-stand` = локальный upstream v2.26.0 + dist backend и orchestrator, собранные на S3 (~0,1 ГБ на S2). Свой compose без `container_name`, только сети проекта, порт 127.0.0.1:4017. Заглушка провайдеров `cft-fake` с алиасами хостов соцсетей. Фабрика в контейнере `cft-factory`. Потом BM01-BM15.
- критерий: `docker compose -p postiz-cf-test ps` здоров; прод Postiz отвечает как раньше, время старта его контейнеров не изменилось; слот demo-тенанта проходит DRAFT -> PUBLISHED, у заглушки ровно одна отправка, внешний ID в журнале; часы решения в окне шабата дают deny с причиной shabbat, у заглушки 0 запросов; `behavior-matrix.sh` без FAIL, BM16 остаётся TODO.
- бюджет: 3 дня после п.3 (п.4 rebase сделан 14.12), по шагам Fable 3-8, 2 попытки исполнителя на шаг.
- запреты: прод Postiz, его сети и Temporal; Caddy; `docker system prune` и чужие образы; стоп, если свободно меньше 12 ГБ; Chromium на S2; новые аккаунты соцсетей; живой Telegram только при боте из inventory.
- факт 14.12: в 11:06 UTC на S2 свободно 38 ГБ. Образы Postiz v2.26.0 и Temporal 1.28.1 есть. Мак ранее не отвечал по SSH. S3 без Docker.
- что стенд не докажет: чистую сборку `build.sh` (BM16, AGPL), настоящие API соцсетей, Caddy и SSO на настоящих хостах, обновление прод-базы Postiz на форк.
- статус 14.12 12:57 UTC: стенд на `127.0.0.1:4017`. Девять сервисов healthy, схема и seed завершились с кодом 0. Форк `cf-stand-v2.26.0` `13575f29` в backup. Пулы Docker на S2 исчерпаны. Стенд использует две свободные подсети из `compose.ipam.yml`.
- сквозной прогон: DRAFT → PUBLISHED, 1 POST в заглушку, ID 1 в журнале. Шабат дал `shabbat_window`, 0 дополнительных POST. ID и время старта прод Postiz и Temporal совпали, прод Postiz ответил 307.
- BM01 14.12: форк `60a0da80` в `cf-stand-v2.26.0`. Public API получил `shabbat_window`. Веб-пост без связи со слотом получил `unknown_post` и ERROR. MCP и инструмент агента получили `shabbat_window` до создания поста. Браузер нажал Post Now на стенде. Счётчик заглушки остался 1.
- BM02 14.12: вне шабата веб-пост без апрува получил `unknown_post` и ERROR. Новых попыток, связей со слотом и отправок нет. Изоляция организаций прошла в тесте политики. Полный BM02 на стенде ещё TODO.
- BM03 14.12: правка слота во временной БД фабрики сбросила апрув. Старая карточка отклонена, тик остановился до доставки. Postiz сохранил тот же DRAFT. Правки на стороне Postiz покрыты тестами политики. Полный BM03 на стенде ещё TODO.
- BM04 14.12: при остановке фабрики инструмент агента получил `policy_unreachable` до вызова сервисов публикации. Фабрика снова healthy, состояние стенда совпало. Два теста watchdog с заглушкой Telegram подтвердили оповещение за 2 минуты. Другие входы и оповещение стенда остаются TODO.
- пробы BM02 и BM03 в форке `f653cd9d` (`cf-stand-v2.26.0` в backup). Ревью Sonnet, круг 2, без блокеров. `verify-content-factory fork neighbors` 14:59 UTC дал OK. Прод Postiz ответил 307, ID и время старта соседей совпали.
- журнал WEB: текущая фабрика пишет `unknown` для `creationMethod=WEB`. Исправление `c6d03a3` в `wt/bm01-web-journal`, 347 целевых тестов прошли. Ветка уже содержит `platform` на `8f3af07`. Полный прогон не раньше 15:52 UTC, затем слияние.
- дальше: продолжить BM02-BM15. После обновления веб-пробы `CF_BM01_STAND=1 bash scripts/behavior-matrix.sh` даёт 2 PASS, 0 FAIL, 15 TODO. BM16 ждёт релизной сборки.
- доказательство: `.cf/stand-t47/20261214/bm01/` (`manual-summary.json`, `browser-post-after.log`, `matrix-live.log`).
- доказательства BM02-BM04: `.cf/stand-t47/20261214/` (`bm02/native-live-round2.log`, `bm02/policy-tests.log`, `bm03/factory-edit-live-round2.log`, `bm03/approval-tests.log`, `bm04/outage.log`, `bm04/watchdog-tests.log`, `bm04/neighbors-after.log`).

## Предложено
- T4.11 Telegram provider P7 (длинный текст, обложка видео, все message_id) + PR в upstream.
- T4.8 еженедельный пробный rebase форка на upstream (не в субботу).
- T3.5 проповедь: транскрипция, фрагменты, нарезка с субтитрами; T3.6 файлы больше 20 MB.
- T2.3/T2.6 relay callback_query через @croscor_bot (Server 1, прод другого проекта: только через PR и смотрителя server-root).
- F7 WWG cutover после shadow: от Pavel'я бэкап прод Postiz (T0.2), Caddy forward_auth (T0.3), GBP OAuth (T0.4).
- T1.7 общий `shabbat` для legacy autopost и YourHelp.
- `tenants/yourhelp/tenant.yaml` для shadow YourHelp (F8): каналы `legacy_yourhelp`, шабат-места, апрув. Без него импорт `--apply` отказывает.
- Мост в autopost без записи апрувов: фабрика пишет только план, апрув ставит Женя в потоке движка (@wwgwow_bot). Нужен `prepare` движка для `branding.required`. Только если путь через Postiz для WWG задержится.

## Ждёт Pavel'я

## Отклонено

## Сделано
- 2026-12-14 Контракт guard и policy API (п.3), фабрика `fab40c6`, форк `7ff6eba1`. Настоящий PolicyClient и uvicorn прошли allow, deny по шабату, отказ по подписи и ключу, report с внешним ID и automation. 380 Jest, два typecheck. Ревью Sonnet, круг 5, без находок. Полный `verify-content-factory` 12:51 UTC: RESULT OK, 2095 тестов прошли, 8 пропущены, 31 снимок админки, BM00 PASS, соседний Postiz 307. Доказательство: `/Users/pavlopopravkin/www/.worktrees/content-factory-guard-contract/.cf/verify/20261214T125107Z/`.
- 2026-12-14 Импорт истории T1.6 (`cf import yourhelp|autopost`, слияние 84b54cf). Сухой прогон на живых снимках: YourHelp 262 = 257 опубликованных + 4 плановых + 1 пропуск (`GT-1126-ig` failed), WWG 31 = 13 + 18 пропусков, все 33 внешних ID WWG на месте. Апрувы импорта = аудит `via=import`; плановые только на каналах своего legacy-владельца; `--apply` без `tenant.yaml` отказывает. Писал Sol, ревью Sonnet 2 круга. S3: 1854 passed. Для `--apply` YourHelp нужен `tenants/yourhelp/tenant.yaml` (его нет).
- 2026-12-14 Rebase форка на upstream v2.26.0: ветка `cf-v2.26.0` (2dc65e4a), запушена в backup, старая база `cf-base-v2.25.3-final` (a0d462e5). `rebase.sh --check` PASS, 8 из 10 касаний, jest фабрики 256/256, tsc backend и orchestrator 0 ошибок. Ревью Sol: 3 находки классификации дописаны в FACTORY-PATCHES 16 (LeadJourney вне guard, id восстановления IG 2207051, `linkedin-page`). Исполнитель: Sonnet (2 попытки Sol упали на среде: частичный клон, песочница без записи в `.git`). `cf` не двигал: переведу после стенда.
- 2026-12-14 Мост в legacy autopost: движок перешёл на апрув v2 (11.12), мост теперь отказывает явно до любой записи (DECISIONS 2026-12-14). Попытка писать апрувы v2 отвергнута после ревью Sol (5 P1), лежит в `wt/bridge-v2`. `tests/test_bridge_legacy.py` 71 passed на S2, включая контракт с настоящим движком.
- 2026-12-14 Скилл verify-content-factory (`.claude/skills/verify-content-factory/`, коммит d0ee0d8). Прогон 06:57 UTC: RESULT OK, 1837 passed на S3, 31 снимок админки, BM00 PASS, прод Postiz 307. Ревью Sol 2 круга, 7 находок исправлено. Попутно: тесты на реальных оригиналах WWG переведены на `~/media/wwg/icloud-20261104` (5 passed на S2).
