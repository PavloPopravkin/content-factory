# Шлюз шабата перед прод Postiz: установка и откат

Caddy перед каждым запросом к `postiz.croscor.com` спрашивает `GET /policy/gate`. Отвечает отдельный процесс `cf-postiz-gate` на `127.0.0.1:8913`. База, секреты и остальная фабрика ему не нужны. Правила и коды ответов: [docs/policy-api.md](../../docs/policy-api.md#шлюз-postiz-ops-3).

| Кто | Что делает |
|---|---|
| Смотритель (`pavel`, без root) | выпуск, `gate.env`, пользовательские юниты, проверки до Caddy |
| server-root | файл мест `/etc/content-factory/platform/places.json`, правка и reload Caddy после `call-guard` с кодом 0, откат Caddy |

Порядок жёсткий: сначала шлюз отвечает, потом меняется Caddy. Наоборот весь Postiz отдаёт 502.

## 1. Установка (смотритель)

1. Собрать выпуск из принятого коммита: блок шага 1 в `ops/yourhelp-tgcamp-handoff-receipt.md`. Коммит должен содержать `src/content_factory/api/gate.py`. Готовый каталог не менять.
2. Записать настройку. Секретов в ней нет.

   ```bash
   RELEASE=/secure/automation/content-factory/releases/<12 знаков коммита>
   GATE=/secure/automation/content-factory/postiz-gate
   mkdir -p -m 700 "$GATE"
   (umask 077; printf '%s\n' "CF_RELEASE=$RELEASE" "CF_TENANTS_ROOT=$RELEASE/tenants" \
     CF_POSTIZ_HOSTS=postiz.croscor.com CF_GATE_PORT=8913 > "$GATE/gate.env")
   ls "$RELEASE/tenants"
   ```

   В списке должны быть все тенанты платформы. Окно считается по местам каждого. Нет тенанта в каталоге: его город в окно не войдёт.
3. Поставить юниты. `Linger` должен быть `yes`, иначе процесс умрёт с последней сессией `pavel`.

   ```bash
   loginctl show-user pavel -p Linger
   ss -ltnH 'sport = :8913'        # пусто: порт свободен
   cp "$RELEASE"/deploy/postiz-gate/cf-postiz-gate* ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now cf-postiz-gate.service cf-postiz-gate-health.timer
   ```

Плохая настройка останавливает старт: нет хостов, нет каталога тенантов, тенант не читается, нет файла мест. Причина в `journalctl --user -u cf-postiz-gate -n 30`. systemd повторяет старт каждые 5 секунд без предела.

## 2. Проверки до Caddy (смотритель)

```bash
ask() { curl -s -m 5 -o /dev/null -w '%{http_code} %header{x-cf-gate-code}\n' -H "X-Forwarded-Method: $1" \
  -H "X-Forwarded-Uri: $2" -H "X-Forwarded-Host: ${3:-postiz.croscor.com}" http://127.0.0.1:8913/policy/gate; }
ask GET /launches              # 204 ok в любое время
ask POST /api/posts            # вне окна 204 ok, в окне 503 shabbat_window
ask GET /a/../launches         # 503 bad_path
ask GET /launches evil.test    # 503 unknown_host
ss -ltnH 'sport = :8913'       # только 127.0.0.1:8913
systemctl --user start cf-postiz-gate-health.service && echo проба прошла
systemctl --user kill -s KILL cf-postiz-gate; sleep 10; ask GET /launches    # снова 204 ok
```

- Тревога, один раз: `systemctl --user stop cf-postiz-gate`, подождать 3 минуты, `systemctl --user start cf-postiz-gate`. Pavel'ю приходит одно сообщение, следующее не раньше чем через час. Предупредить его заранее.
- До первого окна проверить два пункта из policy-api.md, "Осталось в T0.3": пустые `apiKey` организаций и `NEXT_PUBLIC_SENTRY_DSN`.
- Все ответы совпали: передать server-root раздел 3.

## 3. Caddy (server-root)

Файл `/home/claude/caddy-sites/croscor-infra.caddy`, блок `postiz.croscor.com`. Глобальный блок стенда не переносить. Новый блок целиком:

```caddy
postiz.croscor.com {
	import cc_bot_block
	# OPS-3: every request asks the Content Factory gate first. Any answer but 2xx goes back to the client.
	route {
		forward_auth 127.0.0.1:8913 {
			uri /policy/gate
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

1. На S2 от `pavel`: `curl` из раздела 2 на `GET /launches` даёт `204 ok`. Иначе не начинать.
2. Записать ответ "до": `curl -s -o /dev/null -w '%{http_code}\n' https://postiz.croscor.com/launches`.
3. Правка блока, коммит в `/home/claude/caddy-sites`.
4. `bash /home/claude/projects/alivemode/scripts/call-guard.sh` даёт код 0.
5. `sudo -u claude /home/claude/aif-bin/aif-caddy-reload.sh`. Он сам валидирует. Голый `caddy reload` не запускать: сотрёт маршруты `aif-deploy-*`.
6. Сразу проверить на S2:

   ```bash
   via() { curl -s -m 10 -o /dev/null -w '%{http_code} %header{x-cf-gate-code}\n' --path-as-is \
     --resolve postiz.croscor.com:443:127.0.0.1 "https://postiz.croscor.com$1"; }
   via /launches         # тот же код, что "до"
   via /a/../launches    # 503 bad_path: запрос прошёл через шлюз
   via /api/docs         # 404
   ```

7. Человек входит в Postiz, открывает календарь и картинку поста. Не вышло: раздел 5.

Первые дни смотреть маршруты без строки в таблице, в окне они закрыты: `journalctl --user -u cf-postiz-gate -g 'unlisted route'`.

## 4. Что видят люди и как понять причину

| У человека | `ask GET /launches` на S2 | Причина |
|---|---|---|
| 502 на любой странице | `000` | шлюз не работает |
| 502 после перезагрузки S2 | `000`, `mountpoint /secure` не 0 | том `/secure` ещё закрыт, шлюз стартует сам после открытия. Тревога в это время молчит |
| 504 через 3 секунды | `000` через 5 секунд | шлюз завис |
| 503 на любой странице | `503` и код | `shabbat_unknown`: нет файла мест или места тенанта не считаются. Другой код: таблица в policy-api.md |
| 503 на части действий в шабат | `204 ok` | так и задумано, заголовок `X-CF-Gate-Code: shabbat_window` |
| 502, а шлюз отвечает | `204 ok` | шлюз ни при чём: смотреть Postiz на `4007` и `fanout_server.py` на `8912` |

Проба `cf-postiz-gate-health` каждую минуту спрашивает открытый маршрут `/launches`. Он открыт и в окне, поэтому верный ответ всегда `204 ok`. Две неудачи подряд с разницей в минуту: сообщение Pavel'ю через `cf-postiz-gate-alert@`.

Первое действие при сбое: `systemctl --user restart cf-postiz-gate`, затем `ask GET /launches`. Не помогло: откат Caddy.

## 5. Откат

**Caddy, один шаг (server-root).** Вернуть прежний блок: `git -C /home/claude/caddy-sites revert --no-edit <коммит шага 3>`, `call-guard` с кодом 0, `aif-caddy-reload.sh`. Прежний блок:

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

**Служба (смотритель).** Только после отката Caddy, иначе весь Postiz отдаёт 502:

```bash
systemctl --user disable --now cf-postiz-gate-health.timer cf-postiz-gate.service
```

## 6. Новый выпуск, тенант или город

Тенанты читаются при старте. Файл мест платформы читается на каждый запрос.

1. Собрать новый выпуск. Записать настройку в `$GATE/gate.env.new`: команда из раздела 1, другое имя файла.
2. Проверить старт, не трогая службу. Код не 0: стоп, рестарта нет.

   ```bash
   ( unset CF_RELEASE; set -a; . "$GATE/gate.env.new" && cd / && "${CF_RELEASE:?}/venv/bin/python" -c 'from content_factory.api.gate import app_from_env; app_from_env()' ) && echo старт проверен
   ```

3. Заменить настройку: `cp -p "$GATE/gate.env" "$GATE/gate.env.prev" && mv "$GATE/gate.env.new" "$GATE/gate.env"`.
4. Юниты в выпуске изменились: скопировать их и сделать `daemon-reload`, как в разделе 1. Затем `systemctl --user restart cf-postiz-gate`. Пока он стартует, люди получают 502 несколько секунд. Повторить раздел 2 без проверки тревоги.
5. Откат выпуска: `mv "$GATE/gate.env.prev" "$GATE/gate.env"`, скопировать юниты прежнего выпуска, `systemctl --user daemon-reload && systemctl --user restart cf-postiz-gate`. Повторить раздел 2 без проверки тревоги.

Старый каталог выпуска не удалять, пока на него смотрит `gate.env` или `gate.env.prev`.
