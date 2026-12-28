# Репетиция отката YourHelp, 21-22.12.2026

## Круг 4, 22.12: фиксированный конфиг, смешанный план, заморозка пограничного слота

**Статус 24.12.2026.** Круг 4 принят и влит в `platform` 23.12 (`372a2cc`): полный прогон 2825 passed, профиль с входами legacy 211 passed. Сверка содержимого влита в `d3d3e65`: полный прогон 2847 passed. Схема передачи: `research/2026-12-24/PLAN-p11-handoff-architecture.md`, решение и даты: `DECISIONS.md`, 24.12. Правка загрузчика от 24.12 прошла ревью и полный прогон: гейт `3d33c65`, `RESULT OK`. Ревью Sol назначено после 26.12, до передачи. На живом ничего не ставилось.

### Что изменено

- Отметки `.tgcamp-handoff` больше нет. Отказ команды не меняет режим загрузчика.
- Режим включает один файл `<legacy_root>/.tgcamp-handoff.json` с ключами `cf_db` и `legacy_root`. Его читают команда, загрузчик и крон. Оболочка команды заранее задаёт `CF_YOURHELP_HANDOFF_CONFIG` из рабочей конфигурации. Загрузчик и крон находят файл в своём каталоге.
- Без пригодного файла крон удерживает tgcamp, команда отказывает. Загрузчик ставит план, если строки с tgcamp прежние, иначе отказывает (код 2).
- Сверка байтов `slots.json` стоит последней перед коммитом, под `.slots.lock`.
- Новая строка tgcamp, в том числе смешанная, сохраняется в плане. FB и IG выходят. tgcamp ждёт, пока строка с тем же временем появится в SQLite.
- Загрузчик не даёт снять, перенести или удержать ждущий слот, по которому план и SQLite согласны.
- Пока канал у фабрики, загрузчик не ставит правку, которая меняет пост tgcamp у ждущего слота (24.12, раздел "Правка ждущей строки").
- `Store.revise` и `cf slot move` не меняют время выбранного пограничного слота до следующей передачи. Текст и отмена работают как раньше.

### Правки по ревью, 23.12

- **Зависшая доставка.** `deferred` у слота с `missed` или `cancelled` передачу не держит. `deferred` у живого слота держит. Незакрытые `submitting`, `accepted`, `unknown`, `reserved`, `sent`, `in_flight` держат всегда. Legacy такой закрытый слот не отправляет.
- **Выход при живом `deferred`.** Он держит откат до 180 минут после времени слота, пока тик не отметит `missed`. Чтобы не ждать, отменить слот: `cf --db "$CF_DB" slot cancel <slot id> --tenant yourhelp`, потом повторить откат. Отменённый пост не отправит ни фабрика, ни legacy.
- **Слоты одной стороны.** Команда печатает строку `pending only in factory|legacy: slot <id> at <время>` на каждый ожидающий слот tgcamp позже границы, который есть только в одном плане. Тот же список лежит в аудите, ключ `unmatched_slots`. Передачу он не запрещает, кроме одного случая: слот импортирован из плана legacy, а строки с tgcamp там больше нет. Тогда передача на `factory` отказывает до записи и печатает ID. Выход: `cf slot cancel` или вернуть строку.
- **Строки вне SQLite.** После установки загрузчик печатает в stderr каждую строку tgcamp, которой нет в SQLite. Код возврата прежний.
- **Тревоги legacy.** Пока tgcamp у фабрики, legacy закрывает слот молча только при доставке `published` или `accepted`. При `missed`, `failed`, `deferred` и слоте без доставки заметка говорит, что фабрика канал не отправила, при `unknown` и `submitting` - что исход неизвестен. Повторять вручную можно только после проверки канала. Отменённый слот при любом владельце даёт заметку "слот отменён в фабрике" без "не ушёл". FB и IG той же строки тревожат как раньше. Нет базы, конфига или строки в SQLite, слот вне границы фабрики - тревога остаётся.
- **Недоступные база или конфиг.** План ставится, если набор строк с tgcamp прежний. Порядок строк не важен, любое изменение поля важно. В stderr идёт "SQLite не проверена". Набор изменился: код 2. SQLite занята: код 75 при любом плане.

### Контракт `push-slots.sh`

| Код | Значение | План в рабочем каталоге |
| ---: | --- | --- |
| 0 | установлен или уже такой же, в том числе без проверки SQLite при прежних строках tgcamp; строки вне SQLite и сбой показа статуса дают только stderr | новый |
| 2 | отказ проверки плана или замка; правка меняет пост tgcamp, который ждёт отправки фабрикой; конфиг или SQLite недоступны, а строки tgcamp изменились | прежний |
| 75 | `.slots.lock` или SQLite заняты, повторить позже | прежний |
| 74 | замена прошла, fsync каталога не подтверждён, повторить | новый |
| 1 | `delivery.py` без `install_plan` или сбой запуска | прежний |

### Порядок ввода (на живом ничего не выполнялось)

Даты по решению 24.12. Строки плана сверить по живому файлу.

| Когда | Что |
| --- | --- |
| до 27.12 | шаги 1-5: выпуск, доступ, база, общий конфиг, хеши |
| 27.12 после шабата, до 18:00 по Киеву | шаг 6: патч legacy и проверка после него |
| 27.12 18:00 | пост канала шлёт legacy с патчем: цель отката проверена живым постом |
| 27.12 после поста | шаги 7-10: издатель, токен, таймеры, свежий импорт, передача со следующего слота (28.12) |
| 28.12 | первый пост фабрики, квитанция и пост в канале |
| после 28.12 | последний согласованный слот (29.12) остаётся для отката |

Команды root выполняет server-root, команды `pavel` выполняет смотритель. Переменные для блоков ниже:

```bash
L=/root/compute/yourhelp-autopost                       # рабочий каталог legacy
CANON=~/www/yourhelp/autopost
RELEASE=/secure/automation/content-factory/releases/<12 знаков коммита>
KEEP=/root/compute/yourhelp-autopost-patch  # before и after, пишет только root, хранить до снятия патча
export CF_DB=<абсолютный путь рабочей базы>             # то же значение, что в tick.env и health.env
export CF_TENANTS_ROOT=<рабочий каталог тенантов на /secure>  # то же значение, что в tick.env и health.env
```

1. **Выпуск.** Собрать новый каталог из принятого коммита после ревью и полного прогона. Каталоги `372a2ccb266b`, `9235723f8e61` и `842fd459809a` устарели: в них нет п.12, п.14 и п.15. До первого тика файл `/etc/content-factory/platform/places.json` должен стоять (пишет server-root): без него фабрика закрыта, код 9. Проверка: `"$RELEASE/venv/bin/python" -m content_factory.shabbat` вне шабата даёт 0 и `kyiv`. Старый каталог не менять.

   ```bash
   COMMIT=$(git rev-parse platform); RELEASE=/secure/automation/content-factory/releases/${COMMIT:0:12}
   (
     set -euo pipefail
     mkdir -m 700 "$RELEASE"
     git archive "$COMMIT" LICENSE README.md pyproject.toml deploy migrations ops src tenants | tar -x -C "$RELEASE"
     echo "$COMMIT" > "$RELEASE/COMMIT"
     cp /secure/automation/content-factory/releases/372a2ccb266b/constraints.txt "$RELEASE/"
     python3 -m venv "$RELEASE/venv"
     "$RELEASE/venv/bin/pip" install -q -c "$RELEASE/constraints.txt" "$RELEASE"
     "$RELEASE/venv/bin/cf" --help >/dev/null || { echo "стоп: cf не запускается"; exit 1; }
     missing=; for m in 018 019 020; do ls "$RELEASE/migrations/$m"_*.sql >/dev/null 2>&1 || missing="$missing $m"; done
     test -z "$missing" || { echo "стоп, нет миграций:$missing"; exit 1; }
     chmod -R a-w "$RELEASE"
   )
   ```

   Скобки останавливают блок, не закрывая оболочку. Код не 0: этот каталог не использовать, дальше не идти.

   `CF_BIN` в `tick.env` и `health.env` = `$RELEASE/venv/bin/cf`. Из рабочей копии репозитория `cf` на рабочую базу не запускать.
