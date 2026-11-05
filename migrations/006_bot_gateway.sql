-- Telegram bot gateway state (PLAN-PLATFORM section 5, T2.1 + T2.7). Additive only: 003 tables keep their rows.
-- Timestamps written here are fixed-width UTC text (bot/dbutil.py: stamp), so SQL may compare them as text.

-- Processing marker of the second phase. Phase one (ACK) only inserts the row; phase two (sessions, batches,
-- replies) runs after and may be redone after a crash: processed_at is the only thing that says it is finished.
ALTER TABLE ingress_update ADD COLUMN processed_at TEXT;
ALTER TABLE ingress_update ADD COLUMN process_error TEXT;
-- Permanent media failure (too large for the hosted Bot API, file gone). Transient failures leave it NULL.
ALTER TABLE ingress_update ADD COLUMN media_error TEXT;
-- The Asset made from this update's file. Its id is derived from (bot_id, update_id), so this column is a shortcut for
-- the download queue, not the authority: an Asset that exists without the link is linked, never made twice.
ALTER TABLE ingress_update ADD COLUMN asset_id TEXT;

-- The update exactly as Telegram sent it. raw_ref of ingress_update points here: 'ingress_raw:<bot>:<update_id>'.
CREATE TABLE ingress_raw (
    bot_id TEXT NOT NULL,
    update_id INTEGER NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)),
    PRIMARY KEY (bot_id, update_id),
    FOREIGN KEY (bot_id, update_id) REFERENCES ingress_update(bot_id, update_id)
);

-- One batch of files of one person. The tenant is NULL while the person still chooses (state 'choosing'); from
-- then on every ingress_update of the batch carries the same tenant. A batch is closed by silence, not by a command.
CREATE TABLE bot_batch (
    batch_id TEXT PRIMARY KEY NOT NULL,
    bot_id TEXT NOT NULL REFERENCES bot_binding(bot_id),
    tg_user_id INTEGER NOT NULL,
    tenant_slug TEXT,
    member_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('choosing','collecting','ready','abandoned')),
    opened_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    closed_at TEXT,
    -- Set by the curator when it takes the batch. A claimed batch is never reopened by a late album part.
    claimed_at TEXT,
    -- How many items of each kind the person has already been told about (acks are cumulative).
    acked_media INTEGER NOT NULL DEFAULT 0,
    acked_text INTEGER NOT NULL DEFAULT 0,
    acked_voice INTEGER NOT NULL DEFAULT 0,
    CHECK((tenant_slug IS NULL) = (member_id IS NULL)),
    CHECK(state <> 'choosing' OR tenant_slug IS NULL),
    CHECK(state NOT IN ('collecting','ready') OR tenant_slug IS NOT NULL),
    FOREIGN KEY (bot_id, tenant_slug) REFERENCES bot_binding_tenant(bot_id, tenant_slug),
    FOREIGN KEY (tenant_slug, member_id) REFERENCES member(tenant_slug, id)
);
CREATE INDEX bot_batch_open ON bot_batch(bot_id, state, expires_at);
CREATE INDEX ingress_by_batch ON ingress_update(bot_id, batch_id) WHERE batch_id IS NOT NULL;

-- Key (bot_id, tg_user_id) as in PLAN section 5. batch_id points at the batch that takes this person's next item.
CREATE TABLE bot_session (
    bot_id TEXT NOT NULL REFERENCES bot_binding(bot_id),
    tg_user_id INTEGER NOT NULL,
    tg_chat_id INTEGER NOT NULL,
    batch_id TEXT REFERENCES bot_batch(batch_id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, tg_user_id)
);

-- Tenant-choice buttons. One row per button, each with its own nonce; pressing any of them consumes the whole
-- card (every open choice of the batch), so a repeated press does nothing.
CREATE TABLE bot_choice (
    nonce TEXT PRIMARY KEY NOT NULL CHECK(length(nonce) BETWEEN 8 AND 48),
    bot_id TEXT NOT NULL,
    tg_user_id INTEGER NOT NULL,
    batch_id TEXT NOT NULL REFERENCES bot_batch(batch_id),
    tenant_slug TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    FOREIGN KEY (bot_id, tenant_slug) REFERENCES bot_binding_tenant(bot_id, tenant_slug)
);
CREATE INDEX bot_choice_by_batch ON bot_choice(batch_id);

-- The only queue through which anything is said to a person (PLAN 7.1; docs/automation-inventory.md CF-6, I1).
-- States: queued (never tried), held (the Shabbat window closed it, not_before is its end), sending (written BEFORE
-- the Telegram call), sent, failed (Telegram refused: no effect), unknown (outcome not known: never resent blindly),
-- expired (its meaning passed while it waited: never sent).
CREATE TABLE bot_outbox (
    id TEXT PRIMARY KEY NOT NULL,
    bot_id TEXT NOT NULL REFERENCES bot_binding(bot_id),
    chat_id INTEGER NOT NULL,
    dedupe_key TEXT NOT NULL CHECK(length(dedupe_key) > 0),
    kind TEXT NOT NULL CHECK(kind IN ('reply','summary','alert','card','callback_answer')),
    text TEXT NOT NULL,
    buttons TEXT CHECK(buttons IS NULL OR json_valid(buttons)),
    callback_query_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('queued','held','sending','sent','failed','unknown','expired')),
    not_before TEXT,
    expires_at TEXT,
    -- journal of what Telegram returned: the (chat_id, message_id) pair is the only handle to edit or delete a message
    tg_message_id INTEGER,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((kind = 'callback_answer') = (callback_query_id IS NOT NULL)),
    UNIQUE (bot_id, dedupe_key)
);
CREATE INDEX bot_outbox_due ON bot_outbox(state) WHERE state IN ('queued','held');
