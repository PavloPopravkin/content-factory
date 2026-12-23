-- A channel changes owner and receives its next slot in the same writer transaction.
CREATE TABLE publisher_handoff (
    tenant_slug TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    next_slot_id TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    PRIMARY KEY (tenant_slug, channel_id),
    FOREIGN KEY (tenant_slug, next_slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);

-- A slot held at a handoff stays held even if its scheduled time is subsequently edited.
CREATE TABLE publisher_handoff_excluded (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    PRIMARY KEY (tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id)
);
