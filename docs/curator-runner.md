# Раннер куратора (T3.8)

Источник: PLAN-PLATFORM 7.1 (шабат), 7.5 L0 (admit), 11 F3 T3.8, 4 (идемпотентность). Код: `src/content_factory/curator/runner.py`, контракт `curator/contract.json`, миграция `migrations/008_curator_runner.sql`, тесты `tests/test_curator_runner.py`.

Куратор остаётся внешней командой (headless `claude -p`, своя на каждого тенанта). Раннер владеет всем вокруг неё: очередью, арендой (lease), восстановлением, квотой, остановкой в шабат, песочницей и приёмом ответа.

## Путь одной пачки

```
enqueue(batch_key, asset_ids) ──> queued ──claim──> running ──curator──> output записан в job
                                    ^                  |                       |
                                    |  lease истёк /   |                       v
                                    +-- сбой (попытка) +      слоты по одному (id из batch_key+index)
                                    +-- граница шабата (без попытки)           |
                                                                               v
                                                                      done  (result: слоты + отказы с причинами)
                                              попытки кончились ──> failed (конечное состояние)
```

1. `CuratorRunner.enqueue(batch_key, asset_ids, notes)` кладёт пачку. Тот же `batch_key` с тем же входом возвращает ту же job, с другим входом даёт `BatchKeyConflict`. Чужой ассет другого тенанта не принимается. Постановка в очередь в окне шабата разрешена: это запись, не действие.
2. `run_next()` сначала возвращает в очередь job'ы с истёкшей арендой (`recover`), потом проверяет шабат, потом квоту и берёт самую старую job. Раннер на тенанта: чужие job'ы ему не видны.
3. Куратор запускается подпроцессом, stdout разбирается строго по `contract.json`. Валидный ответ записывается в job (`output`) до первого слота.
4. Каждое предложение проходит `planner.admit()`, проверку шабата по времени слота, проверку фактов (если у тенанта есть `facts_ref`) и проверку, что медиа из этой пачки. Прошедшее становится `Slot` через `Store.add_slot`, отказ записывается в `result.rejected` с причинами. Слот создаётся без апрува: карточку апрува шлёт бот позже, а `admit` на этапе планирования оценивает содержание, поэтому кандидат проверяется как одобренный.

## Что гарантировано и чем доказано

