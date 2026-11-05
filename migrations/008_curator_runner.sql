-- Curator runner queue (PLAN-PLATFORM 11 T3.8, 7.1). Additive only.
--
-- One row per batch of raw material handed to the curator. (tenant_slug, batch_key) is the idempotency key: the
-- bot (or an operator) can enqueue the same batch any number of times and gets the same job. Slot ids made from
-- the job are derived from that key, so a re-run can never produce a second copy of a slot.
--
--   queued   waiting; claimable once not_before has passed. May already hold `output` (resume materialisation).
--   running  a worker holds a lease. Every write of the worker is fenced by lease_token (compare-and-swap).
--   done     slots made (or rejected with a reason) and recorded in `result`. Final.
--   failed   max_attempts spent. Final; the batch_key stays taken, use a new key for a fresh try.
CREATE TABLE curator_job (
    id TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL REFERENCES tenant(tenant_slug),
    batch_key TEXT NOT NULL CHECK(length(batch_key) BETWEEN 1 AND 200),
    input TEXT NOT NULL CHECK(json_valid(input)),
    input_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','done','failed')),
    not_before TEXT,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TEXT,
    heartbeat_at TEXT,
    -- Failures spent out of max_attempts: a crash, a timeout, a nonzero exit, an output that breaks the contract.
    -- A stop at the Shabbat boundary is NOT a failure.
    failures INTEGER NOT NULL DEFAULT 0 CHECK(failures >= 0),
    -- Contract-valid curator output, stored BEFORE any slot is made. A recovered job continues from it and never
    -- asks the curator again, so a crash during materialisation cannot yield a second, different set of slots.
    output TEXT CHECK(output IS NULL OR json_valid(output)),
    result TEXT CHECK(result IS NULL OR json_valid(result)),
    error TEXT,
    enqueued_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (tenant_slug, id),
    UNIQUE (tenant_slug, batch_key),
    CHECK((state = 'running') = (lease_token IS NOT NULL AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)),
    CHECK((state IN ('done','failed')) = (finished_at IS NOT NULL)),
    CHECK(state <> 'done' OR (output IS NOT NULL AND result IS NOT NULL))
);
CREATE INDEX curator_job_queue ON curator_job(tenant_slug, state, enqueued_at);

-- Journal of curator runs, written BEFORE the subprocess starts (it costs LLM budget). Per-tenant quota counts
-- these rows, so a run that was killed still counts against the day. outcome NULL = in flight.
CREATE TABLE curator_run (
    id TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL,
    job_id TEXT NOT NULL,
    run_no INTEGER NOT NULL CHECK(run_no >= 1),
    worker TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    outcome TEXT CHECK(outcome IS NULL OR outcome IN
        ('ok','failed','timeout','invalid','shabbat','lease_expired','lease_lost')),
    detail TEXT,
    UNIQUE (job_id, run_no),
    CHECK((outcome IS NULL) = (ended_at IS NULL)),
    FOREIGN KEY (tenant_slug, job_id) REFERENCES curator_job(tenant_slug, id)
);
CREATE INDEX curator_run_day ON curator_run(tenant_slug, started_at);
