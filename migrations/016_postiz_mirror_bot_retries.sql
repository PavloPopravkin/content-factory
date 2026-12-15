CREATE TABLE postiz_mirror_work (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    next_attempt_at TEXT,
    slot_hash TEXT,
    upload_scope TEXT,
    uploads TEXT CHECK(uploads IS NULL OR json_valid(uploads)),
    PRIMARY KEY (tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);

ALTER TABLE bot_batch ADD COLUMN curator_attempt INTEGER NOT NULL DEFAULT 0 CHECK(curator_attempt >= 0);
ALTER TABLE bot_batch ADD COLUMN curator_outcome TEXT CHECK(curator_outcome IN ('done','failed','skipped'));
