# Библиотека и куратор (F3)

`library/` (импорт манифеста, derivatives, history), `media/qa.py`, `curator/` (контракт v2, compose, dry run, раннер с lease, тюрьма bwrap). Документы: `docs/library.md`, `docs/derivatives.md`, `docs/curator.md`, `docs/curator-runner.md`, `docs/media-qa.md`.

| Изменение | Тесты | Зелёное условие |
| --- | --- | --- |
| Импорт и история | `test_library.py` | sha256 без копирования; куратор не берёт опубликованные кадры |
| Derivatives | `test_derivatives.py`; на S2 через `heavy` настоящие оригиналы WWG из `~/media/wwg/icloud-20261104` (`CF_WWG_ORIGINALS`, SKILL.md) | h264, yuv420p, SAR 1:1, 1080×1920 для рилса; оригинал не меняется |
| Медиа QA | `test_media_qa.py` | сомнительное сырьё уходит в карантин |
| Куратор | `test_curator_compose.py`, `test_curator_dry_run.py`, `test_curator_runner.py` | без `sandbox: bwrap` отказ; убитый прогон восстанавливается; в шабат стоп |

Покрытие: `run.sh tests`, плюс точечный прогон на S2 для derivatives.
