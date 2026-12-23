# YourHelp: тик и проверка здоровья на systemd

Шаблоны на живом сервере не запускались. Установка только с апрува Pavel'я. Порядок передачи канала: `ops/yourhelp-tgcamp-handoff-receipt.md`, "Порядок ввода".

`cf-yourhelp-tick` запускает `cf tick`, `cf-yourhelp-health` запускает `cf health run`, оба раз в минуту. Окно шабата проверяет сам `cf`. Без смонтированного `/secure` или без файла окружения юнит не стартует. Тик дольше 8 минут systemd останавливает. Прерванная отправка станет `unknown`, её закрывает `cf delivery-resolve`.

## Пользователь и права

- Оба юнита работают от `pavel`: ему принадлежит каталог рабочей базы, `prepare` проверяет владельца. Отдельного пользователя `publisher` на S2 нет (сверено 23.12). База в режиме WAL не читается без записи в её каталог, поэтому отдельный пользователь для проверки здоровья не подходит.
- Каталог базы: владелец `pavel`, 0700. База и `<база>.lock`: `pavel`, 0600. `CF_HEALTH_DB` - другой файл с теми же правами.
- Чтение: рабочая копия тенантов, код `cf`, медиа в `/root/compute/yourhelp-autopost`. Сейчас `/root` и этот каталог закрыты (0700, root). Нужны ACL для `pavel`: проход через `/root`, чтение каталога legacy. Их ставит server-root. `ffprobe` в PATH.
- Файлы окружения: `root:root`, 0600, systemd читает их сам. Значения вносит оператор на сервере, в репозитории только имена:
  - `/secure/automation/content-factory/yourhelp/tick.env`: `CF_BIN` (абсолютный путь `cf`), `CF_DB`, `CF_TENANTS_ROOT` и переменная с именем из `secret_ref` канала.
  - `/secure/automation/content-factory/yourhelp/health.env`: `CF_BIN`, `CF_DB`, `CF_TENANTS_ROOT`, `CF_HEALTH_DB`, `CF_ALERT_BOT_ID`, `CF_ALERT_CHAT_ID`, `CF_ALERT_BOT_TOKEN_REF` (имя переменной) и сама эта переменная.

## До включения

1. `mountpoint /secure` даёт код 0. Все пути из файлов окружения лежат на `/secure`, кроме медиа и, возможно, `CF_BIN`.
2. `ops/yourhelp_bootstrap.py check` прошёл. Первый тик меняет базу, после него `check` не сойдётся.
3. В `CF_TENANTS_ROOT` лежит только `yourhelp`: на тенанта без тика придёт тревога. `cf tenant validate` проходит.
4. `pavel` без sudo читает медиа, план и оба замка legacy и пишет в каталог базы.
5. Скопировать четыре юнита в `/etc/systemd/system`, затем `systemd-analyze verify /etc/systemd/system/cf-yourhelp-*` и `systemctl daemon-reload`.
6. Один ручной тик: `systemctl start cf-yourhelp-tick.service`, затем `journalctl -u cf-yourhelp-tick.service -n 50`. Потом так же `cf-yourhelp-health.service`.
7. Включить: `systemctl enable --now cf-yourhelp-tick.timer cf-yourhelp-health.timer`.

## Как выключить

1. Канал у фабрики: сначала вернуть его на `legacy_yourhelp` командой отката из квитанции. Иначе канал не публикует никто.
2. `systemctl disable --now cf-yourhelp-health.timer cf-yourhelp-tick.timer`. Начатый тик дойдёт до конца, проверить: `systemctl is-active cf-yourhelp-tick.service`.

Если `/secure` отключён, проверка здоровья тоже молчит. Второй канал тревоги (`OnFailure=`) не настроен.
