-- A channel inside a slot may have its own text and its own media list. No row here means the slot's shared content.
-- Companion tables, not columns of slot_channel: code shipped before this migration inserts slot_channel rows by
-- position (VALUES(?,?,?)) and must keep working against this schema after a code rollback.
CREATE TABLE slot_channel_content (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    caption TEXT,                                -- NULL: the shared caption; '' is an explicit "no text"
    own_media INTEGER NOT NULL DEFAULT 0 CHECK (own_media IN (0, 1)),  -- 1: slot_channel_asset is the whole list
    PRIMARY KEY (tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id),
    CHECK (caption IS NOT NULL OR own_media = 1)
);
CREATE TABLE slot_channel_asset (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (tenant_slug, slot_id, channel_id, asset_id),
    UNIQUE (tenant_slug, slot_id, channel_id, position),
    FOREIGN KEY (tenant_slug, slot_id, channel_id)
        REFERENCES slot_channel_content(tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, asset_id) REFERENCES asset(tenant_slug, id)
);
