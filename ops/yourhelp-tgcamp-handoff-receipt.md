# Репетиция отката YourHelp, 21-22.12.2026

## Круг 4, 22.12: фиксированный конфиг, смешанный план, заморозка пограничного слота

**Статус 23.12:** профиль с входами legacy после правок по ревью дал 125 passed. `tests/test_storage.py` и `tests/test_platform.py` дали 127 passed. После правок N1-N3 профиль вместе с `tests/test_yourhelp_bootstrap.py` дал 194 passed. Остальные команды приёмки ниже после правок не запускались, приёмка открыта.

### Что изменено

- Отметки `.tgcamp-handoff` больше нет. Отказ команды не меняет режим загрузчика.
- Режим включает один файл `<legacy_root>/.tgcamp-handoff.json` с ключами `cf_db` и `legacy_root`. Его читают команда, загрузчик и крон. Оболочка команды заранее задаёт `CF_YOURHELP_HANDOFF_CONFIG` из рабочей конфигурации. Загрузчик и крон находят файл в своём каталоге.
- Без пригодного файла крон удерживает tgcamp, команда отказывает. Загрузчик ставит план, если строки с tgcamp прежние, иначе отказывает (код 2).
- Сверка байтов `slots.json` стоит последней перед коммитом, под `.slots.lock`.
- Новая строка tgcamp, в том числе смешанная, сохраняется в плане. FB и IG выходят. tgcamp ждёт, пока строка с тем же временем появится в SQLite.
- Загрузчик не даёт снять, перенести или удержать ждущий слот, по которому план и SQLite согласны.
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
| 2 | отказ проверки плана или замка; конфиг или SQLite недоступны, а строки tgcamp изменились | прежний |
| 75 | `.slots.lock` или SQLite заняты, повторить позже | прежний |
| 74 | замена прошла, fsync каталога не подтверждён, повторить | новый |
| 1 | `delivery.py` без `install_plan` или сбой запуска | прежний |

### Порядок ввода (на живом ничего не выполнялось)

1. Подготовить рабочую SQLite с миграциями 018, 019 и 020 и каналом `yourhelp-tgcamp`. Проверить, что есть `.slots.lock`, `.queue.lock` и замок тика рядом с базой.
2. Положить `/root/compute/yourhelp-autopost/.tgcamp-handoff.json`: `{"cf_db": "<абсолютный путь базы>", "legacy_root": "/root/compute/yourhelp-autopost"}`. Владелец root, режим 0644 или 0640 с группой фабрики. Запись группе и остальным запрещена. Симлинк не принимается. Старый код этот файл не читает.
3. Импорт и передачу запускать от `pavel`, как тик: от root проверка медиа пройдёт и там, где тик файл не прочитает. Права пользователя команды: проход по всем родительским каталогам (включая `/root`), чтение конфига, `slots.json`, `slots-state.json`, `queue.json`, `posted.jsonl`, обоих замков и медиа legacy, запись в базу и её каталог. Крон и загрузчик читают базу от root. В рабочей оболочке оператора закрепить путь конфига в `CF_YOURHELP_HANDOFF_CONFIG`, а `CF_DB` и `CF_TENANTS_ROOT` задать теми же, что в `tick.env`. Без `CF_TENANTS_ROOT` импорт возьмёт `tenants` из текущего каталога, где у канала стоит `dry`, и запишет `dry` в рабочую базу.
4. Preflight до патча: права и inode, `stat -Lc '%U %a %d:%i %n'` для конфига, базы и трёх замков из всех трёх контекстов запуска. Значения device и inode совпадают.
5. Под `flock` на `.slots.lock` положить `delivery.py`, `autopost.py`, `slots.py`. Потом `intake/push-slots.sh` в каноне. Sudoers разрешает `sudo -n env ... python3`.
6. Preflight после патча, только чтение: `sudo -n python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import delivery; print(delivery.tgcamp_database(sys.argv[1] + "/.slots.lock"))' /root/compute/yourhelp-autopost` печатает путь рабочей базы. Команда проверяет конфиг. Канал и миграции проверяет пункт 1.
7. Издатель, пока владелец legacy. До этого пункта `ops/yourhelp_bootstrap.py check` уже прошёл: он ждёт `dry` и сверяет хеш базы, а первый тик базу меняет.
   - В рабочей копии `$CF_TENANTS_ROOT/yourhelp/tenant.yaml` на `/secure` у `yourhelp-tgcamp` поставить `publisher: telegram`, `external_id` (ID канала, как `TG_CAMP` у legacy) и `secret_ref` (имя переменной). Токен того же бота лежит под этим именем в `tick.env`. Репозиторный `tenant.yaml` остаётся `dry`.
   - `cf tenant validate "$CF_TENANTS_ROOT/yourhelp/tenant.yaml"`, затем один тик через юнит из `deploy/yourhelp/README.md`: он переносит настройку в базу.
   - Сверка: `sqlite3 "file:$CF_DB?mode=ro" "SELECT json_extract(config,'$.publisher'), json_extract(config,'$.external_id'), json_extract(config,'$.secret_ref'), active_publisher FROM channel WHERE id='yourhelp-tgcamp'"`.
   - Передача на `factory` отказывает до записи, если в базе `dry`, пустой `external_id` или пустой `secret_ref`. Сам токен и ID канала она не проверяет. Откат на legacy этой проверки не делает.