2. **Доступ (root).** Импорт и передачу запускает `pavel`, как тик: от root проверка медиа пройдёт и там, где тик файл не прочитает.
   - Нужны: проход по всем родительским каталогам (включая `/root`), чтение конфига, `slots.json`, `slots-state.json`, `queue.json`, `posted.jsonl`, обоих замков и медиа legacy, запись в базу и её каталог. Крон и загрузчик читают базу от root.
   - ACL на один файл теряется: legacy заменяет `slots-state.json`, `queue.json` и `slots.json` новым файлом. Нужен ACL по умолчанию на каталог. `.env` не открывать.

     ```bash
     sudo -n setfacl -m u:pavel:x /root /root/compute
     sudo -n setfacl -m u:pavel:rx,d:u:pavel:rx "$L"
     sudo -n setfacl -m u:pavel:r "$L"/{slots.json,slots-state.json,queue.json,posted.jsonl,.slots.lock,.queue.lock}
     # каталоги медиа из плана: X даёт проход только каталогам, d: действует на новые файлы и подкаталоги
     sudo -n python3 -I -c 'import json, sys; print(*sorted({r["file"].split("/")[0] for r in json.load(open(sys.argv[1] + "/slots.json")) if "/" in (r.get("file") or "") and r["file"][0] not in "/."}), sep="\n")' "$L" |
       while read -r d; do test -n "$d" && sudo -n setfacl -R -m u:pavel:rX,d:u:pavel:rX "$L/$d" </dev/null; done
     ```

   - Файл медиа в корне `$L` открыть отдельно: `sudo -n setfacl -m u:pavel:r "$L/<файл>"`. Абсолютный путь или `..` в `file` разобрать вручную. Файл с режимом 0600 ACL по умолчанию не откроет: после новой заливки медиа команду повторить.
   - Положить `tick.env` и `health.env`, права root 0600, состав в `deploy/yourhelp/README.md`.
   - ACL по умолчанию действует на каждый новый файл каталога. Если `.env` пересоздали, снять доступ: `sudo -n setfacl -b "$L/.env"`.
   - Проверить чтение сразу и ещё раз после записи legacy, когда время `slots-state.json` стало новее: `for f in slots.json slots-state.json queue.json posted.jsonl .slots.lock .queue.lock; do test -r "$L/$f" || echo "нет чтения: $f"; done`. После первой заливки плана повторить. Без этой проверки откат может отказать в нужный момент.
3. **Рабочая SQLite.** Миграции 018, 019 и 020 (после `prepare` команда ниже печатает `[18, 19, 20]`), канал `yourhelp-tgcamp`. Есть `.slots.lock`, `.queue.lock` и замок тика рядом с базой. `ops/yourhelp_bootstrap.py prepare`, затем `check`. `check` пройти до шага 7: он ждёт `dry` и сверяет хеш базы, а первый тик базу меняет.

   ```bash
   python3 -I -c 'import sqlite3, sys; print([r[0] for r in sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute("SELECT version FROM schema_migrations WHERE version IN (18, 19, 20) ORDER BY version")])' "$CF_DB"
   ```

4. **Общий конфиг (root).** Положить `$L/.tgcamp-handoff.json`: `{"cf_db": "<абсолютный путь базы>", "legacy_root": "/root/compute/yourhelp-autopost"}`. Владелец root, режим 0644 или 0640 с группой фабрики. Запись группе и остальным запрещена. Симлинк не принимается. Старый код этот файл не читает.
   - В рабочей оболочке оператора закрепить путь конфига в `CF_YOURHELP_HANDOFF_CONFIG`. `CF_DB` и `CF_TENANTS_ROOT` заданы в начале раздела. Без `CF_TENANTS_ROOT` импорт возьмёт `tenants` из текущего каталога, где у канала стоит `dry`, и запишет `dry` в рабочую базу.
   - Права и inode: `stat -Lc '%U %a %d:%i %n'` для конфига, базы и трёх замков из всех трёх контекстов запуска. Значения device и inode совпадают.
5. **Хеши до патча.** Живые файлы должны совпасть с колонкой "до", пропатченные копии с колонкой "после". Скрипт Г (раздел "Скрипты проверок", от root) берёт хеши из этой таблицы, печатает обе сверки и останавливается на первом расхождении. Тогда патч пересобрать под новую версию.

   | Файл | SHA-256 до патча | SHA-256 после патча |
   | --- | --- | --- |
   | `delivery.py` | `aa088aab4a64320d05b7f12a59a3f4ed9f5910c7ba3720ebe273fba5466ecac5` | `84c79c6ecbf77dafa968dfba3bc6740cb1b1ca1934bd1985980a35cadb662fd5` |
   | `autopost.py` | `f3410eecc279192a8d09c5f94f4d8b368ae37471ac7720d66e4b095579d746c6` | `bcc9ed5b1e0f21415a62c9d4229f0135c8b3e470a4246fd2a2436e71c9f5e140` |
   | `slots.py` | `c5349433e6e679d12d71ea9382258e732f51c8707a88f211a9884afa813038e0` | `5293c0100f9e9a248dc1122f82f010e2d49c932a6bc57bad01fd3905a7902f27` |
   | `intake/push-slots.sh` (канон) | `afd113df6604f0a2e8dd1e640db740d600b37483ed8258eeb77f50dc45a067ce` | `574f2ba1976265fac1e065cfab5ecf1d09ba43f3cefa60d28d5629ef1fc75045` |

   Хеш `slots.py` в `tests/test_yourhelp_handoff.py` (`a082b439...`) принадлежит копии с замаскированным ID канала. С живым файлом его не сверять. Колонка "после" верна для патча из этого коммита: изменился патч, пересчитать.

   Нет последней строки "оба набора совпали с таблицей": дальше не идти. `$KEEP` принадлежит root и лежит в каталоге root, поэтому между сверкой и заменой копии никто другой не меняет. `$KEEP` уже есть: скрипт останавливается. Удалять его и повторять можно только до установки патча, после неё в нём лежат единственные рабочие оригиналы.

