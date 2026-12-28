---
name: content-factory-merge-platform
description: "Загрузить перед слиянием ветки content-factory в platform: выкат, полный прогон release-gate на S3, код 75, прогон стоит в очереди S3, короткий слот --short, hq-once, тесты с файлами legacy, крон shadow_yh_daily, shadow.match.json"
metadata:
  source: skill-review
  reviewed: 2026-12-28
---

# Выкат content-factory в platform

Основной чекаут на `platform` живой: из него работает крон shadow YourHelp (04:00 UTC). Слияние меняет поведение крона.

## 1. Дерево выпуска

В отдельном worktree: `git checkout -q --detach platform && git merge --no-ff <ветка>`. Несколько веток собирай в одно дерево: хватит одного прогона.
После зелёного прогона, в основном чекауте: `git merge --ff-only <sha> && git push`. Чужую незакоммиченную правку там сохрани патчем и верни поверх.

## 2. Полный прогон на S3

На S3 только после 20:30 UTC. Днём pytest идёт на S2 через `heavy` при load5 ниже 16 (Надсмотрщик 28.12). Один раз на дерево.

```bash
cd <worktree> && bash ~/www/content-factory/.claude/skills/content-factory-merge-platform/release-gate.sh > ../gate.log 2>&1; echo rc=$?
```

- Зелёный: `RESULT OK` и `rc=0`. Вывод S3: `<worktree>/.cf/p11-release/s3.out`. "exit code 0" фоновой обёртки с `echo`/`tail` не доказательство.
- Дерево не меняй до конца. Ревью и точечные тесты веди из другого worktree.
- Код 75: слоты заняты, прогон не стартовал. Повторяй только на 75. На S2 полный прогон не переноси.
- Запусти в фоне и жди уведомления. Не опрашивай лог через `cat` в цикле.

### Длинный слот занят другим проектом

`ssh s3work 'hq status'`: наш стоит в очереди десятки минут. Та же проверка двумя кусками до 15 минут, скрипт рядом, вручную его не переписывай:

```bash
cd <worktree> && bash ~/www/content-factory/.claude/skills/content-factory-merge-platform/release-gate-short.sh > ../gate.log 2>&1; echo rc=$?
```

- Зелёный: `PYTEST rc=0`, `STAND rc=0`, `dirty=0` и `GATE rc=0 pytest=run`. `pytest=cache`: тесты сейчас не шли, `hq-once` назвал это дерево зелёным, его строка рядом с `PYTEST`. Режимы `pytest` и `stand` кончаются на `PYTEST-ONLY rc=0` и `STAND-ONLY rc=0`, полным прогоном они не считаются. `S3_DRY` и неизвестный режим дают код 2. Полный набор внутри уже идёт через `hq-once`, код 75 повторяется сам до 12 раз.
- Упал только стенд: `release-gate-short.sh stand` повторяет его без тестов.
- Вывод: `.cf/p11-release/pytest.out` и `s3.out`.
- Pytest занимает около 14,5 минут. Не влезает в 15: вернись к длинному слоту.

Снимаешь старый прогон: после TaskStop процесс на S3 остаётся в очереди. Убивай его только после `ssh s3work 'readlink /proc/<pid>/cwd'` с нашим worktree.

## 3. Тесты передачи с файлами legacy

Полный прогон их пропускает. Нужны, если менялись передача, импорт YourHelp, сверка или патч legacy.
Входные файлы (все пять, включая `intake/push-slots.sh`): на S2 `/var/tmp/cf-p11-20261223/cutover/legacy-rehearsal-input`, на S3 `/work/cf-legacy-in`.

```bash
~/bin/s3 hq run --project content-factory --kind test --short -- bash -c 'export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1; .venv/bin/python -m pytest -q -rs -p no:cacheprovider tests/test_yourhelp_handoff.py --yourhelp-legacy-input /work/cf-legacy-in'
```

Успех: все passed, skipped нет.

## 4. Ночной крон

- Меняешь `scripts/shadow_yh_*`, миграции или формат сверки: сначала репетиция на копии `/var/tmp/cfs-shadow`.
- До первого запуска нового кода сохрани копию `/var/tmp/cfs-shadow/factory-db/shadow.match.json`. Откат кода: верни и её.
- В шабат не сливай. `cf shadow match` по базе старого импорта отдельно не запускай: ложные расхождения крон не сотрёт.
- Сверка покрывает 3 последних закрытых дня по Киеву.
- После слияния: `/usr/bin/bash ~/www/content-factory/scripts/shadow_yh_daily.sh /var/tmp/cfs-shadow ~/www/.worktrees/postiz-cf-stand-v2.26.0 >>/var/tmp/cfs-shadow/daily.log 2>&1; tail -24 /var/tmp/cfs-shadow/daily.log`
- Готово: проверки 5/5, у закрытых дней `matched=true`, `mismatches` пуст, `streak` не сбился.
