# Стенд postiz-cf-test и сквозной прогон (T4.7, NEXT п.2)

Статус 14.12.2026: стенда нет. Сценарий не покрыт, строки ниже - контракт для стенда.

| Что | Зелёное условие (когда стенд готов) |
| --- | --- |
| Стенд | `docker compose -p postiz-cf-test ps` здоров; свои порты на 127.0.0.1, своя БД и Temporal; прод Postiz не тронут |
| Слот проходит путь | слот demo-тенанта: draft в Postiz -> promote фабрикой -> guard allow -> публикация в тестовый канал; внешний ID в журнале |
| Шабат | часы в окне: guard deny по UI, Public API, MCP и агенту (BM01) |
| Релизный шлюз форка | `behavior-matrix.sh` полный прогон, все BM PASS (exit 0) |
| Health | `cf health run` против стенда: `db`, `ticks`, `guard_api`, `postiz` ok |

Покрытие: нет. После T4.7 добавить режим `stand-e2e` в `run.sh`.
