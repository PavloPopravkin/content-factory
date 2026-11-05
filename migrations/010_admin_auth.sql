-- Admin sign-in from the Postiz iframe (PLAN-PLATFORM 6.1 п.3, changelog H12). Additive only.
-- Numbered 010 on purpose: wave-B tasks branch from 004 in parallel and each takes the next free number, so a
-- gap keeps the integration merge from colliding on one version (a duplicate version fails migrate() loudly).

-- Which Postiz user is which Member of a tenant. The role always comes from Member, never from Postiz.
-- Composite FK on (tenant, member): a link cannot point at another tenant's member. One Postiz user is at most
-- one member of a tenant and one member has at most one Postiz user, so "who is this" has a single answer.
CREATE TABLE member_postiz_user (
    tenant_slug TEXT NOT NULL,
    postiz_user_id TEXT NOT NULL CHECK(length(postiz_user_id) BETWEEN 1 AND 128),
    member_id TEXT NOT NULL,
    linked_at TEXT NOT NULL,
    PRIMARY KEY (tenant_slug, postiz_user_id),
    UNIQUE (tenant_slug, member_id),
    FOREIGN KEY (tenant_slug, member_id) REFERENCES member(tenant_slug, id)
);

-- Burnt JWT ids: a token is exchanged for a session exactly once. Platform-scoped like bot_binding: the id is
-- burnt before the organisation, and so the tenant, is looked up. The primary key is the guard, so two
-- concurrent exchanges of the same token cannot both succeed. Rows are purged after the token can no longer pass.
CREATE TABLE admin_token_use (
    jti TEXT PRIMARY KEY NOT NULL CHECK(length(jti) BETWEEN 1 AND 128),
    expires_at TEXT NOT NULL
);

-- Server-side sessions. Only the SHA-256 of the cookie value is stored, so a copy of the database cannot be
-- replayed as a login. tenant_slug is NULL for the platform admin whose Postiz organisation is not a tenant
-- (the only nullable tenant column besides ingress_update); every other session is bound to one tenant, and the
-- binding is re-checked against tenant.postiz_org_id on each request. member_id is the Member the session was
-- opened for (NULL for a platform admin who is not a member): if the link is later moved to another Member the
-- session ends instead of inheriting that person's role. Deliberately not a foreign key, so that removing a
-- Member is never blocked by a leftover session row.
CREATE TABLE admin_session (
    session_hash TEXT PRIMARY KEY NOT NULL CHECK(length(session_hash) = 64),
    tenant_slug TEXT REFERENCES tenant(tenant_slug),
    postiz_org_id TEXT NOT NULL CHECK(length(postiz_org_id) BETWEEN 1 AND 128),
    postiz_user_id TEXT NOT NULL CHECK(length(postiz_user_id) BETWEEN 1 AND 128),
    member_id TEXT,
    csrf TEXT NOT NULL CHECK(length(csrf) >= 16),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
