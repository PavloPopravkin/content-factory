# Бэкап Postiz (NEXT п.11, OPS-1)

- Прогони `tests/test_postiz_prod_backup.py` на синтетических данных. Успех, потеря аренды и TERM оставляют сборщику ноль процессов.
- Сухой прогон `bash ops/postiz_prod_backup.sh` проверяет окно всех тенантов и порог 12 ГБ. На прод работай из принятой ветки.
- `bash ops/postiz_prod_backup.sh --verify <поколение>` восстанавливает SQL Postiz, SQL History Temporal и uploads. Если выбрана рабочая SQLite, проверяет и её восстановление.
- Запускай из каталога выпуска с его venv: `cd $RELEASE && PATH=$RELEASE/venv/bin:$PATH bash ops/postiz_prod_backup.sh ...`. С системным Python выбранная SQLite даёт ложный отказ `integrity check failed`: нет зависимостей фабрики (28.12).
- Частичная квитанция имеет статус `verified_partial`. Полная приёмка требует восстановления Visibility вместе с History. Caddy ждёт полный T0.2 и штатный call-guard.
- Сверь ID и время запуска Postiz, PostgreSQL, Redis и Temporal. Postiz отвечает HTTP 307.
