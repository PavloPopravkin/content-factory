-- Keep an exclusion even when the legacy plan row has yet to reach the shared SQLite plan.
ALTER TABLE publisher_handoff_excluded RENAME TO publisher_handoff_excluded_imported;
CREATE TABLE publisher_handoff_excluded (
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    PRIMARY KEY (tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, channel_id) REFERENCES channel(tenant_slug, id)
);
INSERT INTO publisher_handoff_excluded SELECT * FROM publisher_handoff_excluded_imported;
DROP TABLE publisher_handoff_excluded_imported;
