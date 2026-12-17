
# П.10: план чистой установки второго тенанта

Файлы не менял. Файл плана записать не дали (путь вне рабочих каталогов), план целиком ниже.

Главная находка: стенд сегодня из свежего клона не поднимается.
- `dist` и `.next` в git нет, их собирали на S3.
- `reset.sh` требует прод Postiz на порту 4007.
- Порт 4017 вшит в compose, relay и фронт.
- Админки фабрики в стенде нет, она есть только в shadow.

## Решения

**1. Что значит "чисто"**
- Каталог `mktemp -d /var/tmp/cf-clean.XXXX` на локальном диске, не на NFS: общий SQLite работает в WAL.
- Внутри `home/` (пустой HOME), `work/` (клоны из bundle), `state/`.
- Команды идут через `env -i HOME=$root/home PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 bash --noprofile --norc -euo pipefail`.
- Скрипт своих команд не хранит. Он вырезает из README блоки с меткой `<!-- clean-install:N -->` и исполняет по порядку.
- Входов три, все описаны в README: `CF_FACTORY_SRC`, `CF_POSTIZ_SRC` (URL или bundle), `CFT_PORT`.
- Ворота grep по "чистому набору путей" обоих клонов: `/Users/`, `/home/<user>`, `~/www`, `$HOME/www`, `/mnt/`, `/secure`, `server-root`, `vault`, `inv-`, `mint `, `~/.claude`, `heavy `, `/root/compute`. Исключения лежат в `scripts/clean-install-allow.txt`.
- Ворота рендера `docker compose config --format json`: каждый bind под `$root`, каждый образ либо публичный с пином, либо собран в этом прогоне (метка `cf.clean.run`).
- После прогона в `home/` нет учётных файлов.
- Отдельный проект `postiz-cf-clean`, порт 4057. Стенд, shadow и пилот не затронуты.
- Вне набора остаются shadow-скрипты, импортёр YourHelp, `research/`, skill verify. Это строки в DEBT.

**2. Куратор без логина автора**
- Проверка использует офлайн-куратор: `offline_curator.py` в каталоге тенанта, только stdlib, детерминированный.
- Он идёт через тот же `curator/runner.py`, тот же bwrap, контракт v2 и `_judge` с FactClaim. Инвариант "без ключей, в песочнице" сохранён, токена нет совсем.
- Свой логин CLI остаётся вторым путём в README (замена `command` и `env_allow`). Проверка его не запускает.
- Куратор работает процессом на хосте, как в демо: bwrap внутри контейнера требует привилегий. Вместо цикла одна команда `cf curator drain`.
- Решение 15.12 "заглушку отвергли" остаётся в силе для демо. Здесь проверяется установка, PASS печатает `curator=offline`.

**3. Шабат**
- Единственный источник в чистой установке: `content_factory.shabbat` (локации тенанта плюс платформенный конверт).
- Его уже вызывают runner, admission, бот, scheduler и policy API для guard форка.
- Скрипт хоста остаётся дополнительным стопом в авторских обёртках: `curator-loop.sh`, `take-when-quiet.sh`, `shadow_yh_*.sh`.
- Проверка до сборки спрашивает модуль на горизонт прогона. Окно близко: `HOLD`, код 10, ничего не запущено.
- Шаг README: слот на субботу получает отказ `shabbat`. Отказ на уровне guard Postiz в чистой установке не проверяется, его покрывает матрица стенда.

**4. Форк без публикации**
- `git bundle create postiz-cf.bundle cf-stand-v2.26.0`, около 61 МБ. Перед этим проверка "0 недостающих объектов": репозиторий частичный.
- Сборка из клона: `docker run node:22` с `pnpm install --frozen-lockfile` и тремя build, порт вшит аргументом.
- Потом прежний тонкий `Dockerfile.stand` поверх публичного `ghcr.io/gitroomhq/postiz-app:v2.26.0`.
- Оценка, не замер: 25-45 минут на нагруженном S2, пик диска 8-10 ГБ. Всё лежит в `$root` и уходит с ним, новый слой около 0,3 ГБ.
- Старт требует 25 ГБ свободно, стоп ниже 12 ГБ. Сейчас свободно 69 ГБ.
- Для отладки есть `--dist-cache DIR`, PASS тогда помечен `dist=cache`.
- Колёса фабрики: `pip download --require-hashes` по `requirements.lock` в контейнере.