| Гарантия | Как устроено | Тест |
|---|---|---|
| Убитый на середине прогон восстанавливается без дубля слотов | Аренда с heartbeat; после истечения job возвращается в очередь, попытка списана. Id слота = `uuid5(tenant, batch_key, index)`, готовый `output` не запрашивается у куратора повторно, существующие слоты пропускаются | `test_a_runner_killed_in_the_middle_of_a_run_is_recovered_without_duplicate_slots` (настоящий SIGKILL процесса раннера), `..._in_the_middle_of_the_slots_...`, `..._after_the_last_slot_but_before_done_...` |
| Зомби не портит чужую работу | Все записи воркера идут с `lease_token` (compare-and-swap), `output` пишется один раз; слот создаётся в одной транзакции с проверкой аренды | `test_a_worker_that_lost_its_lease_cannot_change_the_job`, `test_a_worker_that_wakes_up_after_the_heir_finished_creates_nothing`, `test_a_worker_that_stalls_after_the_check_cannot_make_a_slot_the_heir_rejected` |
| Один batch, один набор слотов | `UNIQUE(tenant, batch_key)` плюс детерминированные id | `test_enqueue_is_idempotent_per_batch_key`, `test_a_finished_batch_is_not_run_again_when_it_is_enqueued_again` |
| Квота на тенанта | `max_runs_per_day` по локальным суткам тенанта и `max_concurrent`; запуск пишется в `curator_run` до подпроцесса, убитый запуск тоже считается | `test_runs_per_day_...`, `test_the_day_is_the_tenants_local_day`, `test_a_killed_run_still_counts_against_the_quota`, `test_concurrency_is_capped_per_tenant` |
| Остановка на границе шабата | Не стартует в окне и за `timeout` до него; gate повторяется после подготовки входов, прямо перед созданием процесса; идущий запуск убивается группой процессов (SIGKILL) в момент начала окна; брошенный убитым раннером куратор кончается сам по `alarm`; job в очереди без списания попытки, `not_before` = конец окна. Между слотами граница проверяется тоже | `test_nothing_starts_inside_the_window`, `test_a_run_that_could_not_finish_before_the_window_is_not_started`, `test_a_window_that_opens_while_the_input_is_staged_prevents_the_start`, `test_a_running_curator_is_killed_at_the_window_and_the_job_waits_...`, `test_the_curator_of_a_killed_runner_ends_by_its_own_deadline`, `test_the_slots_stop_at_the_boundary_and_continue_after_it` |
| Ошибка расчёта шабата = запрет | `shabbat.check` не бросает, а раннер ловит и его исключения; неаварийный `Verdict` без `allowed` останавливает. Код `error_*` отдаётся в `RunReport.code` для алерта | `test_an_error_in_the_shabbat_evaluation_stops_everything`, `test_a_naive_clock_is_a_stop_not_a_go` |
| Ответ проверяется строго | Один JSON-объект, без текста вокруг, без дублей ключей и NaN, без лишних полей, с лимитом размера; нарушение стоит попытки | `test_anything_but_one_contract_valid_object_is_rejected` (39 случаев), `test_output_that_breaks_the_contract_makes_no_slots` |
| Предложение проходит политику | `admit`, шабат по времени слота (с lead 15/60 мин для фото/видео), факты, членство медиа в пачке, время в будущем | `test_each_proposal_is_judged_...`, `test_a_slot_in_the_shabbat_window_is_rejected_even_without_a_blackout_rule`, `test_free_prose_with_a_number_or_guarantee_never_becomes_a_slot` |
| Песочница | Окружение не наследуется, секреты каналов и ботов в `env_allow` запрещены, свой cwd/HOME/TMPDIR, копии входов только этого тенанта и пачки на чтение, своя сессия процессов, лимит размера файла | `test_the_curator_sees_nothing_but_its_own_sandbox`, `test_only_the_inputs_of_this_batch_are_staged_...`, `test_env_allow_can_never_name_...` |

## Конфиг тенанта

`tenants/<slug>/curator.yaml` (загрузка `load_curator_config`). Поля и умолчания в `CuratorConfig`. Боевые конфиги: `tenants/wwg/curator.yaml`, `tenants/yourhelp/curator.yaml`, флаги `claude -p` проверены на стенде в T3.3 (`docs/curator.md`):

```yaml
command: [claude, -p, "<инструкция>", --model, sonnet, --tools, Read, --allowedTools, Read, --permission-mode, dontAsk,
          --strict-mcp-config, --no-session-persistence, --disable-slash-commands, --json-schema, "{contract_json}"]
prompt_file: curator.md        # внутри папки тенанта; копия ложится в input/prompt.md и подаётся на stdin
sandbox: bwrap                 # тюрьма bubblewrap (curator/sandbox.py); none только для тестов
timeout_s: 1200
max_attempts: 2
max_runs_per_day: 6
env_allow: [CLAUDE_CODE_OAUTH_TOKEN]  # ключ самого куратора к LLM; ключи каналов, Postiz и ботов запрещены
```

В `command` работают подстановки `{box}`, `{input_dir}`, `{contract}`, `{contract_json}` (контракт одной строкой без `$schema`/`$id`), `{prompt}`. Тот же путь доступен через `CF_INPUT_DIR` и `CF_CONTRACT`. `HOME` песочницы пуст, поэтому логин `~/.claude` куратору не виден: ключ к LLM передаётся через `env_allow`.

Что куратор видит в `input/`: `input.json` (тенант, каналы без секретов и внешних id, лимиты расписания, заметки пачки, описания ассетов), `contract.json`, `policy.md` и `prompt.md` (если заданы `tenant_dir` и `prompt_file`), `assets/NNN.ext` для локальных файлов, которые вместе влезли в `max_stage_bytes`. Остальные ассеты описаны без файла (`file: null`), URL с подписью не передаётся.

