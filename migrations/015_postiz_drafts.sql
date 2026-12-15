-- Showcase state is independent of the delivery fence and approval.
CREATE TABLE postiz_draft (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    -- NULL post_id fences a draft creation whose response has not been recorded.
    post_id TEXT,
    publish_date TEXT NOT NULL,
    -- Postiz may have moved the draft here even if the update reply was lost.
    pending_date TEXT,
    fingerprint TEXT,
    slot_hash TEXT,
    PRIMARY KEY (tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);
