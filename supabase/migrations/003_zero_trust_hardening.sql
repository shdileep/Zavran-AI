-- =============================================================================
-- Zavran AI — Migration 003: Zero-Trust Hardening, Token Revocation & Private Media
-- Additive, idempotent migration hardening DB functions, audit immutability,
-- session revocation, private media metadata, and query performance indexes.
-- =============================================================================

-- 1. Harden requesting_clerk_user_id() & requesting_app_role() with SECURITY DEFINER,
--    locked search_path, and DB-authoritative role resolution.
CREATE OR REPLACE FUNCTION public.requesting_clerk_user_id()
RETURNS TEXT
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    jwt_sub TEXT := NULL;
    claims_raw TEXT := NULL;
    app_uid TEXT := NULL;
BEGIN
    app_uid := NULLIF(current_setting('app.current_clerk_user_id', true), '');
    IF app_uid IS NOT NULL THEN
        RETURN app_uid;
    END IF;

    claims_raw := NULLIF(current_setting('request.jwt.claims', true), '');
    IF claims_raw IS NOT NULL THEN
        BEGIN
            jwt_sub := NULLIF((claims_raw::jsonb ->> 'sub'), '');
            IF jwt_sub IS NOT NULL THEN
                RETURN jwt_sub;
            END IF;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
    END IF;

    BEGIN
        jwt_sub := NULLIF((auth.jwt() ->> 'sub'), '');
    EXCEPTION WHEN OTHERS THEN
        jwt_sub := NULL;
    END;

    RETURN jwt_sub;
END;
$$;

CREATE OR REPLACE FUNCTION public.requesting_app_role()
RETURNS TEXT
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    uid TEXT := public.requesting_clerk_user_id();
    db_role TEXT := NULL;
BEGIN
    IF uid IS NULL THEN
        RETURN 'anonymous';
    END IF;

    -- Zero-trust: role must resolve authoritatively from public.users, never client JWT claims alone.
    SELECT app_role INTO db_role
    FROM public.users
    WHERE clerk_user_id = uid OR id = uid
    LIMIT 1;

    RETURN COALESCE(NULLIF(db_role, ''), 'candidate');
END;
$$;

REVOKE ALL ON FUNCTION public.requesting_clerk_user_id() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.requesting_app_role() FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        GRANT EXECUTE ON FUNCTION public.requesting_clerk_user_id() TO authenticated;
        GRANT EXECUTE ON FUNCTION public.requesting_app_role() TO authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT EXECUTE ON FUNCTION public.requesting_clerk_user_id() TO service_role;
        GRANT EXECUTE ON FUNCTION public.requesting_app_role() TO service_role;
    END IF;
END $$;

-- 2. Enforce append-only immutability on public.audit_logs (block UPDATE/DELETE)
CREATE OR REPLACE FUNCTION public.prevent_audit_log_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = public
AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only and cannot be modified or deleted';
END;
$$;

DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON public.audit_logs;
CREATE TRIGGER trg_audit_logs_immutable
    BEFORE UPDATE OR DELETE ON public.audit_logs
    FOR EACH ROW EXECUTE FUNCTION public.prevent_audit_log_mutation();

-- 3. Server-side JWT / Session Revocation List
CREATE TABLE IF NOT EXISTS public.revoked_tokens (
    jti TEXT PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_revoked_tokens_expires ON public.revoked_tokens(expires_at);
ALTER TABLE public.revoked_tokens ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS revoked_tokens_admin_only ON public.revoked_tokens;
CREATE POLICY revoked_tokens_admin_only ON public.revoked_tokens
    FOR ALL
    USING (public.requesting_app_role() = 'admin')
    WITH CHECK (public.requesting_app_role() = 'admin');

-- 4. Private Media Metadata Registry (recordings / resumes stored encrypted off-root)
CREATE TABLE IF NOT EXISTS public.media_objects (
    id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    interview_id TEXT DEFAULT '',
    object_key TEXT UNIQUE NOT NULL,
    media_kind TEXT NOT NULL DEFAULT 'resume',
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    storage_backend TEXT NOT NULL DEFAULT 'private_local',
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_media_objects_owner ON public.media_objects(owner_user_id, created_at DESC);
ALTER TABLE public.media_objects ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS media_objects_own ON public.media_objects;
CREATE POLICY media_objects_own ON public.media_objects
    FOR ALL
    USING (owner_user_id = public.requesting_clerk_user_id() OR public.requesting_app_role() = 'admin')
    WITH CHECK (owner_user_id = public.requesting_clerk_user_id() OR public.requesting_app_role() = 'admin');

DROP POLICY IF EXISTS soft_delete_hide_media ON public.media_objects;
CREATE POLICY soft_delete_hide_media ON public.media_objects
    AS RESTRICTIVE
    FOR SELECT
    USING (deleted_at IS NULL);

-- 5. Zero-Load Composite Indexes
CREATE INDEX IF NOT EXISTS idx_interviews_clerk_created ON public.interviews(clerk_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dossiers_clerk_updated ON public.candidate_dossiers(clerk_user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_qa_pairs_interview_qidx ON public.interview_qa_pairs(interview_id, question_index);
CREATE INDEX IF NOT EXISTS idx_reports_clerk_created ON public.interview_reports(clerk_user_id, created_at DESC);
