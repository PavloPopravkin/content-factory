-- Health watchdog (PLAN-PLATFORM 7.5 item 6, F5 T5.3). Additive only.

-- Heartbeat of the publish tick, one row per tenant and service, written by scheduler.tick itself under the tick lock.
-- `started_at` is set when a tick takes the lock and `finished_at` is cleared; `finished_at` is set when it ends.
-- A row with finished_at NULL is a tick still running, or one whose process died. The watchdog reads these rows
-- read-only: "the factory is silent" means no tick has started or ended for longer than the limit.
-- `error` is the exception class name of a tick that raised, never its message (messages can carry URLs).
CREATE TABLE service_beat (
    tenant_slug TEXT NOT NULL REFERENCES tenant(tenant_slug),
    service TEXT NOT NULL CHECK(length(service) > 0),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    PRIMARY KEY (tenant_slug, service)
);

-- State of the watchdog itself (health.py): per-check incident state and the guard-denial cursor. Platform-scoped
-- on purpose, like policy_nonce: it describes the platform, not a tenant. The watchdog keeps this table in its OWN
-- database file (CF_HEALTH_DB), never in the factory database it watches, so a broken factory database cannot also
-- silence the alert about it; the table exists in both files because both are built from the same migrations.
CREATE TABLE health_state (
    key TEXT PRIMARY KEY NOT NULL CHECK(length(key) > 0),
    value TEXT NOT NULL CHECK(json_valid(value)),
    updated_at TEXT NOT NULL
);
