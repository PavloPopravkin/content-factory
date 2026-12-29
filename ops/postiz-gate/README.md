# Шлюз шабата перед прод Postiz: установка и откат

Caddy перед каждым запросом к `postiz.croscor.com` спрашивает `GET /policy/gate`. Отвечает отдельный процесс `cf-postiz-gate` на `127.0.0.1:8913`. База, секреты и остальная фабрика ему не нужны. Правила и коды ответов: [docs/policy-api.md](../../docs/policy-api.md#шлюз-postiz-ops-3).

| Кто | Что делает |
|---|---|
| Смотритель (`pavel`, без root) | выпуск, `gate.env`, пользовательские юниты, проверки до Caddy |
| server-root | файл мест `/etc/content-factory/platform/places.json`, правка и reload Caddy после `call-guard` с кодом 0, откат Caddy |

Порядок жёсткий: сначала шлюз отвечает, потом меняется Caddy. Наоборот весь Postiz отдаёт 502.

Настройка, выпуски шлюза и `saved-*` лежат на открытом диске, в `~/.local/share/cf-postiz-gate`. Секретов там нет. Том `/secure` шлюзу не нужен: после перезагрузки S2 он стартует сам.

Проверки делают скрипты этого каталога. Код 0 значит "всё совпало". Другой код и строка `STOP: ...`: дальше не идти. Переменные для всех блоков ниже, `RELEASE` уже задан шагом сборки:

```bash
unset OPS GATE SAVED BEFORE             # без них ни один блок ниже не сработает
if test -d "${RELEASE:?сначала шаг сборки}"; then
  OPS=$RELEASE/ops/postiz-gate
  GATE=$HOME/.local/share/cf-postiz-gate
  SAVED=$GATE/saved-${RELEASE##*/}      # что стояло до этой установки
  BEFORE=$GATE/caddy-before             # ответы Postiz до правки Caddy; для новой попытки новое имя
else
  echo "STOP: нет каталога $RELEASE, дальше не идти" >&2
  false
fi
```

## 1. Установка (смотритель)

1. Собрать выпуск шлюза из принятого коммита, в корне репозитория. Блок задаёт `RELEASE`. Выпуск остальной фабрики собирается отдельно, на `/secure`: `ops/yourhelp-tgcamp-handoff-receipt.md`, шаг 1. Шлюзу он не подходит.

   ```bash
   COMMIT=$(git rev-parse platform)
   RELEASE=$HOME/.local/share/cf-postiz-gate/releases/${COMMIT:0:12}
   (
     set -euo pipefail
     umask 077
     mkdir -p "${RELEASE%/*}"
     mkdir "$RELEASE"
     git archive "$COMMIT" LICENSE README.md pyproject.toml deploy migrations ops src tenants | tar -x -C "$RELEASE"
     echo "$COMMIT" > "$RELEASE/COMMIT"
     cp /secure/automation/content-factory/releases/372a2ccb266b/constraints.txt "$RELEASE/"  # том нужен только для сборки
     python3 -m venv "$RELEASE/venv"
     "$RELEASE/venv/bin/pip" install -q -c "$RELEASE/constraints.txt" "$RELEASE"
     "$RELEASE/venv/bin/python" -c 'import content_factory.api.gate'
     chmod -R a-w "$RELEASE"
   )
   ```

   Код не 0: этот каталог не использовать, дальше не идти. Готовый каталог не менять. Затем задать переменные из начала страницы.
2. Записать настройку. Секретов в ней нет.

   ```bash
   mkdir -p -m 700 "$GATE"
   "$OPS/write-env.sh" "$RELEASE" wwg,yia,yourhelp "$GATE/gate.env.new"
   ```

   `wwg,yia,yourhelp` это все тенанты платформы, имена пишет человек. Окно считается по местам каждого. Шлюз сверяет список с каталогом выпуска. Тенанта нет, он не читается или в каталоге есть лишний: старта нет. `write-env.sh` сам вызывает `"$OPS/preflight.sh"`: файл читается как данные, старт проверяется с чистым окружением.
3. Поставить юниты.

   ```bash
   "$OPS/install.sh" "$GATE/gate.env.new" "$SAVED"
   ```

   Скрипт проверяет `Linger` (без него процесс умрёт с последней сессией `pavel`) и порт. Прежние юниты, `gate.env` и состояние он сохраняет в `$SAVED`, затем ставит новые и запускает.

Плохая настройка останавливает старт: нет хостов, нет каталога тенантов, список тенантов пуст или не совпал, тенант не читается, нет файла мест. На старте шлюз принимает одно пробное решение по настоящим хостам и местам. Место прочиталось, но окно по нему не считается (пояс не подходит к долготе, нет заката): старта нет. Окно шабата в момент старта не мешает. `install.sh` проверяет то же самое до остановки службы. Причина в `journalctl --user -u cf-postiz-gate -n 30`. systemd повторяет старт каждые 5 секунд без предела.

**Переезд с `/secure`, один раз.** Установка 28.12.2026 (выпуск `3438c57ff0c4`) работает из `/secure/automation/content-factory/postiz-gate`. Отдельных команд нет, шаги 1-3 те же:

- `install.sh` узнаёт прежний `gate.env` из стоящего юнита, копирует его в `$SAVED` и на прежнем месте не трогает;
- `restore.sh "$SAVED"` возвращает прежние юниты, они снова читают `gate.env` на `/secure`. Новый `gate.env` он убирает. Прежний файл не пишет, только сверяет с копией. Файл изменился или том закрыт: `STOP`, новый шлюз работает дальше;
- прежние `gate.env`, `saved-*` и выпуск `3438c57ff0c4` не менять и не удалять, пока возможен откат.

## 2. Проверки до Caddy (смотритель)

```bash
"$OPS/check-gate.sh" "$GATE/gate.env" open --kill
```

`open` значит "сейчас не окно шабата", запись открыта. В окне пишем `window`: на запись ждём `503 shabbat_window`. Скрипт сверяет HTTP-код и код шлюза на четырёх вопросах, адрес порта и пробу. С `--kill` он убивает процесс и ждёт новый.

- Тревога, один раз: `systemctl --user stop cf-postiz-gate`, подождать 3 минуты, `systemctl --user start cf-postiz-gate`. Pavel'ю приходит одно сообщение, следующее не раньше чем через час. Предупредить его заранее.
- До первого окна проверить два пункта из policy-api.md, "Осталось в T0.3": пустые `apiKey` организаций и `NEXT_PUBLIC_SENTRY_DSN`.
- Последняя строка `GATE OK`: передать server-root раздел 3.

## 3. Caddy (server-root)

Файл `/home/claude/caddy-sites/croscor-infra.caddy`, блок `postiz.croscor.com`. Глобальный блок стенда не переносить. Новый блок целиком:

```caddy
postiz.croscor.com {
	import cc_bot_block
	# OPS-3: every request asks the Content Factory gate first. Any answer but 2xx goes back to the client.
	route {
		forward_auth 127.0.0.1:8913 {
			uri /policy/gate
			# The gate needs neither the session nor the API key of a person. Postiz still gets both.
			header_up -Cookie
			header_up -Authorization
			transport http {
				dial_timeout 2s
				response_header_timeout 3s
			}
		}
		@static path /_next/* /api/* /uploads/* /favicon*
		handle /api/docs* {
			respond 404
		}
		handle @static {
			reverse_proxy localhost:4007
		}
		handle {
			reverse_proxy localhost:8912
		}
	}
}
```

1. Бэкап и разрешение, на S2 от `pavel`. Порядок: server-root снимает Visibility и отдаёт путь квитанции, затем в том же окне `ops/postiz_prod_backup.sh --apply` снимает новое поколение. Поколение старше снимка не подходит. Затем связанное восстановление обоих:

   ```bash
   "$RELEASE/ops/postiz_linked_restore.sh" "${BACKUP:?каталог поколения бэкапа}" "${VISIBILITY:?квитанция Visibility, receipt-*.json}"
   ```

   Последняя строка вывода это путь новой квитанции, он нужен как `LINKED`. Восстановление идёт в контейнерах со своими метками, без сети, репозиторий снимков открыт только для чтения. Шесть контейнеров прод Postiz сверяются до и после. Есть `STOP`: квитанции нет.

   ```bash
   "$OPS/before-caddy.sh" "$GATE/gate.env" "${LINKED:?квитанция связанного восстановления}" "$BEFORE"
   ```

   Нет строки `CADDY MAY BE CHANGED`: Caddy не трогать. Скрипт проверяет три квитанции, затем шлюз, затем записывает в `$BEFORE` ответы Postiz "до":
   - связанное восстановление: `verified_linked_temporal`, счётчики больше нуля. Пути двух других квитанций берутся из неё;
   - поколение бэкапа, `verified_partial` или `verified`: Postiz, SQL History и uploads сняты и проверены, файлы сходятся с `SHA256SUMS`. SQLite фабрики может не быть (DECISIONS 2026-12-28);
   - Visibility: `restored`, восстановлено столько же записей, сколько было до и после снимка, сбойных shards нет;
   - порядок "снимок Visibility, SQL History, восстановление", самому раннему съёму не больше 72 часов.
2. Правка блока, коммит в `/home/claude/caddy-sites`. Записать хеш для отката: `git -C /home/claude/caddy-sites rev-parse HEAD`.
3. `bash /home/claude/projects/alivemode/scripts/call-guard.sh` даёт код 0.
4. `sudo -u claude /home/claude/aif-bin/aif-caddy-reload.sh` даёт код 0. Он сам валидирует. Голый `caddy reload` не запускать: сотрёт маршруты `aif-deploy-*`.
5. Сразу проверить на S2 от `pavel`. Нет `ROUTE OK: gated`: раздел 5.

   ```bash
   "$OPS/check-caddy.sh" gated "$BEFORE"
   ```

6. Человек входит в Postiz, открывает календарь и картинку поста. Не вышло: раздел 5.

Первые дни смотреть маршруты без строки в таблице, в окне они закрыты: `journalctl --user -u cf-postiz-gate -g 'unlisted route|route_unlisted'`. Первый вариант пишется вне окна, второй это отказ в окне.

Каждый отказ это строка журнала: код, метод, начало пути. Так видно, что шлюз держал запись в окне:

```bash
journalctl --user -u cf-postiz-gate --since '3 days ago' -g 'postiz gate: refused'
```

После первого окна в выводе есть `shabbat_window` на запись и нет `shabbat_unknown`. Одного кода больше 30 за минуту: остальные отказы этой минуты только считаются, число пишет следующий отказ с тем же кодом.

## 4. Что видят люди и как понять причину

```bash
ask() { curl -s -m 5 -o /dev/null -w '%{http_code} %header{x-cf-gate-code}\n' -H "X-Forwarded-Method: $1" \
  -H "X-Forwarded-Uri: $2" -H "X-Forwarded-Host: postiz.croscor.com" http://127.0.0.1:8913/policy/gate; }
ask GET /launches
```

| У человека | `ask GET /launches` на S2 | Причина |
|---|---|---|
| 502 на любой странице | `000` | шлюз не работает. После перезагрузки S2 он стартует сам, `/secure` ему не нужен. Исключение: откат на выпуск `3438c57ff0c4`, он ждёт открытия тома, тревога в это время молчит |
| 504 через 3 секунды | `000` через 5 секунд | шлюз завис |
| 503 на любой странице | `503` и код | `shabbat_unknown`: файл мест пропал или сломан после старта. Места тенантов проверены на старте. Другой код: таблица в policy-api.md |
| 503 на части действий в шабат | `204 ok` | так и задумано, заголовок `X-CF-Gate-Code: shabbat_window` |
| 502, а шлюз отвечает | `204 ok` | шлюз ни при чём: смотреть Postiz на `4007` и `fanout_server.py` на `8912` |

Проба `cf-postiz-gate-health` каждую минуту спрашивает открытый маршрут `/launches`. Он открыт и в окне, поэтому верный ответ всегда `204 ok`. Две неудачи подряд с разницей в минуту: сообщение Pavel'ю через `cf-postiz-gate-alert@`.

Первое действие при сбое: `systemctl --user restart cf-postiz-gate`, затем `ask GET /launches`. Не помогло: откат Caddy.

## 5. Откат

Сначала Caddy, потом служба. Пока Caddy спрашивает шлюз, его остановка даёт 502 на весь Postiz.

**1. Caddy (server-root).** `CADDY_COMMIT` это хеш из раздела 3, шаг 2. Вернуть прежний блок:

```bash
git -C /home/claude/caddy-sites cat-file -e "${CADDY_COMMIT:?хеш из раздела 3, шаг 2}^{commit}" &&
  git -C /home/claude/caddy-sites revert --no-edit "$CADDY_COMMIT"
```

Затем `call-guard` с кодом 0, `aif-caddy-reload.sh` с кодом 0. Прежний блок:

```caddy
postiz.croscor.com {
	import cc_bot_block
	@static path /_next/* /api/* /uploads/* /favicon*
	handle /api/docs* {
		respond 404
	}
	handle @static {
		reverse_proxy localhost:4007
	}
	handle {
		reverse_proxy localhost:8912
	}
}
```

После отката шабат на входе Postiz не держит никто. До следующего окна вернуть шлюз или сказать Pavel'ю.

**2. Прежний маршрут обслуживает запросы (S2, от `pavel`).** Нет `ROUTE OK: plain`: reload не сработал, шлюз не останавливать.

```bash
"$OPS/check-caddy.sh" plain "$BEFORE"
```

**3. Служба (смотритель), если шлюз больше не нужен.** Возвращает юниты, `gate.env` и состояние, которые были до установки:

```bash
"$OPS/restore.sh" "$SAVED"
```

Шлюза до установки не было: скрипт ещё раз сверяет маршрут, останавливает службу и убирает её файлы. Шлюз был: возвращается прежний выпуск, автозапуск и работа службы и таймера такие, как были. Выключить и её:

```bash
"$OPS/check-caddy.sh" plain "$BEFORE" && systemctl --user disable --now cf-postiz-gate-health.timer cf-postiz-gate.service
```

## 6. Новый выпуск, тенант или город

Тенанты читаются при старте. Файл мест платформы читается на каждый запрос.

1. Собрать новый выпуск и заново задать переменные из начала этой страницы. Новый тенант: дописать его имя в список раздела 1.
2. Выполнить раздел 1, шаги 2 и 3. Настройка не проходит проверку: службу скрипт не трогает. Пока новый процесс стартует, люди получают 502 несколько секунд.
3. Повторить раздел 2 без проверки тревоги.
4. Откат выпуска: `"$OPS/restore.sh" "$SAVED"`, затем раздел 2 без проверки тревоги. Caddy при этом не меняется. `gate.env` выпуска старше 28.12.2026 списка тенантов не содержит, `check-gate.sh` его не примет: спросить шлюз командой `ask` из раздела 4.

Старый каталог выпуска не удалять, пока на него смотрит `gate.env` или `gate.env` в последнем `saved-*`.
