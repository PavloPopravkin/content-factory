-- Approval cards in the bot (PLAN-PLATFORM 5, 5.1, T2.2). One row per card sent to one approver.
-- The nonce itself lives in approval_nonce (004): it is bound to the slot version and content hash and is
-- spent by Store.approve. This table keeps what the nonce cannot: where the card is, how the conversation with
-- the approver ended, and the one-shot flags of the reminder and the expiry notice. Each flag is set BEFORE the
-- Telegram call, so a crash can lose a message but never repeat one.
CREATE TABLE approval_card (
    card_id TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_version INTEGER NOT NULL CHECK(slot_version >= 1),
    content_hash TEXT NOT NULL,
    nonce TEXT NOT NULL UNIQUE,
    -- A card belongs to a bot that serves the tenant (composite FK; PLAN section 4 BotBinding).
    bot_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    recipient_tg_user_id INTEGER NOT NULL CHECK(recipient_tg_user_id > 0),
    language TEXT NOT NULL CHECK(length(language) BETWEEN 2 AND 3 AND language NOT GLOB '*[^a-z]*'),
    -- pending: row written, Telegram not yet confirmed. open: buttons live. awaiting: the approver pressed
    -- edit/replace/move and the bot waits for the text. approved/rejected/requested/superseded/expired/send_failed
    -- are final (trigger below). requested = the text went to the curator, a new version will get a new card.
    state TEXT NOT NULL CHECK(state IN ('pending','open','awaiting','approved','rejected','requested',
                                        'superseded','expired','send_failed')),
    pending_action TEXT CHECK(pending_action IN ('edit','replace','move')),
    -- What the approver asked the curator for; set exactly when state = 'requested'.
    requested_action TEXT CHECK(requested_action IN ('edit','replace','move')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    preview_message_ids TEXT NOT NULL DEFAULT '[]',
    card_message_id INTEGER,
    reminder_claimed_at TEXT,
    expiry_notice_claimed_at TEXT,
    resolved_at TEXT,
    resolved_by TEXT,
    instruction TEXT,
    attachments TEXT NOT NULL DEFAULT '[]',
    curator_submitted_at TEXT,
    UNIQUE (tenant_slug, card_id),
    FOREIGN KEY (tenant_slug, nonce) REFERENCES approval_nonce(tenant_slug, nonce),
    FOREIGN KEY (tenant_slug, slot_id) REFERENCES slot(tenant_slug, id),
    FOREIGN KEY (bot_id, tenant_slug) REFERENCES bot_binding_tenant(bot_id, tenant_slug),
    CHECK((state = 'awaiting') = (pending_action IS NOT NULL)),
    CHECK((state = 'requested') = (requested_action IS NOT NULL)),
    CHECK(requested_action IS NULL OR instruction IS NOT NULL OR attachments <> '[]')
);
CREATE INDEX approval_card_by_slot ON approval_card(tenant_slug, slot_id, state);
CREATE INDEX approval_card_by_chat ON approval_card(bot_id, chat_id, recipient_tg_user_id) WHERE state = 'awaiting';

-- A finished card never moves again: the second press of a button must find the same card in the same state.
CREATE TRIGGER approval_card_final_is_final
BEFORE UPDATE OF state ON approval_card
WHEN OLD.state IN ('approved','rejected','requested','superseded','expired','send_failed') AND NEW.state <> OLD.state
BEGIN SELECT RAISE(ABORT, 'a finished approval card cannot change state'); END;

CREATE TRIGGER approval_card_identity_immutable
BEFORE UPDATE OF tenant_slug, slot_id, slot_version, content_hash, nonce, bot_id, chat_id, recipient_tg_user_id,
                 expires_at ON approval_card
BEGIN SELECT RAISE(ABORT, 'approval card identity is immutable'); END;

CREATE TRIGGER approval_card_is_append_only
BEFORE DELETE ON approval_card
BEGIN SELECT RAISE(ABORT, 'approval cards are a journal and cannot be deleted'); END;
