ALTER TABLE postiz_mirror_work ADD COLUMN write_failures INTEGER NOT NULL DEFAULT 0 CHECK(write_failures >= 0);
ALTER TABLE postiz_draft ADD COLUMN fence_deferred_logged INTEGER NOT NULL DEFAULT 0 CHECK(fence_deferred_logged IN (0,1));