8. Команду передачи запускать только после патча: старый legacy не читает владельца. В день передачи, прямо перед ней, пока каналы у legacy, взять свежий план: `cf --db "$CF_DB" import yourhelp --tenant yourhelp --source /root/compute/yourhelp-autopost/slots.json --media-root /root/compute/yourhelp-autopost --apply --refresh-pending`.
   - Ключ добавляет новые слоты и обновляет текст и медиа у слотов без доставок. Строка `kept slot <id>: <причина>` значит, что слот или его время не изменились. Время меняет `cf slot move`. При другом виде или каналах слот отменить в фабрике или вернуть прежнюю строку плана.
   - Передача на `factory` сама сверяет каждый общий слот с планом: время, вид, текст, медиа, удержание `ask`. При расхождении она отказывает и печатает ID слотов и поля без текста. При `held for approval` ключ `--refresh-pending` не поможет: снять `ask` в плане или отменить слот в фабрике.
   - Она отказывает, если импортированного слота больше нет в плане legacy: `cf slot cancel` или вернуть строку.
   - Она отказывает и при непригодном локальном файле: нет файла, не читается, больше 50 МБ. Legacy сжимает такой рилс сам, фабрика нет. Файл сжать до 50 МБ под тем же именем (legacy отправит его и в FB) или отменить слот в фабрике.
9. Выпуск фабрики откатывать лишь после передачи канала на `legacy_yourhelp` новым кодом: старый тик не читает границу и исключения и при владельце `factory` повторно отправит слот, который уже отправил legacy. На старом выпуске `cf import yourhelp` не запускать: он добавит слоты без текста и медиа каналов. После возврата нового выпуска их исправит только `--refresh-pending`.

Пока записи передачи в SQLite нет, загрузчик ставит любой план верной формы под замком.

### Однокомандный откат

```bash
cf --db "$CF_DB" publisher-handoff --legacy-root /root/compute/yourhelp-autopost --next-slot "$NEXT_SLOT" --expected factory --to legacy_yourhelp
```

Выполнять только после приёмки, серии 7/7 и 27.12 после шабата.

### Новые слоты после передачи

Команды `cf import-autopost` нет. ID слотов legacy совпадают с ID из `cf import yourhelp`. Этот импорт при владельце legacy добавляет новые записи. Существующий ID он обновляет только с ключом `--refresh-pending`. Автоматической синхронизации нет: пока строку не импортировали, tgcamp по ней не выйдет. Через 3 часа после времени слота окно закрывается.

Порядок первой недели, когда в плане появились новые строки tgcamp:

1. Откат командой выше. `NEXT_SLOT` - ближайший ожидающий слот A, который есть в обоих планах. Строка раньше A или в то же время, которой нет в SQLite, откат остановит: её убрать из плана или ждать 3 часа после её времени.
2. Импорт: `cf import yourhelp --tenant yourhelp --source <канон>/slots.json --media-root /root/compute/yourhelp-autopost --apply --refresh-pending --db "$CF_DB"`. При владельце `factory` он новые строки tgcamp пропускает.
3. Дождаться, пока legacy отправит слот A. Граница идёт только вперёд, поэтому передать обратно с самим A нельзя.
4. Передача со следующим ожидающим слотом B: та же команда, `--next-slot <B> --expected legacy_yourhelp --to factory`. Строк `pending only in legacy` в выводе быть не должно.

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
- **`social.py` не проверен.** Его нет среди копий. Не подтверждено, что `social.push` вызывает shell и что участник узнаёт об отказе. Смотрителю: `grep -n -A10 'def push' intake/social.py` в каноне и проверка, что код возврата не теряется.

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
