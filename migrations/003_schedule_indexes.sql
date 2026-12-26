-- Seek past the entire cursor, including slots scheduled for the same instant.
DROP INDEX slot_due;
CREATE INDEX slot_due ON slot(tenant_slug, at, id);

-- The time window and the earlier-attempt exclusion need different leading keys.
CREATE INDEX delivery_window ON delivery(tenant_slug, created_at, slot_id);
CREATE INDEX delivery_slot_time ON delivery(tenant_slug, slot_id, created_at);
