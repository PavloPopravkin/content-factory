-- Approval hash v2 (PLAN-PLATFORM 4 п.1-2, 7.2; changelog C04, H08): approvals now carry the actor, the channel
-- they came through and a one-time nonce. Hashes of 001/002 covered a different payload and can never match v2.
-- Number 003 is reserved for the platform schema (T1.2); this file does not depend on it.
INSERT INTO event_log(id,tenant_slug,slot_id,delivery_id,at,event,details)
    SELECT lower(hex(randomblob(16))),tenant_slug,id,NULL,strftime('%Y-%m-%dT%H:%M:%S+00:00','now'),
           'approval_reset','{"reason":"approval hash v2"}'
    FROM slot WHERE approved_version IS NOT NULL;
UPDATE slot SET approved_version=NULL,approved_hash=NULL;

-- Who may approve for a tenant. Interim registry until Member(role=approver) lands; is_approver() is the only reader.
CREATE TABLE approver (
    tenant_slug TEXT NOT NULL REFERENCES tenant(tenant_slug),
    actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 128),
    added_at TEXT NOT NULL,
    PRIMARY KEY (tenant_slug, actor)
);

-- A card/challenge bound to one slot version and one content hash. Consumed at most once.
CREATE TABLE approval_nonce (
    nonce TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_version INTEGER NOT NULL CHECK(slot_version >= 1),
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    UNIQUE (tenant_slug, nonce),
    FOREIGN KEY (tenant_slug, slot_id) REFERENCES slot(tenant_slug, id)
);

-- Append-only journal of approvals. The effective approval is slot.approved_version/approved_hash;
-- an import row is history and never grants the right to publish.
CREATE TABLE approval (
    id TEXT PRIMARY KEY NOT NULL,
    tenant_slug TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    slot_version INTEGER NOT NULL CHECK(slot_version >= 1),
    content_hash TEXT NOT NULL,
    actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 128),
    via TEXT NOT NULL CHECK(via IN ('bot','admin','grant','cli','import')),
    nonce TEXT UNIQUE,
    ts TEXT NOT NULL,
    CHECK((via='import') = (nonce IS NULL)),
    FOREIGN KEY (tenant_slug, slot_id) REFERENCES slot(tenant_slug, id),
    FOREIGN KEY (tenant_slug, nonce) REFERENCES approval_nonce(tenant_slug, nonce)
);
CREATE INDEX approval_by_slot ON approval(tenant_slug, slot_id, ts);