**5. Второй тенант**
- `examples/tenants/kolos/`: "Пекарня Колос", commerce, Киев.
- Файлы: `tenant.yaml` (approval manual, `facts_ref` и `facts_version`, канал `cft-telegram` организации `cft-org`), `policy.md`, `claims.yaml`, `facts.json` (выдуманные часы, адрес, цена), `curator.yaml`, `curator.md`, `offline_curator.py`.
- Подпись использует `{{claim:hours}}`.
- README создаёт тенант командами: `cp -R`, `cf tenant validate`, `cf db migrate`, `cf bot bind`, `cf member add`, `cf approver add`, `cf admin link-postiz-user`.
- Первый тенант `demo` (charity, dry) остаётся в той же БД. Это проверка изоляции по `tenant_id`.

**6. Что переиспользовать и что авторское**

Переиспользуем:
- `reset.sh`: диск 169-195, владение по меткам 267-311, CA 227-241, рендер 246-264.
- `compose.test.yml` целиком; из `compose.demo.yml` сервисы `cft-fake` с симулятором, `cft-bot`, `cft-stt`.
- `telegram_fake.py`: `/sim/inject` 653-674, `/receipts` 508-514.
- Из shadow: процесс "админка плюс policy" `compose.shadow.yml:216-264`, маршруты `/cf` в `shadow/gateway.conf:33-47`.
- `factory/Dockerfile`, `identity.json`, `seed-postiz.cjs`.
- Образец заглушки куратора `tests/test_curator_bot_batches.py:36-55`.

Авторское в форке:
- `reset.sh:51` (путь `$HOME/www/content-factory`), `:33-35` и `:198-199` (нужен прод на 4007), `:32,36,318,331` (проект и порт), `:28` (образ не собирается), `:71` (колёса без источника), `:79` (`heavy`).
- `deploy/README.md:7-16` (сборка на S3), `:19-22`, `:25`, `:73-74`, `:207`, `:211`.
- `compose.test.yml:33-35,195,222,247,274`; `compose.demo.yml:37,76,153`.
- `curator-loop.sh:8-9,35,55-56,109-111`; `take-when-quiet.sh:94`; `demo/tenants/cft-demo/curator.yaml:6-31`.
- `Dockerfile.stand:10-14` (dist вне git); `record.py:650-651`.

Авторское в фабрике:
- `README.md:200-208` (только фаза 1); `scripts/check_postiz_policy.py:165`; `curator/dry_run.py:94-98,331`.
- `tenants/wwg/tenant.yaml:8,37-38`; `tenants/*/curator.yaml:6-31`.
- `scripts/shadow_yh_daily.sh:13,50,53-54`; `scripts/shadow_yh_refresh.sh:13`.
- `.claude/skills/verify-content-factory/run.sh:13-15,31,68`.
- Ассеты демо лежат в неотслеживаемом `.cf/demo-bot/assets/`.

## Блоки

