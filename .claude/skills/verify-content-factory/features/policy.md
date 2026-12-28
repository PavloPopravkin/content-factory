# Политика и публикация (F1, publishers)

Ядро: `planner.py`, `scheduler.py`, `storage.py` (апрув v2, хеш, nonce, delivery fence), `shabbat.py`, `facts.py`, `api/policy.py` (`/policy/admit` с подписью), `publishers/` (postiz, telegram, meta, bridge_legacy). Правила: MANIFEST "Публикации: что и когда".

| Изменение | Тесты (`run.sh tests` гоняет все) | Зелёное условие |
| --- | --- | --- |
| Шабат | `test_shabbat_vectors.py`, `test_automation_inventory.py` | 52 недели × места тенантов; окно fail-closed |
| Апрув, хеш, nonce | `test_storage.py`, `test_review_round2.py` | правка после апрува даёт deny с `hash mismatch` |
| `/policy/admit` | `test_policy_api.py` | неизвестный пост deny; ответ подписан |
| Журнал guard и автоматика | `test_guard_contract.py`, `test_policy_automation.py`, [сквозная проверка](../../../../docs/policy-api.md#сквозная-проверка-контракта) | Клиент Postiz получает решение по HTTP. Отчёт сохраняет ID. Шабат закрывает публикацию, агент и письма. |
| Шлюз Postiz и его скрипты | `test_postiz_gate_service.py`, `test_postiz_gate_scripts.py`; на S2 `ops/postiz-gate/check-gate.sh <gate.env> open --kill` | `GATE OK`; без квитанции связанного восстановления `before-caddy.sh` отказывает |
| Сверка YourHelp после передачи | `test_shadow_match.py`, `test_shadow_factory_posts.py`, `test_shadow_daily.py` | пост фабрики засчитан по её квитанции, потерянный остаётся расхождением |
| Доставка, повтор, unknown | `test_scheduler.py`, `test_outbound_choke_point.py`, `test_postiz.py`, `test_telegram.py`, `test_meta.py` | потерянный ответ = unknown без повтора; внешний ID пишется по мере отправки |
| Мост в legacy autopost | `test_bridge_legacy.py` | на S2 дополнительно `test_real_engine_contract` (грузит настоящий `server-root/scripts/autopost/engine.py` только на чтение). 14.12.2026 красный: движок перешёл на апрув v2, мост нет (NEXT п.2) |
| Факты commerce | `test_facts.py`, `test_curator_compose.py` | утверждение только из FactClaim |

Покрытие: `run.sh tests`. Живая публикация не покрыта до стенда T4.7 ([stand-e2e](stand-e2e.md)).
