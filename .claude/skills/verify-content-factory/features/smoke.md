# Smoke: всегда

Запуск: `run.sh` без аргументов (tests, stand, fork, neighbors).

| Что | Зелёное условие |
| --- | --- |
| pytest на S3 | exit 0, строка `N passed` без `failed` и `error`. 14.12.2026: 1837 passed, 8 skipped. Пропуски: 6 тестов на настоящих файлах S2, 2 по окружению. |
| Админка на стенде | `shoot_admin.cjs` exit 0, вернулось 30+ PNG. Гость на `/cf/plan` получает 401. |
| Форк Postiz | `behavior-matrix.sh --only BM00` PASS. |
| Соседи на S2 | GET `http://127.0.0.1:4007/` ниже 500 (307 на вход это норма). Контейнеры `postiz`, `postiz-postgres`, `postiz-redis`, `temporal` в `running`. |

Покрытие: сценарий "smoke", при любом блоке.