6. **Патч legacy (root), 27.12 до поста 18:00.** Под обоими замками, сначала `.slots.lock`, потом `.queue.lock`: слоты берут первый, очередь берёт второй. Порядок файлов: `delivery.py`, `autopost.py`, `slots.py`. Новый `slots.py` со старым `delivery.py` падает до отправки, обратное сочетание работает как раньше. Код 75: замок занят, повторить. Прямо перед заменой, уже под замками, блок ещё раз сверяет живые файлы с колонкой "до" и копии с колонкой "после". `FAILED`: ничего не заменено, стоп.

   ```bash
   sudo -n flock -n -E 75 "$L/.slots.lock" flock -n -E 75 "$L/.queue.lock" sh -euc '
     L=$1 KEEP=$2 FROM=$3 TO=$4; shift 4
     grep "\.py$" "$KEEP/$FROM.sha256" | (cd "$L" && sha256sum -c -)
     (cd "$KEEP/$TO" && sha256sum -c "../$TO.sha256")
     rm -f "$KEEP/installed"
     for f in "$@"; do
       cp "$KEEP/$TO/$f" "$L/.$f.new"; chown --reference="$L/$f" "$L/.$f.new"; chmod --reference="$L/$f" "$L/.$f.new"; mv -f "$L/.$f.new" "$L/$f"
     done' _ "$L" "$KEEP" before after delivery.py autopost.py slots.py
   grep '\.py$' "$KEEP/after.sha256" | sudo -n sh -c 'cd "$1" && sha256sum -c -' _ "$L"  # эта же строка каждый день
   ```

   - Блок снимает прежнюю отметку патча. Новую пишет последняя команда шага, после замены загрузчика.
   - Проверка конфига, только чтение: `sudo -n python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import delivery; print(delivery.tgcamp_database(sys.argv[1] + "/.slots.lock"))' "$L"` печатает путь рабочей базы. Она смотрит один `delivery.py`. Защита владельца стоит в `slots.py`, поэтому сверка трёх хешей обязательна.
   - **Выкладка `slots.py` или `delivery.py` из канона без патча при владельце `factory` даёт дубль.** Пока патча нет в каноне, скрипты из канона не выкладывать.
   - **Загрузчик в каноне.** Замена одним `mv`: уже запущенный загрузчик дочитает свой старый файл. Sudoers разрешает `sudo -n env ... python3`.

     ```bash
     sudo -n sh -euc '
       NEW=$1 OLD=$2/push-slots.sh TMP=$2/.push-slots.sh.new
       cp "$NEW" "$TMP"; chown --reference="$OLD" "$TMP"; chmod --reference="$OLD" "$TMP"; mv -f "$TMP" "$OLD"' _ "$KEEP/after/intake/push-slots.sh" "$CANON/intake"
     ```

   - **Отметка патча, последняя команда шага.** Сверяет загрузчик в каноне с копией "после" и три файла legacy с колонкой "после", потом пишет `$KEEP/installed`: ID загрузки сервера и секунды с неё. По отметке скрипт Д ищет процессы со старым кодом. Код не 0: отметки нет, передачу не делать, найти незаменённый файл.

     ```bash
     sudo -n sh -euc '
       L=$1 KEEP=$2 CANON=$3
       rm -f "$KEEP/installed"
       cmp "$CANON/intake/push-slots.sh" "$KEEP/after/intake/push-slots.sh"
       grep "\.py$" "$KEEP/after.sha256" | (cd "$L" && sha256sum -c -)
       cat /proc/sys/kernel/random/boot_id /proc/uptime > "$KEEP/installed"' _ "$L" "$KEEP" "$CANON"
     ```

   - Дождаться поста 18:00 от legacy: пост виден в канале, в `slots-state.json` у tgcamp есть `message_ids`. Поста нет: передачу не делать.
7. **Издатель, пока владелец legacy.**
   - В рабочей копии `$CF_TENANTS_ROOT/yourhelp/tenant.yaml` на `/secure` у `yourhelp-tgcamp` поставить `publisher: telegram`, `external_id` (ID канала, как `TG_CAMP` у legacy) и `secret_ref` (имя переменной). Токен того же бота лежит под этим именем в `tick.env`. Репозиторный `tenant.yaml` остаётся `dry`.
   - `cf tenant validate "$CF_TENANTS_ROOT/yourhelp/tenant.yaml"`, затем `deploy/yourhelp/README.md`, "До включения", пункты 5 и 6: скопировать юниты и сделать один ручной тик. Тик переносит настройку в базу. Таймеры пока не включать.
   - Проверка токена и канала без сети (root). Передача их не проверяет, а тик без токена даёт код 0 и пост не шлёт. Тревогу `slots` даст health, но уже после времени слота. Скрипт А ниже печатает только "равно", "отличается", "есть", "нет". Любой код, кроме 0: передачу не делать. `TG_BOT_TOKEN` в кроне или `/etc/environment`: legacy берёт его раньше `.env`, строку убрать.
   - Передача на `factory` отказывает до записи, если в базе `dry`, пустой `external_id` или пустой `secret_ref`. Откат на legacy этой проверки не делает.
8. **Таймеры и health до передачи.** Включить оба таймера по `deploy/yourhelp/README.md`, "До включения", пункт 7. Юниты уже стоят с шага 7. Передача работающий тик не проверяет: без него пост не отправит никто.
   - `systemctl is-active cf-yourhelp-tick.timer cf-yourhelp-health.timer` печатает `active` дважды.
   - `systemctl show -p Result -p ExecMainStatus cf-yourhelp-tick.service cf-yourhelp-health.service` через 3 минуты даёт `success` и `0` у обоих. Код 75 у тика значит занятый замок: подождать минуту.
9. **Свежий импорт и чеклист, прямо перед передачей.** Каналы ещё у legacy: `cf --db "$CF_DB" import yourhelp --tenant yourhelp --source "$L/slots.json" --media-root "$L" --apply --refresh-pending`.
   - Ключ добавляет новые слоты и обновляет текст и медиа у слотов без доставок. Строка `kept slot <id>: <причина>` значит, что слот или его время не изменились. Время меняет `cf slot move`. При другом виде или каналах слот отменить в фабрике или вернуть прежнюю строку плана.
   - [ ] Впереди не меньше двух согласованных слотов: один для передачи, последний для отката.
   - [ ] Политика фабрики, её передача не проверяет, её смотрит только тик. У каждой будущей строки tgcamp: время в `schedule.hours` (08:00-21:30), не больше `daily_caps` по виду и `per_channel_caps` (3 в день), вид есть в `capabilities` канала. Вид `story` там отсутствует.
10. **Передача.** Только после шагов 6-9 и кода 0 у скрипта Д прямо перед командой: старый legacy не читает владельца, а процесс, запущенный до патча, держит старый код в памяти и после передачи даст дубль. `cf --db "$CF_DB" publisher-handoff --legacy-root "$L" --next-slot "$NEXT_SLOT" --expected legacy_yourhelp --to factory`. `NEXT_SLOT` - ID ближайшего ожидающего слота из скрипта Б.
    - Команда сама сверяет каждый общий слот с планом: время, вид, текст, медиа, удержание `ask`. При расхождении она отказывает и печатает ID слотов и поля без текста. При `held for approval` ключ `--refresh-pending` не поможет: снять `ask` в плане или отменить слот в фабрике. При `time`: `cf slot move` на время из плана или `cf slot cancel`.
    - Она отказывает, если импортированного слота больше нет в плане legacy: `cf slot cancel` или вернуть строку.
    - Она отказывает и при непригодном локальном файле: нет файла, не читается, больше 50 МБ. Legacy сжимает такой рилс сам, фабрика нет. Файл сжать до 50 МБ под тем же именем (legacy отправит его и в FB) или отменить слот в фабрике.
    - Через 2 минуты после времени слота: доставка `published` с `message_ids`, пост виден в канале.
    - Слот не ушёл: health пишет Pavel'ю за минуты, проверка `slots`, в тексте слот, канал и причина. Удержание шабатом тревоги не даёт. Порядок действий: `docs/runbook-guard.md`, раздел `slots`.
    - Telegram отказался скачать медиа по ссылке (400): фабрика один раз скачивает файлы сама и загружает их, как legacy. Только https, фото до 10 МБ, видео до 50 МБ. Второй отказ: `failed`. Нет ответа: `unknown`.

