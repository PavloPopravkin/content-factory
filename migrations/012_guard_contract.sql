-- Guard contract v2 (docs/guard-contract.md, DECISIONS 2026-12-14): reserve / step / report.
-- Dev databases only so far; nothing of 001-011 loses a row. The one-phase journal of migration 005 (`attempt`,
-- `attempt_op`) stays readable as history and is no longer written by the policy API: its single-effect index
-- forbids the continuation of a phase (an Instagram carousel finalizes twice), which the new protocol needs.

-- 1. guard_event also records calls that have no post: the Telegram connect flow (`connect`), a provider method
--    the guard has no class for (`unclassified`), and a step of an attempt nobody knows (`unknown`). Same eleven
--    columns in the same order, so readers and positional inserts keep working; only the step CHECK widens.
CREATE TABLE guard_event_v2 (
    id TEXT PRIMARY KEY NOT NULL,
    ts TEXT NOT NULL,
    tenant_slug TEXT REFERENCES tenant(tenant_slug),
    postiz_org_id TEXT NOT NULL,
    postiz_post_id TEXT NOT NULL,
    slot_id TEXT,
    path TEXT NOT NULL CHECK(path IN ('ui','api','mcp','agent','unknown')),
    step TEXT NOT NULL CHECK(step IN ('send','comment','finalize','connect','unclassified','unknown')),
    attempt_id TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK(verdict IN ('allow','deny')),
    reasons TEXT NOT NULL CHECK(json_valid(reasons)),
    FOREIGN KEY (tenant_slug, slot_id) REFERENCES slot(tenant_slug, id)
);
INSERT INTO guard_event_v2 SELECT id,ts,tenant_slug,postiz_org_id,postiz_post_id,slot_id,path,step,attempt_id,verdict,reasons
    FROM guard_event;
DROP TABLE guard_event;
ALTER TABLE guard_event_v2 RENAME TO guard_event;
CREATE INDEX guard_event_recent ON guard_event(tenant_slug, ts);

-- 2. A reservation must name the slot x channel its post is linked to: the FK below targets all four columns.
CREATE UNIQUE INDEX postiz_post_identity ON postiz_post(postiz_post_id, tenant_slug, slot_id, channel_id);

-- 3. One reservation of one phase of one post (`phase: reserve`). The factory issues attempt_id. While a row is
--    `in_flight` and not superseded it holds the fence of (post, step): the partial unique index makes a second live
--    reservation impossible, whatever the code does. A lease that ran out is settled first (state none or unknown).
--    `state` is what the report proved (docs/guard-contract.md "Attempt states"); `in_flight` with a lease in the past
--    reads as none/unknown until it is settled. `lease_until` is the reservation's lease, then the silence deadline
--    after the last allowed step. `integration_id` is the Postiz integration the reservation was made for: a
--    finalize must name the one of its send. `superseded_by` names a reservation of the SAME tenant, post and step.
CREATE TABLE guard_attempt (
    tenant_slug TEXT NOT NULL,
    attempt_id TEXT PRIMARY KEY NOT NULL CHECK(length(attempt_id) > 0),
    postiz_post_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    step TEXT NOT NULL CHECK(step IN ('send','finalize')),
    method TEXT NOT NULL CHECK(length(method) > 0),
    path TEXT NOT NULL CHECK(path IN ('ui','api','mcp','agent','unknown')),
    integration_id TEXT,
    slot_version INTEGER NOT NULL CHECK(slot_version >= 1),
    approved_hash TEXT,
    content_hash TEXT,
    temporal TEXT CHECK(temporal IS NULL OR json_valid(temporal)),
    created_at TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    superseded_by TEXT,
    state TEXT NOT NULL CHECK(state IN ('in_flight','none','unknown','partial','published','failed')),
    continuation TEXT CHECK(continuation IN ('pending','ready')),
    report TEXT CHECK(report IS NULL OR json_valid(report)),
    report_sha256 TEXT,
    reported_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_slug, attempt_id),
    UNIQUE (tenant_slug, postiz_post_id, step, attempt_id),  -- target of superseded_by
    CHECK ((report IS NULL) = (reported_at IS NULL) AND (report IS NULL) = (report_sha256 IS NULL)),
    CHECK (superseded_by IS NULL OR superseded_by != attempt_id),
    FOREIGN KEY (postiz_post_id, tenant_slug, slot_id, channel_id)
        REFERENCES postiz_post(postiz_post_id, tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, slot_id, channel_id) REFERENCES slot_channel(tenant_slug, slot_id, channel_id),
    FOREIGN KEY (tenant_slug, postiz_post_id, step, superseded_by)
        REFERENCES guard_attempt(tenant_slug, postiz_post_id, step, attempt_id)
);
CREATE UNIQUE INDEX guard_attempt_fence ON guard_attempt(postiz_post_id, step)
    WHERE state = 'in_flight' AND superseded_by IS NULL;
