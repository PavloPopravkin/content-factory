# Стенд postiz-cf-test и сквозной прогон (T4.7, NEXT п.5)

Стенд работает на S2 на `127.0.0.1:4017`. Форк `cf-stand-v2.26.0` `60a0da80`. Smoke Telegram запускается из `deploy/README.md` форка на свежих данных. Доказательство лежит в `.cf/stand-t47/20261214/`. [Сквозной HTTP-тест контракта](../../../../docs/policy-api.md#сквозная-проверка-контракта) запускается отдельно.

| Что | Зелёное условие (когда стенд готов) |
| --- | --- |
| Стенд | `docker compose -p postiz-cf-test ps` здоров; свои порты на 127.0.0.1, своя БД и Temporal; прод Postiz не тронут |
| Слот проходит путь | слот demo-тенанта: draft в Postiz -> promote фабрикой -> guard allow -> публикация в тестовый канал; внешний ID в журнале |
| Шабат | BM01 прошёл на стенде. Public API, MCP и инструмент агента получили `shabbat_window`. Веб-пост получил `unknown_post` до отправки. |
| Матрица стенда | `CF_BM01_STAND=1 bash scripts/behavior-matrix.sh` даёт BM00 и BM01 PASS. BM02-BM15 впереди. BM16 ждёт релизной сборки. |
| Health | `cf health run` против стенда: `db`, `ticks`, `guard_api`, `postiz` ok |

После T4.7 добавить режим `stand-e2e` в `run.sh`.