| id | Что | Файлы | Готово, когда | Кто | Часы |
|---|---|---|---|---|---|
| C0 | Проба: bundle, клон, сборка HEAD форка в контейнере node, замер времени и диска | нет | образ `postiz-cf-clean:<sha7>` с меткой ревизии HEAD; `grep -r 127.0.0.1:4017 apps/frontend/.next` пуст; числа в NEXT.md | смотритель | 1,5 |
| C1 | `build.sh`: сборка в контейнере плюс тонкий слой, `--port`, `--tag` | форк `deploy/stand/build.sh`, `deploy/README.md` | `env -i HOME=$(mktemp -d) PATH=/usr/bin:/bin deploy/stand/build.sh --port 4057 --tag postiz-cf-clean:$(git rev-parse --short HEAD)` даёт код 0 из клона bundle | Sol | 2 |
| C2 | Параметры в `reset.sh` и compose: проект, порт, образ, оверлеи, колёса с PyPI; снимок прода только при его наличии | форк `stand/reset.sh`, `compose.test.yml`, `compose.demo.yml`, `scripts/test/demo-compose.test.sh` | `bash scripts/test/demo-compose.test.sh` зелёный; сухой `reset.sh $state --project postiz-cf-clean --port 4057` без `4017` и `$HOME/www`; сухой прогон со старыми умолчаниями не изменился | Sonnet xhigh | 3 |
| C3a | Офлайн-куратор и поле `input_files` в `CuratorConfig` (файлы тенанта попадают в `input/`) | `src/content_factory/curator/runner.py`, `examples/tenants/kolos/offline_curator.py`, `tests/test_curator_offline.py` | `pytest tests/test_curator_offline.py tests/test_curator_runner.py -q --basetemp=/var/tmp/pt` зелёный, слот создан под bwrap | Sonnet xhigh | 2,5 |
| C3b | Файлы тенанта `kolos` и тест примеров | `examples/tenants/kolos/*`, `tests/test_example_tenants.py` | `cf tenant validate examples/tenants/kolos` даёт код 0; тест сверяет дайджест `facts.json` и id с `identity.json` | Sol | 1,5 |
| C4 | Оверлей: `cft-factory` как админка плюс policy на общей БД, цикл `cft-tick`, шлюз с `/sim` и `/cf`, секрет SSO | форк `deploy/compose.clean.yml`, `stand/infra/gateway.clean.conf`, `deploy/README.md` | `curl -fsS 127.0.0.1:4057/api/` 200, `/sim` 200, `/cf/plan` отвечает; сеть `postiz-cf-clean_stand` internal; все bind под `$root` | Opus | 3 |
| C5 | Живой проход руками: фото и текст в бот, drain, слот, апрув через SSO, DRAFT, tick, квитанция. Скрипт апрува | `scripts/approve_via_admin.py` (Sonnet), прогон смотрителя | `/receipts` содержит ровно 1 отправку; `cf status --tenant kolos` показывает внешний ID; в `event_log` апрув `via=admin`; слота `demo` в Postiz нет | смотритель | 2,5 |
| C6 | README "Чистая установка" с метками и скрипт: preflight, ворота, прогон блоков, проверки, уборка только своего | `README.md`, `scripts/clean-install-check.sh`, `scripts/clean-install-allow.txt` | `scripts/clean-install-check.sh --postiz-src <bundle>` печатает `PASS`; повтор тоже `PASS`; проект `postiz-cf-clean` после прогона пуст; `StartedAt` прода и стенда не изменился | Opus | 4 |
| C7 | Голосовое: сборка STT из `deploy/stt`, CC0-фикстуры фото и голоса | `examples/clean-install/materials/*`, `README.md`, скрипт проверки | строка PASS содержит `voice=ok` | Sonnet, смотритель | 2 |
| C8 | Второй взгляд по README и скрипту без выводов автора; журналы | `DECISIONS.md`, `MANIFEST.md`, `DEBT.md`, `NEXT.md` | ревью без блокеров; PASS от другого unix-пользователя, если он есть | Codex с чистым контекстом, смотритель | 1,5 |

Порядок:
1. C0 первым.
2. Параллельно C1, C3a, C3b.
3. C2 после C1, C4 после C2.
4. Второй день: C5, C6, C7, C8.

C4 и всё с поддельным CA и алиасами хостов Sol не отдавать: его останавливает фильтр.

## Риски

1. HEAD форка целиком не собирали после `59305cec`, правки шли тонким слоем. C0 снимает этот риск первым.
2. Порт 4017 вшит в трёх местах. Проверка: при `CFT_PORT=4057` строки `4017` нет в рендере и в `.next`.
3. `down -v` не по тому проекту. Проверка владельца по меткам остаётся, имена стенда, shadow и пилота под запретом.
4. Путь "слот из бота, promote, публикация" для commerce с фактами на стенде не проходили. Поэтому C5 идёт до README.
5. Шабат: пятница 18.12, стоп около 13:00 UTC. Финальный PASS до этого или в воскресенье.
6. Диск: пик около 10 ГБ. База 7 ГБ на S2 уже есть, на чужой машине это скачивание.
7. Whisper на синтетическом голосе. C7 отдельный, базовый PASS идёт с фото и текстом.
8. В публичном будущем репозитории отслеживаются настоящие `tenants/wwg` и `tenants/yourhelp`. Проверка обходит их через `CF_TENANTS_ROOT=$state/tenants`, вынос идёт в DEBT.

## Отвергнуть (запись в DECISIONS)

Готовый образ `postiz-cf-test:v2.26.0-cf1-stand` или его `docker save` как источник Postiz в чистой установке. Он собран на S3 автора, порт 4017 вшит, по README не воспроизводится и скрывает поломку полной сборки HEAD.

---

***Итог:*** план п.10 готов: 6 решений, 10 блоков на 24 часа работы в 2-3 потока, один отказ для DECISIONS.

***От тебя:*** ничего, можно дальше. Одно допущение: запрет "no foreign images" читаю как "чужие образы не трогать", сборке нужен публичный `node:22` с пином.

***Дальше:*** запустить C0 (проба сборки HEAD форка), он решает, укладывается ли п.10 в 2 дня. Альтернатива: начать с C3a и C3b, они от сборки не зависят.