## Песочница: что она не изолирует

Раннер защищает то, что можно защитить без ядра: окружение, рабочий каталог, копии входов, группу процессов, размер файла, отсутствие у куратора доступа к нашей базе. С `sandbox: none` права процесса остаются правами пользователя раннера: подпроцесс технически может читать другие файлы этого пользователя и ходить в сеть. `sandbox: bwrap` (T3.3) запускает команду в тюрьме bubblewrap, где видны только система, каталог бинаря и своя песочница, и проверяет тюрьму пробой при создании раннера (`docs/curator.md`). Сеть в тюрьме остаётся (CLI ходит к API), это DEBT. На macOS bwrap нет, там куратор не запускается.

## Восстановление: что где убили

| Момент | Состояние после падения | Что делает следующий раннер |
|---|---|---|
| Куратор работает | `running`, `output` пуст, строка в `curator_run` без исхода | Аренда истекла: исход `lease_expired`, попытка списана, каталог песочницы убран (только каталог этой аренды: его имя содержит её токен, поэтому новый владелец не теряет свой), job снова в очереди. Куратор запускается заново (он без внешних эффектов) |
| `output` записан, слотов нет | `running`, `output` есть | Новый запуск куратора не нужен: слоты создаются из записанного ответа |
| Часть слотов создана | то же | Существующие слоты (по id) пропускаются, остальные создаются |
| Все слоты созданы, `done` не записан | то же | Все id найдены, ставится `done`, дублей нет |
| Граница шабата | `queued`, `output` сохранён, `not_before` = конец окна | После окна продолжает с того же места, попытка не списана |

Брошенный подпроцесс убитого раннера по pid не ищется (повторное использование pid сделало бы убийство опасным). Перед exec он взводит `alarm(timeout_s)`, который переживает exec: без раннера куратор всё равно кончается к своему сроку, а стартовый gate оставляет под этот срок запас до окна шабата. Его stdout указывает в удалённый каталог, ответ потерян. Граница: команда, перехватывающая SIGALRM, и потомки вне процесса команды (в `command` писать `exec`, где есть обёртка).

## Решения

- **Ответ сохраняется до слотов, id слота выводится из `batch_key`.** Отвергли: запоминать слоты только в памяти раннера и при восстановлении запускать куратора заново (недетерминированный куратор выдал бы другой набор поверх уже созданных слотов); случайные id слотов с отдельной таблицей соответствия (дубль возможен, если упали между созданием слота и записью соответствия).
- **Все слоты одной транзакцией не делаем.** `Store.add_slot` коммитит сам, и дублировать его SQL в раннере значило бы получить расхождение при следующей миграции слота (в плане уже стоит `origin`). Вместо атомарности работает идемпотентность по id.
- **Раннер не берёт `Store.lock()`.** Этот замок принадлежит тику публикации, прогон куратора идёт минуты, замок заблокировал бы публикацию.
- **Входы копируются, не линкуются.** Отвергли симлинки на оригиналы: процесс с правом записи пишет сквозь них в библиотеку.
- **Остановка в шабат убивает группу целиком, без SIGTERM.** Куратор не хранит состояния, плавная остановка ничего не сохранит, а граница должна выдерживаться.
- **Квота считает запуски, а не удачи.** Падающий куратор тоже тратит бюджет LLM.

## Что осталось за этой задачей

- Подключение раннера к CLI и боту (`factory curator run`), расписание вызова `drain()`: отдельный шаг интеграции.
- Расширение контракта (клейм-шаблоны `FactClaim`, зрительные вердикты) и промпты по `kind`: сделано в T3.3, контракт v2 (`docs/curator.md`). Тексты по каналам в v2 не вошли (DEBT).
- Миграция называлась `005_curator_runner.sql`, при слиянии волны B перенумерована в `008` (005 policy_admit, 006 bot_gateway, 007 approval_cards). Контрольная сумма хранится по версии: БД, где она уже применялась как 005, нужно пересоздать.
