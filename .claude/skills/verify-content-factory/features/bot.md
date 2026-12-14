# Бот (F2, `src/content_factory/bot`)

Webhook `/cf/tg/{bot_id}` с secret_token, сессии и выбор тенанта, карточки апрува с nonce, outbox, ingress альбомов и голосовых, тексты uk/ru/en. Документы: `docs/bot.md`, `docs/bot-cards.md`, `docs/bot-i18n.md`.

| Изменение | Тесты | Зелёное условие |
| --- | --- | --- |
| Gateway, сессии, шабат-молчание | `test_bot_gateway.py`, `test_bot_review_t21.py` | в окне шабата бот не отправляет, сообщения копятся |
| Карточки апрува | `test_bot_cards.py` | approve, edit, reject, expiry; одно напоминание за 3 ч |
| Outbox и Telegram IO | `test_bot_outbox.py`, `test_bot_telegram_io.py` | без дублей после рестарта |
| Ingress | `test_bot_ingress.py` | `IngressUpdate` до ACK, альбом в одну пачку |
| Тексты | `test_bot_i18n.py` | ключи трёх языков совпадают |

Живой бот не подключён: реального токена и чата у фабрики нет. Покрытие: `run.sh tests`.
