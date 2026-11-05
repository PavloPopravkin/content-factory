-- Platform tenancy (PLAN-PLATFORM section 4). Additive only: every 001/002 row survives unchanged.

-- One Postiz organisation per tenant (section 4 rule 3). A shared organisation would let one tenant's
-- Postiz users and API key reach another tenant's channels.
ALTER TABLE tenant ADD COLUMN postiz_org_id TEXT;
CREATE UNIQUE INDEX tenant_postiz_org ON tenant(postiz_org_id) WHERE postiz_org_id IS NOT NULL;

-- Exactly one publisher owns a channel (section 4 rule 4): a scalar column cannot name two owners.
-- Existing channels were always published by the factory. The owner is runtime state changed only by
-- Store.set_active_publisher; Store.register seeds it on first insert and never overwrites it.
ALTER TABLE channel ADD COLUMN active_publisher TEXT NOT NULL DEFAULT 'factory'
    CHECK(active_publisher IN ('factory','legacy_yourhelp','legacy_autopost'));

CREATE TABLE member (
    id TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL REFERENCES tenant(tenant_slug),
    tg_user_id INTEGER NOT NULL CHECK(tg_user_id > 0),
    role TEXT NOT NULL CHECK(role IN ('contributor','approver','admin','viewer')),
    display_name TEXT NOT NULL CHECK(length(trim(display_name)) > 0),
    language TEXT NOT NULL CHECK(length(language) BETWEEN 2 AND 3 AND language NOT GLOB '*[^a-z]*'),
    created_at TEXT NOT NULL,
    UNIQUE (tenant_slug, id),
    UNIQUE (tenant_slug, tg_user_id)
);

-- Platform-scoped, deliberately without tenant_slug: one bot may serve several tenants. Tenancy is the
-- bot_binding_tenant set below. Only secret NAMES are stored, never token values.
CREATE TABLE bot_binding (
    bot_id TEXT PRIMARY KEY NOT NULL CHECK(length(bot_id) > 0 AND bot_id NOT GLOB '*[^A-Za-z0-9_-]*'),
    token_ref TEXT NOT NULL UNIQUE CHECK(token_ref GLOB '[A-Z_]*' AND token_ref NOT GLOB '*[^A-Z0-9_]*'),
    mode TEXT NOT NULL CHECK(mode IN ('steward','webhook')),
    secret_token_ref TEXT CHECK(secret_token_ref IS NULL
        OR (secret_token_ref GLOB '[A-Z_]*' AND secret_token_ref NOT GLOB '*[^A-Z0-9_]*')),
    -- A webhook bot must verify Telegram's secret header; a steward bot has no webhook of ours.
    CHECK((mode = 'webhook') = (secret_token_ref IS NOT NULL)),
    CHECK(secret_token_ref IS NULL OR secret_token_ref <> token_ref)
);
CREATE TABLE bot_binding_tenant (
    bot_id TEXT NOT NULL REFERENCES bot_binding(bot_id),
    tenant_slug TEXT NOT NULL REFERENCES tenant(tenant_slug),
    PRIMARY KEY (bot_id, tenant_slug)
);

-- Written before Telegram is ACKed, so a redelivered webhook cannot create a second Asset or Slot.
-- Platform-scoped until the batch tenant is chosen: tenant_slug is the only nullable tenant column in
-- the schema, and once set it must be a tenant this bot serves (composite FK; NULL is not checked).
CREATE TABLE ingress_update (
    bot_id TEXT NOT NULL REFERENCES bot_binding(bot_id),
    update_id INTEGER NOT NULL,
    tenant_slug TEXT,
    tg_user_id INTEGER NOT NULL,
    message_id INTEGER,
    media_group_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('media','text','voice','callback')),
    raw_ref TEXT NOT NULL CHECK(length(raw_ref) > 0),
    batch_id TEXT,
    ts TEXT NOT NULL,
    PRIMARY KEY (bot_id, update_id),
    FOREIGN KEY (bot_id, tenant_slug) REFERENCES bot_binding_tenant(bot_id, tenant_slug)
);
CREATE INDEX ingress_batch ON ingress_update(bot_id, media_group_id) WHERE media_group_id IS NOT NULL;

-- Guard reservation of one Postiz mutation. The journal writes `sent` BEFORE the external call.
CREATE TABLE attempt (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL CHECK(length(attempt_id) > 0),
    postiz_post_id TEXT NOT NULL CHECK(length(postiz_post_id) > 0),
    step TEXT NOT NULL CHECK(step IN ('send','comment','finalize')),
    state TEXT NOT NULL CHECK(state IN ('reserved','sent','unknown','denied','done')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (postiz_post_id, step, attempt_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);
-- A post step may have at most one attempt that began or finished an external effect (sent, unknown,
-- done). Extra `reserved` or `denied` rows are harmless, but moving a second attempt to `sent` is
-- rejected by the database while the first is still sent/unknown/done: "published or unknown is never
-- admitted again" (PLAN section 7.5 item 3a) is a constraint here, not a convention of the caller.
-- Only an attempt PROVEN to have had no effect may be moved to `denied`, which frees the step.
CREATE UNIQUE INDEX attempt_single_effect ON attempt(postiz_post_id, step) WHERE state IN ('sent','unknown','done');
