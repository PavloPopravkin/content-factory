ALTER TABLE ingress_update ADD COLUMN voice_attempts INTEGER NOT NULL DEFAULT 0
    CHECK(voice_attempts >= 0);
ALTER TABLE ingress_update ADD COLUMN voice_retry_at TEXT;
