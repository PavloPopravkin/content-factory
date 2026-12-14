# Админка (`src/content_factory/admin`, F5)

Экраны: `/cf/plan`, `/cf/inbox`, `/cf/library` (+`?view=history`), `/cf/policy`, `/cf/channels`, `/cf/journal` (+`?tab=unknown`, `?tab=guard`), `/cf/members`, `/cf/health`, `/cf/approvals`, лист слота, `/cf/bots` и `/cf/tenants` (только админ платформы). Вход только через `/cf/sso` с токеном форка Postiz (HS256, `iss=postiz-cf`, `aud=content-factory`, 60 с). Документы: `docs/admin-auth.md`, `docs/admin-pages.md`.

| Изменение | Проверка | Зелёное условие |
| --- | --- | --- |
| Любое в admin, шаблонах, CSS | `run.sh stand` | exit 0, 30+ снимков, глазами 390 затронутого экрана: нет обрезки и горизонтальной прокрутки страницы (вкладки сверху прокручиваются сами, это норма) |
| Вход, сессии, роли | `run.sh tests`, файлы `test_admin_auth.py`, `test_admin_pages.py` | зелёные; viewer не видит кнопок апрува, approver не видит `/cf/bots` |
| Апрув со страницы | `test_admin_pages.py` | апрув идёт по хешу, который человек видел; GET ничего не пишет (DECISIONS 2026-11-05) |

Покрытие: `run.sh stand` + `run.sh tests`.