CREATE INDEX guard_attempt_post ON guard_attempt(postiz_post_id);

CREATE TRIGGER guard_attempt_identity_immutable
BEFORE UPDATE OF tenant_slug, attempt_id, postiz_post_id, slot_id, channel_id, step, method, path, integration_id,
    slot_version, approved_hash, content_hash, temporal, created_at ON guard_attempt
BEGIN SELECT RAISE(ABORT, 'guard_attempt identity is immutable'); END;

-- in_flight -> anything; unknown -> what a late report proves; a `none` the lease settled (no report yet) -> unknown
-- when the late report shows an effect; partial/published/failed and a reported none are final.
CREATE TRIGGER guard_attempt_state_moves_forward
BEFORE UPDATE OF state ON guard_attempt
WHEN NOT (OLD.state = NEW.state OR OLD.state = 'in_flight'
    OR (OLD.state = 'unknown' AND NEW.state IN ('none','partial','published','failed'))
    OR (OLD.state = 'none' AND NEW.state = 'unknown' AND OLD.reported_at IS NULL))
BEGIN SELECT RAISE(ABORT, 'illegal guard_attempt state transition'); END;

-- The first report wins; it is never rewritten.
CREATE TRIGGER guard_attempt_report_once
BEFORE UPDATE OF report, report_sha256, reported_at ON guard_attempt
WHEN OLD.report IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'guard_attempt report is written once'); END;

CREATE TRIGGER guard_attempt_superseded_once
BEFORE UPDATE OF superseded_by ON guard_attempt
WHEN OLD.superseded_by IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'guard_attempt superseded_by is written once'); END;

CREATE TRIGGER guard_attempt_is_append_only
BEFORE DELETE ON guard_attempt
BEGIN SELECT RAISE(ABORT, 'guard_attempt journal is append-only'); END;

-- 4. Every step of an attempt. `allow`/`deny` rows are written by `phase: step` in the same transaction as the
--    answer, BEFORE the guard sends the request; `local` rows are steps the guard refused itself without asking,
--    learned from the report. The outcome and the platform ids come from the report, once.
CREATE TABLE guard_step (
    tenant_slug TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK(seq >= 1),
    method TEXT NOT NULL,
    host TEXT NOT NULL,
    path TEXT NOT NULL,
    prev_outcome TEXT CHECK(prev_outcome IN ('ok','throttled','rejected','ambiguous','denied','pending')),
    verdict TEXT NOT NULL CHECK(verdict IN ('allow','deny','local')),
    reasons TEXT NOT NULL CHECK(json_valid(reasons)),
    asked_at TEXT,
    outcome TEXT CHECK(outcome IN ('ok','throttled','rejected','ambiguous','denied')),
    status INTEGER,
    ids TEXT CHECK(ids IS NULL OR json_valid(ids)),
    reported_at TEXT,
    PRIMARY KEY (attempt_id, seq),
    CHECK ((verdict = 'local') = (asked_at IS NULL)),
    FOREIGN KEY (tenant_slug, attempt_id) REFERENCES guard_attempt(tenant_slug, attempt_id)
);

CREATE TRIGGER guard_step_verdict_immutable
BEFORE UPDATE OF tenant_slug, attempt_id, seq, method, host, path, prev_outcome, verdict, reasons, asked_at ON guard_step
BEGIN SELECT RAISE(ABORT, 'guard_step verdict is immutable'); END;

CREATE TRIGGER guard_step_outcome_once
BEFORE UPDATE OF outcome, status, ids, reported_at ON guard_step
WHEN OLD.reported_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'guard_step outcome is written once'); END;

CREATE TRIGGER guard_step_is_append_only
BEFORE DELETE ON guard_step
BEGIN SELECT RAISE(ABORT, 'guard_step journal is append-only'); END;
