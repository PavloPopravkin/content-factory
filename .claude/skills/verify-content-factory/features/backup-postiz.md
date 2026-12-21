# Бэкап Postiz (NEXT п.11, OPS-1)

- Прогони `tests/test_postiz_prod_backup.py` на синтетических данных. Успех, потеря аренды и TERM оставляют сборщику ноль процессов.
- Сухой прогон `bash ops/postiz_prod_backup.sh` проверяет окно всех тенантов и порог 12 ГБ. На прод работай из принятой ветки.
- Перед первым снимком рабочей SQLite проверь `tests/test_yourhelp_bootstrap.py`. `ops/yourhelp_bootstrap.py seed` создаёт файл один раз. Повторный запуск оставляет прежние байты и inode. `status` открывает тот же файл и показывает план и квитанции. Оба режима получают абсолютные `CF_DB` и `CF_TENANTS_ROOT` из закрытой конфигурации оператора.
- Сверь три канала с владельцем `legacy_yourhelp` и адаптером `dry`. Сними `CF_DB` через `--factory-db`. Скопируй снимок в отдельный закрытый каталог на S2 и повтори чтение плана и квитанций. Вывод с квитанциями оставь на `/secure`.
- `bash ops/postiz_prod_backup.sh --verify <поколение>` восстанавливает SQL Postiz, SQL History Temporal и uploads. Если выбрана рабочая SQLite, проверяет и её восстановление.
- Частичная квитанция имеет статус `verified_partial`. Полная приёмка требует восстановления Visibility вместе с History. Caddy ждёт полный T0.2 и штатный call-guard.
- Сверь ID и время запуска Postiz, PostgreSQL, Redis и Temporal. Postiz отвечает HTTP 307.
