---
name: verify-content-factory
description: Проверить content-factory после каждого принятого блока, перед выкатом и по запросу. Тесты и браузерный smoke админки на S3, статические проверки форка Postiz, соседи на S2 (прод Postiz). Читает результат и говорит, что зелёное, а что ещё не покрыто.
---

# Проверка content-factory

Сверь цель и правила с [MANIFEST.md](../../../MANIFEST.md), [DECISIONS.md](../../../DECISIONS.md) и [NEXT.md](../../../NEXT.md). Выбери сценарии по затронутому месту из карты. Smoke идёт всегда: [smoke](features/smoke.md), [админка](features/admin.md), [политика и публикация](features/policy.md), [бот](features/bot.md), [библиотека и куратор](features/library-curator.md), [стенд и сквозной прогон](features/stand-e2e.md), [бэкап Postiz](features/backup-postiz.md).

Фабрика работает на изолированном тестовом стенде S2. Прод Postiz `127.0.0.1:4007` на S2 принадлежит соседям (legacy autopost): его только читаем.

## Запуск

Из корня рабочей копии content-factory на S2:

```bash
bash .claude/skills/verify-content-factory/run.sh            # всё: tests stand fork neighbors
bash .claude/skills/verify-content-factory/run.sh tests stand # диагностика по ходу работы
```

Приёмка блока и выкат: только полный прогон без аргументов. Выборочный прогон не считается проверкой. Неизвестный режим даёт exit 2.

- `tests`: полный pytest на S3 через `~/bin/s3` (venv в зеркале, ~1.5 мин). На хосте S2 полный pytest не гоняй.
- `stand`: `scripts/admin_devstand.py` с выдуманными данными на 127.0.0.1 S3, вход как у форка Postiz (`/cf/sso`, HS256 на 60 с), `scripts/shoot_admin.cjs` снимает 15 экранов на 1700 и 390. Скрипт падает на ошибке страницы, нарушении CSP, упавшем запросе и статусе не 200. Chromium на хосте S2 не запускай.
- `fork`: `~/www/postiz-cf/scripts/behavior-matrix.sh --only BM00` (статика патч-набора, потолок 10 касаний). BM01 отдельно запускается на стенде T4.7. BM02-BM16 ещё в очереди.
- `matrix` (не входит в `all`): релизный шлюз форка на живом стенде, `CF_BM01_STAND=1 bash scripts/behavior-matrix.sh` в `~/www/.worktrees/postiz-cf-stand-v2.26.0`. Зелёный только при 0 FAIL и 0 TODO. Меняет состояние стенда, гоняй один раз на пачку и по одному.
- `neighbors`: один GET корня прод Postiz (ответ ниже 500) и состояние контейнеров `postiz`, `postiz-postgres`, `postiz-redis`, `temporal`.

Переменные: `CF_FORK` (путь форка), `CF_PROD_POSTIZ` (адрес пробы). Весь прогон ~4 минуты.

## Как читать

Каждая строка `OK|FAIL|INCOMPLETE <сценарий>: <проверка>`. Итог в последней строке.

- **RESULT OK (0)**: все выбранные сценарии зелёные.
- **RESULT FAIL (1)**: подтверждён дефект. Список упавших тестов печатается под строкой FAIL, полный вывод в папке доказательств.
- **RESULT INCOMPLETE (3)**: не хватило среды. Код 74/75 от S3 значит: S3 занят или идёт эфир alivespace. Повтори после окна. INCOMPLETE не считается зелёным.

Доказательства: `.cf/verify/<UTC>/` (pytest.log, stand.log, fork.log, `screens/*.png`). Папка `.cf/` вне git. При правке вёрстки или новой странице открой глазами `screens/<экран>-390.png` затронутого экрана. При редизайне открой и 1700.

Тесты с настоящими оригиналами WWG (`test_derivatives.py::test_real_wwg_originals_*`) и настоящим legacy-движком (`test_bridge_legacy.py::test_real_engine_contract`) на S3 пропускаются: файлы есть только на S2. Правка derivatives или моста: прогони их на S2 точечно через `heavy`. Временные файлы вне `/mnt/s3-cold`: там pytest идёт в 10 раз медленнее.

```bash
heavy .venv/bin/python -m pytest -q -p no:cacheprovider --basetemp="$(mktemp -d)" tests/test_derivatives.py::test_real_wwg_originals_read_only_copied_before_processing tests/test_bridge_legacy.py::test_real_engine_contract
```

## До и после выката

1. До выката: прогон `run.sh` на коммите выката. Запиши в отчёт короткий SHA и итог.
2. Выкат на прод появится с F7 (WWG cutover). Тогда этот раздел получает адрес прода, health (`cf health status`) и откат. До этого "выкат" = слияние в `platform` и пуш.
3. Красный после слияния: `git revert` слияния в `platform`, пуш, повторный прогон. В отчёте слово "откат", причина и SHA.
4. Отчёт: `python3 ~/www/server-root/scripts/steward/notify.py content-factory "..."`, языком пилота, 1-3 скриншота из `screens/`.

Новая фича без файла в карте получает файл в том же блоке: что проверяем, зелёное условие, покрывающий сценарий или тесты.
