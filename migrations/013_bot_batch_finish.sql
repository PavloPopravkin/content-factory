-- Keep a finish command that arrived before the sender selected a tenant.
ALTER TABLE bot_batch ADD COLUMN finish_requested INTEGER NOT NULL DEFAULT 0
    CHECK(finish_requested IN (0,1));