Пока записи передачи в SQLite нет, загрузчик ставит любой план верной формы под замком.

### Каждый день, пока канал у фабрики

1. **Хеши.** Последняя строка первого блока шага 6 печатает `OK` три раза. Другой ответ при владельце `factory`: сразу вернуть файлы из `$KEEP/after` первым блоком шага 6 без первой строки `grep` (живые файлы уже не равны "до"), затем выполнить команды загрузчика и отметки из шага 6 (первый блок отметку снял), повторять скрипт Д до кода 0, проверить канал на дубль.
2. **Сухой импорт.** Заметки загрузчика при коде 0 люди не видят: `social.py` читает вывод только при ненулевом коде. Поэтому раз в день смотритель запускает импорт без `--apply` и считает слоты в базе, скрипт Б ниже. "Впереди в SQLite" это все будущие слоты канала, это число сравнивать с N. "Ждут отправки" не включает закрытые слоты, исключённые при передаче (`publisher_handoff_excluded`) и слоты вне окна передачи: их фабрика не отправит.
   - Строка `skipped N: planned import requires legacy-owned channels...` считает все будущие строки плана с tgcamp, и новые, и уже известные базе. Само число N не ошибка.
   - N больше "впереди в SQLite": разница это новые строки, tgcamp по ним не выйдет. Нужен порядок "Новые слоты после передачи".
   - N равно: новых строк нет. N меньше: слота нет в плане или строка удержана (`held for manual approval`), разобрать по ID.
   - При владельце legacy этой строки в выводе нет.
3. **Канон и рабочий план.** Скрипт В ниже сравнивает `slots.json` в каноне и в `$L`.
   - "план совпал", код 0: последняя заливка прошла.
   - Есть строки: канон ушёл вперёд. Заливка отказала или её не было. Отказанная правка остаётся в каноне, и пока она там, не проходят и правки FB и IG. Посты идут по старому плану.
   - Выход: запустить `intake/push-slots.sh` ещё раз. Код 0: заливку просто не сделали. Код 75: повторить позже. Код 2: сообщение называет слот, дальше раздел "Правка ждущей строки". Потом скрипт В снова, до "план совпал".
4. **Слот для отката.** "Ждут отправки" не меньше 1. Осталась единица: откат сегодня, до времени этого слота (раздел "Однокомандный откат").

### Скрипты проверок

Скрипт А, шаг 7: издатель, канал и токен, от root, без сети.

```bash
sudo -n python3 -I - "$CF_DB" "$L" /secure/automation/content-factory/yourhelp/tick.env \
  /var/spool/cron/crontabs/root /etc/crontab /etc/environment /etc/cron.d <<'PY'
import ast, hashlib, json, re, sqlite3, sys
from pathlib import Path

def env(path):  # как load_env в legacy: действует первое присваивание
    values, repeated = {}, set()
    for line in map(str.strip, open(path, encoding="utf-8")):
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() in values:
                repeated.add(key.strip())
            values.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return values, repeated

def sets_token(path):  # значение из окружения legacy ставит выше .env; нет файла: ошибка, передачу не делать
    files = [file for file in path.iterdir() if file.is_file()] if path.is_dir() else [path]
    return any(re.search(r"""(?<!\w)TG_BOT_TOKEN["']?\s*=""", line) for file in files
               for line in file.read_text(errors="replace").splitlines() if not line.lstrip().startswith("#"))

root = Path(sys.argv[2])
(tick, tick_repeated), (legacy, legacy_repeated) = env(sys.argv[3]), env(root / ".env")
camp = [node.value.value for node in ast.parse((root / "slots.py").read_text()).body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "TG_CAMP"]
row = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute(
    "SELECT config, active_publisher FROM channel WHERE tenant_slug='yourhelp' AND id='yourhelp-tgcamp'").fetchone()
config, token = json.loads(row[0]), legacy.get("TG_BOT_TOKEN", "")
sha = lambda value: hashlib.sha256(value.encode()).hexdigest()
mine = tick.get(config["secret_ref"], "")
checks = [("издатель telegram", config["publisher"] == "telegram", "есть", "нет"),
          ("владелец legacy_yourhelp", row[1] == "legacy_yourhelp", "есть", "нет"),
          ("external_id и TG_CAMP", camp == [config["external_id"]], "равно", "отличается"),
          ("переменная из secret_ref в tick.env", bool(mine), "есть", "нет"),
          ("повтор токена в .env legacy", "TG_BOT_TOKEN" not in legacy_repeated, "нет", "есть"),
          ("повтор токена в tick.env", config["secret_ref"] not in tick_repeated, "нет", "есть"),
          ("sha256 токена и токена legacy", bool(token) and sha(mine) == sha(token), "равно", "отличается"),
          *((f"TG_BOT_TOKEN в {path}", not sets_token(Path(path)), "нет", "есть") for path in sys.argv[4:])]
for name, good, yes, no in checks:
    print(f"{name}: {yes if good else no}")
sys.exit(not all(good for _, good, *_ in checks))
PY
```

Скрипт Б, каждый день: сухой импорт и слоты в базе, от `pavel`.

```bash
cf --db "$CF_DB" import yourhelp --tenant yourhelp --source "$L/slots.json" --media-root "$L"
python3 -I - "$CF_DB" <<'PY'
import sqlite3, sys
from datetime import datetime, timezone
rows = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute("""SELECT s.at, s.id, CASE
    WHEN s.cancelled OR s.missed OR EXISTS (SELECT 1 FROM delivery d WHERE d.tenant_slug=s.tenant_slug
        AND d.slot_id=s.id AND d.channel_id=c.channel_id) THEN 'закрыт'
    WHEN EXISTS (SELECT 1 FROM publisher_handoff_excluded e WHERE e.tenant_slug=s.tenant_slug
        AND e.slot_id=s.id AND e.channel_id=c.channel_id) THEN 'исключён при передаче'
    WHEN h.starts_at IS NOT NULL AND NOT (CASE WHEN s.id=h.next_slot_id THEN s.at=h.starts_at
        ELSE s.at>h.starts_at END) THEN 'вне окна передачи'
    ELSE 'ждёт' END
    FROM slot s JOIN slot_channel c ON c.tenant_slug=s.tenant_slug AND c.slot_id=s.id
    LEFT JOIN publisher_handoff h ON h.tenant_slug=c.tenant_slug AND h.channel_id=c.channel_id
    WHERE s.tenant_slug='yourhelp' AND c.channel_id='yourhelp-tgcamp' AND s.at>? ORDER BY s.at""",
    (datetime.now(timezone.utc).isoformat(timespec="seconds"),)).fetchall()
print("впереди в SQLite:", len(rows), "ждут отправки:", sum(state == "ждёт" for *_, state in rows))
for row in rows:
    print(*row)
PY
```

