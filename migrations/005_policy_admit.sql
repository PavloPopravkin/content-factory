-- Policy admit API (PLAN-PLATFORM 7.5, task T1.5). Additive only: nothing from 001-004 changes.

-- Which Postiz post is which slot x channel of which tenant (7.5 item 3: an unknown post is denied).
-- The factory writes the row BEFORE the Postiz workflow can start, so a post that is not here did not
-- come through the factory (UI, Public API, MCP, agent) and admit refuses it. One Postiz post per
-- slot x channel, exactly like the delivery fence. postiz_post_id is unique across the platform:
-- a Postiz id belongs to one organisation, hence to one tenant.
CREATE TABLE postiz_post (
    postiz_post_id TEXT PRIMARY KEY NOT NULL CHECK(length(postiz_post_id) > 0),
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_slug, slot_id, channel_id),
    UNIQUE (postiz_post_id, tenant_slug),  -- target of the tenant-carrying FK of postiz_post_media
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);

-- The upload of each approved asset: position i of the slot's media is the Postiz path media_path.
-- admit compares the paths the guard is about to send with this list (7.5 item 4).
-- Both foreign keys carry tenant_slug: the media row belongs to the tenant of its post AND of its asset.
CREATE TABLE postiz_post_media (
    postiz_post_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    tenant_slug TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    media_path TEXT NOT NULL CHECK(length(media_path) > 0),
    PRIMARY KEY (postiz_post_id, position),
    FOREIGN KEY (postiz_post_id, tenant_slug) REFERENCES postiz_post(postiz_post_id, tenant_slug),
    FOREIGN KEY (tenant_slug, asset_id) REFERENCES asset(tenant_slug, id)
);

-- Every verdict of an authenticated guard call (PLAN section 4 GuardEvent): the data behind
-- /factory/journal and the "guard denials in 24 h" health number. tenant_slug is NULL only when the
-- organisation itself is unknown; once set it must be a registered tenant. Calls with a bad signature
-- are not written here: nothing in them is trusted, they go to the process log.
CREATE TABLE guard_event (
    id TEXT PRIMARY KEY NOT NULL,
    ts TEXT NOT NULL,
    tenant_slug TEXT REFERENCES tenant(tenant_slug),
    postiz_org_id TEXT NOT NULL,
    postiz_post_id TEXT NOT NULL,
    slot_id TEXT,
    path TEXT NOT NULL CHECK(path IN ('ui','api','mcp','agent','unknown')),
    step TEXT NOT NULL CHECK(step IN ('send','comment','finalize')),
    attempt_id TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK(verdict IN ('allow','deny')),
    reasons TEXT NOT NULL CHECK(json_valid(reasons)),
    FOREIGN KEY (tenant_slug, slot_id) REFERENCES slot(tenant_slug, id)
);
CREATE INDEX guard_event_recent ON guard_event(tenant_slug, ts);

-- Nonces of signed guard calls seen inside the freshness window. Platform-scoped on purpose: the
-- signature is checked before anything in the body (so before any tenant) is read.
CREATE TABLE policy_nonce (
    nonce TEXT PRIMARY KEY NOT NULL,
    seen_at TEXT NOT NULL
);
CREATE INDEX policy_nonce_seen ON policy_nonce(seen_at);

-- One row per external mutation that admit allowed inside an attempt (PLAN 7.5 items 2a, 3a). op_id names ONE
-- HTTP/SDK mutation and is reused by any retry of it, so a second admit of the same op_id is a repeat of a
-- mutation that may already have happened: admit refuses it ("op_repeated"). Without this the factory cannot tell
-- the next item of an album from a blind retry of the one that just went out. Append-only, like `attempt`.
CREATE TABLE attempt_op (
    tenant_slug TEXT NOT NULL,
    postiz_post_id TEXT NOT NULL CHECK(length(postiz_post_id) > 0),
    step TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    op_id TEXT NOT NULL CHECK(length(op_id) > 0),
    ts TEXT NOT NULL,
    PRIMARY KEY (postiz_post_id, step, attempt_id, op_id),
    FOREIGN KEY (postiz_post_id, step, attempt_id) REFERENCES attempt(postiz_post_id, step, attempt_id)
);

CREATE TRIGGER attempt_op_same_tenant
BEFORE INSERT ON attempt_op
WHEN NOT EXISTS (SELECT 1 FROM attempt a WHERE a.postiz_post_id = NEW.postiz_post_id AND a.step = NEW.step
                 AND a.attempt_id = NEW.attempt_id AND a.tenant_slug = NEW.tenant_slug)
BEGIN SELECT RAISE(ABORT, 'attempt_op tenant differs from its attempt'); END;

CREATE TRIGGER attempt_op_is_append_only_update
BEFORE UPDATE ON attempt_op
BEGIN SELECT RAISE(ABORT, 'attempt_op journal is append-only'); END;

CREATE TRIGGER attempt_op_is_append_only_delete
BEFORE DELETE ON attempt_op
BEGIN SELECT RAISE(ABORT, 'attempt_op journal is append-only'); END;
