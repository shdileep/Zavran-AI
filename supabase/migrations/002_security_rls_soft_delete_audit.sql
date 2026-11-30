-- =============================================================================
-- Zavran AI — Additive Security, RBAC, Soft-Delete, Audit & Retention Migration
-- Preserves all existing 001 RLS isolation policies and strengthens access control.
-- =============================================================================

-- Helper: resolve authenticated user's application role ('candidate', 'interviewer', 'admin')
CREATE OR REPLACE FUNCTION public.requesting_app_role()
RETURNS TEXT
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    uid TEXT := public.requesting_clerk_user_id();
    jwt_role TEXT := NULL;
    db_role TEXT := NULL;
BEGIN
    IF uid IS NULL THEN
        RETURN 'anonymous';
    END IF;

    BEGIN
        jwt_role := NULLIF((current_setting('request.jwt.claims', true)::jsonb ->> 'app_role'), '');
        IF jwt_role IN ('candidate', 'interviewer', 'admin') THEN
            RETURN jwt_role;
        END IF;
    EXCEPTION WHEN OTHERS THEN
        NULL;
    END;

    SELECT app_role INTO db_role FROM public.users WHERE clerk_user_id = uid OR id = uid LIMIT 1;
    RETURN COALESCE(NULLIF(db_role, ''), 'candidate');
END;
$$;

-- -----------------------------------------------------------------------------
-- 1. Add RBAC role, soft-delete, and retention columns safely (idempotent)
-- -----------------------------------------------------------------------------
ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS app_role TEXT NOT NULL DEFAULT 'candidate',
    ADD COLUMN IF NOT EXISTS retention_days INTEGER NOT NULL DEFAULT 90,
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deleted_by TEXT;

ALTER TABLE public.candidate_dossiers
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deleted_by TEXT,
    ADD COLUMN IF NOT EXISTS retention_until TIMESTAMPTZ;

ALTER TABLE public.interviews
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deleted_by TEXT,
    ADD COLUMN IF NOT EXISTS retention_until TIMESTAMPTZ;

ALTER TABLE public.interview_qa_pairs
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deleted_by TEXT;

ALTER TABLE public.interview_reports
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deleted_by TEXT,
    ADD COLUMN IF NOT EXISTS retention_until TIMESTAMPTZ;

ALTER TABLE public.monitoring_events
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS retention_until TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_interviews_deleted_at ON public.interviews(deleted_at);
CREATE INDEX IF NOT EXISTS idx_dossiers_deleted_at ON public.candidate_dossiers(deleted_at);

-- -----------------------------------------------------------------------------
-- 2. Immutable Security Audit Log Table
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.audit_logs (
    id TEXT PRIMARY KEY,
    actor_user_id TEXT NOT NULL,
    actor_role TEXT NOT NULL DEFAULT 'candidate',
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL DEFAULT '',
    resource_id TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'success',
    ip_address TEXT DEFAULT '',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON public.audit_logs(actor_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON public.audit_logs(action, created_at DESC);

-- -----------------------------------------------------------------------------
-- 3. Backup & Disaster Recovery Metadata Table
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.backup_snapshots (
    id TEXT PRIMARY KEY,
    backup_reason TEXT NOT NULL DEFAULT 'scheduled',
    storage_backend TEXT NOT NULL,
    checksum_sha256 TEXT NOT NULL,
    encrypted BOOLEAN NOT NULL DEFAULT TRUE,
    record_counts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    verified_at TIMESTAMPTZ,
    created_by TEXT NOT NULL DEFAULT 'system',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- -----------------------------------------------------------------------------
-- 4. Strengthened RLS Policies (Additive & Non-Weakening)
-- -----------------------------------------------------------------------------
ALTER TABLE public.audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.backup_snapshots ENABLE ROW LEVEL SECURITY;

-- Prevent non-admin users from modifying or deleting audit logs (append-only)
DROP POLICY IF EXISTS audit_logs_select_own_or_admin ON public.audit_logs;
DROP POLICY IF EXISTS audit_logs_insert_authenticated ON public.audit_logs;

CREATE POLICY audit_logs_select_own_or_admin ON public.audit_logs
    FOR SELECT USING (
        actor_user_id = public.requesting_clerk_user_id()
        OR public.requesting_app_role() = 'admin'
    );

CREATE POLICY audit_logs_insert_authenticated ON public.audit_logs
    FOR INSERT WITH CHECK (
        actor_user_id = public.requesting_clerk_user_id()
        OR public.requesting_app_role() = 'admin'
    );

-- Only administrators can query or register backup snapshots
DROP POLICY IF EXISTS backup_snapshots_admin_only ON public.backup_snapshots;
CREATE POLICY backup_snapshots_admin_only ON public.backup_snapshots
    FOR ALL
    USING (public.requesting_app_role() = 'admin')
    WITH CHECK (public.requesting_app_role() = 'admin');

-- Restrictive soft-delete guard: non-admin users cannot read soft-deleted interviews/dossiers/reports via direct client queries
DROP POLICY IF EXISTS interviews_hide_soft_deleted ON public.interviews;
CREATE POLICY interviews_hide_soft_deleted ON public.interviews
    AS RESTRICTIVE
    FOR SELECT USING (deleted_at IS NULL OR public.requesting_app_role() = 'admin');

DROP POLICY IF EXISTS dossiers_hide_soft_deleted ON public.candidate_dossiers;
CREATE POLICY dossiers_hide_soft_deleted ON public.candidate_dossiers
    AS RESTRICTIVE
    FOR SELECT USING (deleted_at IS NULL OR public.requesting_app_role() = 'admin');

DROP POLICY IF EXISTS reports_hide_soft_deleted ON public.interview_reports;
CREATE POLICY reports_hide_soft_deleted ON public.interview_reports
    AS RESTRICTIVE
    FOR SELECT USING (deleted_at IS NULL OR public.requesting_app_role() = 'admin');
