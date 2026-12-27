---
name: content-factory-merge-platform
description: "Загрузить перед слиянием ветки content-factory в platform: выкат, полный прогон release-gate на S3, код 75, тесты с файлами legacy, ночной крон shadow_yh_daily, сверка shadow.match.json"
metadata:
  source: skill-review
  reviewed: 2026-12-24
---

# Выкат content-factory в platform

Основной чекаут на `platform` живой: из него работает ночной крон shadow YourHelp (04:00 UTC). Слияние в `platform` меняет поведение крона.

## 1. Дерево выпуска

Собирай и проверяй в отдельном worktree:

```bash
cd <worktree>
git checkout -q --detach platform && git merge --no-ff <ветка>
```

После зелёного прогона, в основном чекауте: `git merge --ff-only <sha> && git push`.

## 2. Полный прогон на S3

Скрипт `release-gate.sh` лежит рядом с этим файлом и работает с текущим worktree. Дерево не меняй до конца прогона. Ревью и точечные тесты на S3 веди из другого worktree: зеркало у каждого своё.

```bash
cd <worktree> && bash ~/www/content-factory/.claude/skills/content-factory-merge-platform/release-gate.sh > ../gate.log 2>&1; echo rc=$?
```

- Зелёный прогон: `RESULT OK`. Вывод S3 лежит в `<worktree>/.cf/<выпуск>/s3.out`.
- Уведомление "exit code 0" у фоновой обёртки с `echo`/`tail` не значит зелёный. Читай `rc=` и `gate.log`.
- Код 75: слоты S3 заняты, прогон не стартовал. Повторяй обёрткой до 6 раз и только на коде 75. На S2 полный прогон не переноси.
- Запусти в фоне и жди уведомления. Не опрашивай файл вывода через `cat` в цикле.

## 3. Тесты передачи с файлами legacy

Полный прогон эти тесты пропускает (`skipped`). Нужны, если менялись передача, импорт YourHelp, сверка или патч legacy. Каталог `legacy-rehearsal-input` в git не входит, поэтому в зеркало S3 сам не попадает. При load S2 выше 16 гоняй на S3 с копией каталога там, иначе на S2:

```bash
cd <worktree> && export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1
heavy ~/www/content-factory/.venv/bin/python -m pytest -q -rs -p no:cacheprovider --basetemp=/var/tmp/<каталог>/rv-legacy tests/test_yourhelp_handoff.py --yourhelp-legacy-input legacy-rehearsal-input
```

Входные файлы: на S2 `/var/tmp/cf-p11-20261223/cutover/legacy-rehearsal-input`, на S3 `/work/cf-legacy-in`. Нужны все пять, включая `intake/push-slots.sh`. На S3 прогон идёт минуту: `~/bin/s3 hq run --project content-factory --kind test --short -- bash -c '... --yourhelp-legacy-input /work/cf-legacy-in'`.

Признак успеха: все passed, skipped нет. Суммы SHA-256 входных файлов тест сверяет сам.

## 4. Ночной крон

- Меняешь `scripts/shadow_yh_*`, миграции или формат сверки: до слияния прогони репетицию на копии `/var/tmp/cfs-shadow`.
- Перед первым запуском нового кода сохрани копию `/var/tmp/cfs-shadow/factory-db/shadow.match.json`: старый код новый формат не читает.
- В шабат не сливай и крон не запускай: скрипт сам выйдет со `skip`.
- Одну команду `cf shadow match` по базе старого импорта не запускай: ложные расхождения крон не сотрёт.
- Сверка покрывает 3 последних закрытых дня по Киеву. День старше пересчитать нельзя.
- После слияния прогони скрипт крона целиком:

```bash
/usr/bin/bash ~/www/content-factory/scripts/shadow_yh_daily.sh /var/tmp/cfs-shadow ~/www/.worktrees/postiz-cf-stand-v2.26.0 >>/var/tmp/cfs-shadow/daily.log 2>&1
tail -24 /var/tmp/cfs-shadow/daily.log
```

- Готово: проверки 5/5, shadow работает, в `shadow.match.json` у закрытых дней `matched=true`, `mismatches` пуст, `streak` не сбился.
- Откат кода после смены формата: верни и сохранённый `shadow.match.json`.