Скрипт В, каждый день: канон против рабочего плана, от `pavel`. Печатает ID и имена полей, без текста.

```bash
python3 -I - "$CANON/slots.json" "$L/slots.json" <<'PY'
import json, sys
canon, live = ({row["id"]: row for row in json.load(open(path, encoding="utf-8"))} for path in sys.argv[1:])
diff = []
for ident in sorted(canon.keys() | live.keys()):
    a, b = canon.get(ident), live.get(ident)
    if a is None or b is None:
        diff.append(f"{ident}: {'только в рабочем плане' if a is None else 'только в каноне'}")
    elif a != b:
        diff.append(f"{ident}: {', '.join(sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k)))}")
print("\n".join(diff) or "план совпал")
sys.exit(bool(diff))
PY
```

Скрипт Г, шаг 5: наборы файлов до и после патча со сверкой по таблице шага 5, от root.

```bash
sudo -n bash -euo pipefail -s "$L" "$CANON" "$RELEASE/ops" "$KEEP" <<'SH'
umask 022; L=$1 CANON=$2 OPS=$3 KEEP=$4
mkdir "$KEEP"  # уже есть: стоп, иначе повтор затрёт оригиналы
mkdir -p "$KEEP/before/intake"
for part in before:4 after:6; do
  awk -F'`' -v n="${part#*:}" 'length($4) == 64 && length($6) == 64 {print $n "  " $2}' \
    "$OPS/yourhelp-tgcamp-handoff-receipt.md" > "$KEEP/${part%:*}.sha256"
  test "$(wc -l < "$KEEP/${part%:*}.sha256")" = 4
done
cp "$L"/{delivery,autopost,slots}.py "$KEEP/before/"; cp "$CANON/intake/push-slots.sh" "$KEEP/before/intake/"
cd "$KEEP/before"; echo "до:"; sha256sum -- *.py intake/*; sha256sum -c ../before.sha256
cp -r "$KEEP/before" "$KEEP/after"; cd "$KEEP/after"
patch --batch --fuzz=0 -p1 -i "$OPS/yourhelp-tgcamp-handoff.patch"
echo "после:"; sha256sum -- *.py intake/*; sha256sum -c ../after.sha256
chmod -R go-w,a+rX "$KEEP"; echo "оба набора совпали с таблицей"
SH
```

Скрипт Д, шаг 10: живые процессы, запущенные до патча и связанные с каталогом legacy, от root, только чтение. Попадание: в каталог ведёт рабочий каталог процесса, слово его команды или значение в его окружении. Ещё попадание: слово команды с именем файла `push-slots.sh` в любом каталоге, потому что старый загрузчик из канона до копирования каталог legacy не называет. Сам каталог канона попаданием не считается: там днями стоят редакторы и сессии агентов. Вид программы не важен. Печатает PID и имя программы, команду и окружение не печатает.

```bash
sudo -n python3 -I - "$L" "$KEEP/installed" /proc <<'PY'
import os, re, sys
from pathlib import Path

roots, proc = {os.path.abspath(sys.argv[1]), os.path.realpath(sys.argv[1])}, Path(sys.argv[3])
boot, patched = Path(sys.argv[2]).read_text().split()[:2]  # нет отметки шага 6: ошибка, передачу не делать
same_boot = boot == (proc / "sys/kernel/random/boot_id").read_text().strip()

def stat(pid):  # имя программы, PID родителя, старт в секундах от загрузки сервера
    name, rest = (proc / pid / "stat").read_text(errors="replace").split("(", 1)[1].rsplit(")", 1)
    return name, rest.split()[1], int(rest.split()[19]) / os.sysconf("SC_CLK_TCK")

def split(text):  # путь бывает внутри слова: sh -c "cd ... && python3 -m slots", PYTHONPATH=/a:/b
    return re.split(r"[\s\0;&|()<>=:,\"'`]+", text)

def inside(path):
    places = os.path.normpath(path), os.path.realpath(path)
    return any(f"{place}/".startswith(f"{root}/") for place in places for root in roots)

mine, pid = set(), str(os.getpid())
while (proc / pid).is_dir():  # сам скрипт и его предки: оболочка оператора может стоять в каталоге
    mine.add(pid)
    pid = stat(pid)[1]
old = []
for entry in proc.iterdir():
    if not entry.name.isdigit() or entry.name in mine or not same_boot:
        continue
    try:
        name, _, started = stat(entry.name)
        if started > float(patched):
            continue
        cwd = os.readlink(entry / "cwd")
        command = split(os.fsdecode((entry / "cmdline").read_bytes()))
        words = {"", *command, *split(os.fsdecode((entry / "environ").read_bytes()))}
    except (FileNotFoundError, ProcessLookupError):
        continue  # процесс уже завершился
    except OSError as error:
        old.append(f"{entry.name} не прочитан: {type(error).__name__}")
        continue
    loader = any(os.path.basename(word) == "push-slots.sh" for word in command)
    if loader or any(inside(os.path.join(cwd, word)) for word in words):
        old.append(f"{entry.name} {name}")
print("\n".join(old) or "процессов со старым кодом нет")
sys.exit(bool(old))
PY
```

- Код 0: можно передавать. Есть PID: подождать минуту и повторить скрипт, процесс не убивать: он может быть посреди отправки.
- Известные ложные попадания: `tail`, редактор, оболочка в этом каталоге, а также всё, что запущено из неё или с `CF_YOURHELP_HANDOFF_CONFIG` в окружении. Также редактор с открытым `push-slots.sh` и агент, у которого это имя есть в тексте команды. Дождаться конца или закрыть штатно, не убивать: процесс может быть посреди отправки.
- "не прочитан", другая ошибка или нет `$KEEP/installed`: передачу не делать. Обёртка, запущенная до патча, тоже считается, даже если скрипт в ней ещё не начался.

### Однокомандный откат

```bash
cf --db "$CF_DB" publisher-handoff --legacy-root /root/compute/yourhelp-autopost --next-slot "$NEXT_SLOT" --expected factory --to legacy_yourhelp
```

Выполнять только после приёмки, серии 7/7 и 27.12 после шабата.

- **Последний согласованный слот всегда остаётся для отката.** Команде нужен будущий слот, который есть в плане и в SQLite. Импорт при владельце `factory` новых строк tgcamp не добавляет. Если фабрика отправит последний такой слот, не будет ни отката, ни импорта, и tgcamp остановится.
- Откат отказывает, если у ждущего слота время в SQLite и в плане разное: legacy такой слот удержит, и он потеряется. Ошибка печатает ID и `time`. Выход: `cf slot move` на время из плана или `cf slot cancel`, потом повторить откат. Разные текст, медиа, вид и `ask` откату не мешают: legacy отправит свою строку один раз, строку с `ask` после его снятия.
- Впереди остался один слот: до его времени выполнить откат с ним как `NEXT_SLOT`. Его отправит legacy. Затем импорт новых строк и новая передача, когда согласованных слотов снова не меньше двух.
- Выпуск фабрики откатывать лишь после передачи канала на `legacy_yourhelp` новым кодом: старый тик не читает границу и исключения и при владельце `factory` повторно отправит слот, который уже отправил legacy. На старом выпуске `cf import yourhelp` не запускать: он добавит слоты без текста и медиа каналов. После возврата нового выпуска их исправит только `--refresh-pending`.
- Рабочую базу из старой копии не восстанавливать: записи доставки в ней защищают от дубля.

### Правка ждущей строки, пока канал у фабрики

Фабрика отправит то, что импортировала. Загрузчик сравнивает прежнюю и новую строку по правилу `slots.tg_camp`: вид, текст (`tg_caption` или `caption`), медиа (`file` у рилса, иначе первые 10 из `tg_urls` или `urls`). Пост меняется: код 2, прежний план на месте, в сообщении слот, поля и выход. Правка только для FB и IG проходит. Отменённые, пропущенные, исключённые слоты, слоты до границы и любые слоты при владельце legacy правятся как раньше.

Слот с начатой доставкой:

- `deferred` (фабрика повторит) и `submitting` (отправка идёт): слот ещё ждёт. Правка поста, перенос, снятие и удержание дают код 2. Откат при такой доставке тоже отказывает. Выход: вернуть строку и ждать исхода или `cf slot cancel`, тогда правка и откат проходят, а tgcamp по слоту не выйдет ни от кого.
- `published`, `accepted`, `unknown`, `failed`: повтора не будет, правка пост не изменит, заливка проходит.

Поле неверного вида в изменённой строке ждущего слота (`caption`, `tg_caption` и `file` не строка, `urls` и `tg_urls` не список строк) даёт код 2 с ID слота и именем поля. Прежняя, не изменённая строка заливку не держит. Если неверное поле было уже в прежней строке, её починка тоже даст этот отказ. Выход: `cf slot cancel` или откат на `legacy_yourhelp`, затем та же заливка.

После отказа канон уже содержит правку: `social.py` пишет его до заливки. **Каждая следующая заливка, в том числе для FB и IG, тоже откажет, пока не сделано одно из двух:**

1. Вернуть прежнюю строку в каноне и залить план.
2. Провести правку: откат командой выше, `push-slots.sh`, затем шаги 2-4 следующего раздела. Правленый слот отправит legacy, только если перед ним нет других ждущих слотов. Иначе legacy отправит ближайший слот, а правленый уйдёт от фабрики после новой передачи, с текстом из импорта шага 2.

### Новые слоты после передачи

Команды `cf import-autopost` нет. ID слотов legacy совпадают с ID из `cf import yourhelp`. Этот импорт при владельце legacy добавляет новые записи. Существующий ID он обновляет только с ключом `--refresh-pending`. Автоматической синхронизации нет: пока строку не импортировали, tgcamp по ней не выйдет. Через 3 часа после времени слота окно закрывается.

Порядок первой недели, когда в плане появились новые строки tgcamp:

1. Откат командой выше. `NEXT_SLOT` - ближайший ожидающий слот A, который есть в обоих планах. Строка раньше A или в то же время, которой нет в SQLite, откат остановит: её убрать из плана или ждать 3 часа после её времени.
2. Импорт командой шага 9, с `--source` на рабочий `$L/slots.json`. При владельце `factory` он новые строки tgcamp пропускает.
3. Дождаться, пока legacy отправит слот A. Граница идёт только вперёд, поэтому передать обратно с самим A нельзя.
4. Передача со следующим ожидающим слотом B: та же команда, `--next-slot <B> --expected legacy_yourhelp --to factory`. После B должен остаться ещё хотя бы один согласованный слот. Строк `pending only in legacy` в выводе быть не должно.

### Как снять патч legacy

Можно, только когда верны все условия:

- владелец канала `legacy_yourhelp`: сначала откат;
- прошло 3 часа 5 минут после времени последнего слота, который отправила, отменила или пропустила фабрика, и крон legacy после этого отработал. Старый код не видит доставок фабрики и в этом окне повторит пост;
- в будущем плане нет строк tgcamp, отменённых в фабрике: старый код их отправит. Убрать их из плана.

Порядок: под обоими замками вернуть три файла из `$KEEP/before`, `delivery.py` последним. Это команда `sudo -n flock ...` из первого блока шага 6, последняя строка аргументов: `after before slots.py autopost.py delivery.py`. Она сама сверяет живые файлы с колонкой "после" и копии с колонкой "до". Последнюю строку того блока (`after.sha256`) здесь не запускать: на оригиналах она даёт `FAILED`. Вместо неё `grep '\.py$' "$KEEP/before.sha256" | sudo -n sh -c 'cd "$1" && sha256sum -c -' _ "$L"` печатает `OK` три раза. Вернуть `intake/push-slots.sh` в канон командой загрузчика из шага 6 с `$KEEP/before` вместо `$KEEP/after`: новый загрузчик со старым `delivery.py` даёт код 1. Команду отметки не запускать. Выключить таймеры по `deploy/yourhelp/README.md`. Конфиг `.tgcamp-handoff.json` убирать последним: с патчем и без конфига legacy держит tgcamp. Базу и `$KEEP` не удалять. Новая передача после снятия: задать в `KEEP` новый путь, которого ещё нет (например `/root/compute/yourhelp-autopost-patch-2`), и начать с шага 4, потому что конфиг убран, а скрипт Г в готовый каталог не пишет.

### Ночная сверка после передачи

До первой ночи после передачи снять копию `shadow.match.json` с sha256: старый код новые поля не прочтёт. Затем добавить в строку крона `shadow_yh_daily.sh` переменную `CFS_YH_FACTORY_DB` со значением `cf_db` из `.tgcamp-handoff.json`. Лучше за ночь до передачи: пока журнал передач пуст, отчёт обязан остаться прежним. С переменной сверка доказывает посты фабрики доставкой рабочей базы, серия продолжается. Правила и причины: `docs/importers.md`, "После передачи канала фабрике".

Как читать отчёт с переменной:

- Пост фабрики совпал: в `compared` есть строка с `evidence: factory_delivery`.
- Любая причина у tgcamp это настоящее расхождение. `missing_factory_delivery`: пост не вышел, это авария.
- `unconfirmed_factory_receipt`: открыть канал, закрыть доставку через `cf delivery-resolve`, затем `shadow match --day` с сохранённым комплектом и `--factory-db`. В отчёте будет `evidence: operator`.
- `match refused: ...`: переменная и `cf_db` расходятся или конфиг не обычный файл. Shadow в эту ночь не обновлён, фабрика не останавливалась. `match (exit 1)`: рабочая база не читается или журнал передач в ней противоречив. Отчёт в обоих случаях прежний.
- После отката переменную не убирать: посты между передачей и откатом доказывает только рабочая база.

Без переменной сверка рабочую базу не видит. Проверено 24.12 на выдуманных данных: патченый legacy прошёл слот, который отправила фабрика, затем отработал `shadow match`. Тест `test_a_telegram_slot_sent_by_the_factory_reads_as_a_missing_legacy_receipt`.

- Строка только для tgcamp, два исхода в `slots-state.json` через 3 часа, оба без тревоги и без записи в `posted.jsonl`:
  - `status: missed`, блока `delivery` нет: в проходе крона не было другой записи;
  - `status: failed`, tgcamp `exhausted`, 0 попыток: в том же проходе legacy сохранил другую строку, и эта попала на диск вместе с ней. `failed` здесь не сбой поста.
- Смешанная строка: `status: posted`, FB и IG `confirmed`, tgcamp `exhausted`, 0 попыток.
- Отчёт во всех трёх случаях: `matched=false`, `streak=0`, одна строка `{"channel_id": "yourhelp-tgcamp", "reason": "missing_legacy_receipt", "legacy_id": "<id>"}`. FB и IG той же строки сверяются как раньше.

Как читать отчёт без переменной:

- Сверка сравнивает план с квитанциями legacy, поэтому пост tgcamp от фабрики не подтверждает и не опровергает.
- Эта строка ожидаема только для слота, у которого в рабочей базе доставка `published` с `message_ids`. Проверять каждый ID. Доставки нет: пост не вышел, это авария.
- ID слота фабрики по `legacy_id`: `python3 -c 'import sys, uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, "content-factory:yourhelp:legacy:yourhelp:" + sys.argv[1]))' <legacy_id>`.
- Любая другая причина у tgcamp и любая строка `yourhelp-fb` или `yourhelp-ig` это настоящее расхождение.
- Серия обнуляется в каждый день с постом tgcamp от фабрики. Записанный красный день ночной запуск не снимет: после включения переменной пересчитать его через `--day`.

Серию 7/7 собрать и записать до передачи. FB и IG передают без границы по слоту, такой журнал сверка с переменной отклоняет: правило для них решить до их передачи.

### Доставка `unknown`

Telegram не ответил или тик прерван: пост мог выйти. Фабрика его не повторяет, `unknown` держит откат. Открыть канал и проверить глазами, потом от пользователя `pavel` закрыть одной командой:

```bash
cf --db "$CF_DB" delivery-resolve "$SLOT" --tenant yourhelp --channel yourhelp-tgcamp --outcome published --message-id <ID> --reason "<что видно в канале>" --confirm-channel-checked
cf --db "$CF_DB" delivery-resolve "$SLOT" --tenant yourhelp --channel yourhelp-tgcamp --outcome not-published --reason "<что видно в канале>" --confirm-channel-checked
```

- `--message-id` повторить для каждого сообщения альбома. ID - последнее число в ссылке на сообщение.
- Команда только записывает исход и аудит `delivery_resolved`. Она работает для `unknown` прямого Telegram-издателя. Импортированную доставку legacy она не закрывает. При занятом замке тика повторить.
- Если Telegram уже вернул часть ID, "не опубликовано" не принимается: закрыть как `published` и перечислить все ID.
- После `not-published` доставка становится `failed`: ни фабрика, ни legacy этот пост сами не отправят. Нужен пост - публиковать вручную.

### Границы

- Конфиг есть корень доверия. Кто может переписать его, может назвать другую базу. Защита: владелец и режим файла.
- Неимпортированная строка раньше выбранного слота останавливает следующую передачу, пока её не импортируют или она не просрочится.
- Пограничный слот заморожен по времени до следующей передачи, даже если legacy его уже отправил.
- Ручной `cp` в рабочий каталог обходит загрузчик.
- `social.py` (канон, `push`) при ненулевом коде показывает человеку последние 300 знаков вывода. При коде 0 он вывод не показывает: см. "Каждый день", пункт 2.

### Команды приёмки для смотрителя (S3)

```bash
export PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1
pytest -q -rs -p no:cacheprovider --basetemp=.cf/w-profile tests/test_yourhelp_handoff.py --yourhelp-legacy-input legacy-rehearsal-input
pytest -q -p no:cacheprovider --basetemp=.cf/w-neighbors tests/test_platform.py tests/test_storage.py tests/test_bridge_legacy.py tests/test_scheduler.py tests/test_telegram.py tests/test_postiz.py
cp /var/tmp/cf-p11-cutover-20261221.4NITFOHM/test_independent_legacy_plan_change.py tests/
pytest -q -rP -p no:cacheprovider --basetemp=.cf/w-independent tests/test_independent_legacy_plan_change.py --yourhelp-legacy-input legacy-rehearsal-input
```

После прогона удалить скопированный тест из `tests/`. Отдельно повторить `independent-marker.out`: отметка не должна появиться.

### Что проверено 22.12 до прогона pytest

- GNU patch `--dry-run --batch --fuzz=0` и применение по копиям входов без смещений.
- Смоук на stdlib с настоящими `Store`, `push-slots.sh`, пропатченным `slots.py`, заглушкой sudo и транспорта: все сценарии из списка изменений прошли, коды 0, 2 и 74 получены.
- `cf publisher-handoff` через CLI, издатели фабрики и подписанный маршрут Postiz в этом круге не запускались.
- SHA-256 исходного `push-slots.sh`: `afd113df6604f0a2e8dd1e640db740d600b37483ed8258eeb77f50dc45a067ce`.

## Круг 2, 21.12 (до писателя плана)

**Синтетическая репетиция пройдена.** SQLite получена через `Connection.backup` при открытом исходном соединении. Команда `publisher-handoff` и оба издателя работали на копиях с управляемым временем и заглушкой транспорта.

| Путь фабрики | Команд передачи | Первый слот factory | Переданный слот legacy | Переданный слот factory | Владельцы и квитанции соседей | Старые, повторы, внешняя сеть |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `cf tick` → `TelegramPublisher` | 2 | 1 | 1 | 1 | 2 и 2 | 0 |
| `cf tick` → `PostizPublisher` | 2 | 1 | 1 | 1 | 2 и 2 | 0 |

Оба прогона запустили `slots.main()` и штатный автомат доставки YourHelp на копиях исходников. Каждый сохранил две записи смены владельца. Отдельная репетиция legacy-повтора подтвердила 0 отправок при недоступной SQLite и 1 после восстановления доступа. Очередь, ручной сценарий, удержанный повтор и уведомление в управляемый канал дали 0 отправок.

## Границы передачи

- Под `.slots.lock`, `.queue.lock`, замком тика и `BEGIN IMMEDIATE` сверяются оба плана. A и B дают отказ, если ранее выбранного или одновременно с ним остаётся допустимый слот, включая уже наступивший и ещё не импортированный слот. Проверены оба направления, оба плана и включительная граница окна обоих движков. При отказе владелец, граница, аудит и исключения остаются прежними.
- Закрытые, явно удержанные и просроченные записи до передачи учитываются отдельно. Аудит `held_slots` содержит только ID, источник, время и причину. Исключение действует и после импорта или переноса старого слота. Миграция 019 сохраняет прежние исключения и позволяет удержать ID, отсутствующий в SQLite.
- C даёт отказ на точной копии каталога при удерживаемом штатном `.slots.lock`. Отказ подтверждён также для второй SQLite и конфликтующего `CF_DB`. Проверки inode замков сохранены. С активной или неизвестной попыткой, незавершённым finalize, незакрытой доставкой или занятым замком команда отказывает без записи аудита.

## Postiz

Основной тест `test_signed_postiz_http_reserve_and_step_share_the_handoff_fence` вызывает штатный `POST /policy/admit` через `httpx.ASGITransport`. Подпись ответа проверена для 2 ответов 200, 2 ответов 503 при занятой записи, 2 отказов 403 по владельцу после передачи legacy и 2 отказов 403 по границе слота после возврата фабрике. Каждая пара включает `reserve` и `step`. В песочнице диспетчеризация обработчика выполнялась в потоке теста вместо зависающего AnyIO worker. При проверке занятой записи использовалось соединение с нулевым таймаутом ожидания. Маршрут, проверка HMAC, обработчик и SQLite штатные.

В прогоне издателей `PostizPublisher` работает через заглушку API и симулированный воркер. Воркер вызывает `decide`, `decide_step` и запись отчёта напрямую перед отправкой в заглушку. Этот прогон подтверждает счётчики доставки и сохранность квитанций. Подписанный ASGI-прогон проверяет границу HTTP отдельно.

## Команды и результаты

Использовался локальный venv со штатными зависимостями из кэша. Из чистой копии запускался основной файл без каталога legacy-входов. Из рабочей копии запускался явный профиль.

```bash
export PYTHONPATH="$PWD/src"
export PYTHONDONTWRITEBYTECODE=1

# Из чистой копии с временными файлами внутри неё. Прогон 21.12 шёл без --basetemp, ключ добавлен 23.12
TMPDIR="$PWD" pytest -q -rs -p no:cacheprovider --basetemp=.cf/handoff-clean tests/test_yourhelp_handoff.py
TMPDIR="$PWD" pytest -q -rs -p no:cacheprovider --basetemp=.cf/handoff-clean-all tests/test_yourhelp_handoff.py \
  tests/test_platform.py tests/test_storage.py tests/test_bridge_legacy.py \
  tests/test_scheduler.py tests/test_telegram.py tests/test_postiz.py

# Из рабочей копии
pytest -q -rP -p no:cacheprovider --basetemp=.cf/handoff-profile-v4 \
  tests/test_yourhelp_handoff.py --yourhelp-legacy-input legacy-rehearsal-input
pytest -q -p no:cacheprovider --basetemp=.cf/handoff-neighbors-final \
  tests/test_platform.py tests/test_storage.py tests/test_bridge_legacy.py \
  tests/test_scheduler.py tests/test_telegram.py tests/test_postiz.py
patch --dry-run --batch --fuzz=0 -p1 -d legacy-rehearsal-input -i "$PWD/ops/yourhelp-tgcamp-handoff.patch"
git diff --no-index --check /dev/null ops/yourhelp-tgcamp-handoff.patch

# Каждый испорченный набор входов должен вернуть код 1
pytest -xq --tb=short -p no:cacheprovider --basetemp=.cf/handoff-missing-proof \
  --yourhelp-legacy-input .cf/handoff-missing-input -k expected_owner tests/test_yourhelp_handoff.py
pytest -xq --tb=short -p no:cacheprovider --basetemp=.cf/handoff-badhash-proof \
  --yourhelp-legacy-input .cf/handoff-badhash-input -k expected_owner tests/test_yourhelp_handoff.py
```

Основной набор дал 53 passed и 3 пропуска для явного профиля. Профиль дал 56 passed. Смежный набор дал 376 passed и 1 пропуск. Объединённый прогон в чистой копии дал 429 passed и 4 пропуска. GNU patch проверил и применил три файла на временных копиях без смещений. Вход с отсутствующим `post-adhoc.py` и вход с изменённым хешем этого файла оба завершились кодом 1 до применения патча. Отдельный запуск установленного `cf publisher-handoff` на синтетической базе подтвердил два перехода, владельца `factory` после возврата, двух соседних владельцев, две неизменные соседние квитанции, две записи аудита, `integrity_check=ok` и сохранение исключения миграции 018.

Передача после подготовки синтетической копии выполняется одной командой в каждом направлении.

```bash
cf publisher-handoff --legacy-root "$FIXTURE_LEGACY_ROOT" --next-slot "$SLOT_FOR_LEGACY" --expected factory --to legacy_yourhelp
cf publisher-handoff --legacy-root "$FIXTURE_LEGACY_ROOT" --next-slot "$SLOT_FOR_FACTORY" --expected legacy_yourhelp --to factory
```

Ожидающий слот закрывается между командами. `CF_DB` и `CF_YOURHELP_HANDOFF_CONFIG` наследуются из окружения запуска.

## Подтверждённые сухие прогоны круга 1

В каждом прогоне было 2 отправки фабрики и 1 отправка legacy. Старые, повторы, просроченные, ручные отправки и внешняя сеть дали 0. Сохранились оба владельца и обе контрольные квитанции FB и IG. Прогоны платформы, handoff, импортов со storage и издателей дали соответственно 85, 35, 137 и 176 прошедших тестов. В наборе импортов был один пропуск. Исходный Store пропускал `in_flight`, `unknown` и `partial`. Установленный `cf` вернул итогового владельца `factory`, двух неизменных соседей, две записи аудита и `integrity_check=ok`. Первый TestClient остановился в AnyIO. Зелёная репетиция Postiz первого круга вызывала решения напрямую. Независимые проверки выявили A, B и C, поэтому первый круг сохранился как сухая репетиция с итогом BLOCK.

## Вход профиля и выпуск

`--yourhelp-legacy-input DIR` требует оригинальные локальные копии `autopost.py`, `delivery.py`, `slots.py`, `post-adhoc.py` и `intake/push-slots.sh`. Профиль сверяет SHA-256 всех пяти с `LEGACY_INPUT_SHA256` в тесте до копирования и запуска. Отсутствие файла или несовпадение хеша завершает прогон ошибкой. Исходники остаются вне Git. При обновлении входов владелец legacy сверяет версию и хеши, обновляет закреплённые хеши вместе с патчем и повторяет профиль. Тест сначала выполняет `patch --dry-run --batch --fuzz=0`, затем применяет патч с теми же ограничениями к временной копии.

Расположение и права общего конфига заданы в круге 4, "Порядок ввода".

Перед выпуском из контекстов запуска legacy, фабрики и команды сравнить `stat -Lc '%d:%i'` для общего JSON, рабочей SQLite, обеих legacy-блокировок и файла замка тика. Для legacy эти имена должны разрешаться в каталог работающих скриптов, для тика замок вычисляется из фактического `CF_DB` функцией `lock_file`. При штатном удержании замка сравнить с `fstat` открытого дескриптора или с `stat -Lc '%d:%i' /proc/<pid>/fd/<fd>` в том же пространстве монтирования. До допуска значения device и inode для каждого файла должны совпасть в соответствующих процессах. Репетиция проверила общий inode под flock и отказ при его подмене.

Перед copy-back проверен whitespace патча через `git diff --no-index --check`. В этой копии отсутствуют метаданные Git и линтер смотрителя. Стандартные `git diff --check` и `factory lint` выполняются смотрителем после copy-back. Живой допуск ждёт его приёмку, серию 7/7 и 27.12 после шабата.

## Файлы круга 2

- `src/content_factory/storage.py`, `src/content_factory/yourhelp_handoff.py`
- `migrations/019_handoff_legacy_exclusions.sql`
- `tests/conftest.py`, `tests/test_yourhelp_handoff.py`
- `.gitignore`
- `ops/yourhelp-tgcamp-handoff.patch`, `ops/yourhelp-tgcamp-handoff-receipt.md`
