-- =============================================================================
-- Zavran AI — Supabase PostgreSQL Schema & Row Level Security (RLS) Migration
-- Associates every record with Clerk user_id and enforces strict per-user RLS.
-- =============================================================================

-- Helper function returning the authenticated Clerk user ID from either:
--   1. Supabase Third-Party Auth / Clerk JWT (`auth.jwt() ->> 'sub'`)
--   2. PostgREST / Postgres JWT claims setting (`request.jwt.claims`)
--   3. Backend transaction-scoped setting (`app.current_clerk_user_id`)
CREATE OR REPLACE FUNCTION public.requesting_clerk_user_id()
RETURNS TEXT
LANGUAGE plpgsql
STABLE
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

-- -----------------------------------------------------------------------------
-- 1. Users & Candidate Profiles
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.users (
    id TEXT PRIMARY KEY,
    clerk_user_id TEXT UNIQUE NOT NULL,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL DEFAULT 'Candidate',
    password TEXT DEFAULT '',
    auth_provider TEXT NOT NULL DEFAULT 'clerk',
    role TEXT DEFAULT 'AI Engineer',
    phone TEXT DEFAULT '',
    location TEXT DEFAULT '',
    avatar_url TEXT DEFAULT '',
    resume_file_name TEXT DEFAULT '',
    resume_meta TEXT DEFAULT '',
    resume_text TEXT DEFAULT '',
    is_uploaded BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_users_clerk_user_id ON public.users(clerk_user_id);
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON public.users(LOWER(email));

-- -----------------------------------------------------------------------------
-- 2. Candidate Dossiers (Uploaded Resumes & Parsed Dossiers)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.candidate_dossiers (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    clerk_user_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_size TEXT DEFAULT '',
    uploaded_at TEXT DEFAULT '',
    extracted_text TEXT DEFAULT '',
    skills_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_primary BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, file_name)
);

CREATE INDEX IF NOT EXISTS idx_candidate_dossiers_clerk_uid ON public.candidate_dossiers(clerk_user_id);

-- -----------------------------------------------------------------------------
-- 3. Resume Facts
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.resume_facts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    clerk_user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    skills JSONB NOT NULL DEFAULT '[]'::jsonb,
    experience_summary TEXT DEFAULT '',
    projects JSONB NOT NULL DEFAULT '[]'::jsonb,
    extracted_facts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_resume_facts_clerk_uid ON public.resume_facts(clerk_user_id);

-- -----------------------------------------------------------------------------
-- 4. Interviews (Scheduled, In-Progress, Completed, Cancelled)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.interviews (
    id TEXT PRIMARY KEY,
    room_code TEXT UNIQUE NOT NULL,
    user_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    user_email TEXT NOT NULL DEFAULT '',
    candidate_name TEXT NOT NULL DEFAULT 'Candidate',
    role TEXT NOT NULL DEFAULT 'Full Stack AI Engineer',
    company TEXT NOT NULL DEFAULT 'Zavran AI Partner',
    interviewer TEXT NOT NULL DEFAULT 'Zaroon',
    date TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled',
    score DOUBLE PRECISION,
    recommendation TEXT,
    scheduled_epoch DOUBLE PRECISION,
    started_epoch DOUBLE PRECISION,
    completed_epoch DOUBLE PRECISION,
    report_available_epoch DOUBLE PRECISION,
    duration_seconds INTEGER DEFAULT 0,
    completion_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_interviews_clerk_uid ON public.interviews(clerk_user_id);
CREATE INDEX IF NOT EXISTS idx_interviews_user_email_lower ON public.interviews(LOWER(user_email));
CREATE INDEX IF NOT EXISTS idx_interviews_created_at ON public.interviews(created_at DESC);

-- -----------------------------------------------------------------------------
-- 5. Interview Plans & Question Banks
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.interview_plans (
    id TEXT PRIMARY KEY,
    interview_id TEXT UNIQUE NOT NULL REFERENCES public.interviews(room_code) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    target_role TEXT NOT NULL,
    plan_json JSONB NOT NULL,
    prepared_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_interview_plans_clerk_uid ON public.interview_plans(clerk_user_id);

-- -----------------------------------------------------------------------------
-- 6. Interview Q&A Pairs & Per-Question Evaluations
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.interview_qa_pairs (
    id TEXT PRIMARY KEY,
    interview_id TEXT NOT NULL REFERENCES public.interviews(room_code) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    question_index INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    question_text TEXT NOT NULL,
    topic TEXT DEFAULT '',
    reference_concepts JSONB NOT NULL DEFAULT '[]'::jsonb,
    candidate_answer TEXT DEFAULT '',
    concepts_demonstrated JSONB NOT NULL DEFAULT '[]'::jsonb,
    concepts_missing JSONB NOT NULL DEFAULT '[]'::jsonb,
    incorrect_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    depth_level INTEGER DEFAULT 2,
    score DOUBLE PRECISION DEFAULT 0,
    scoring_rationale TEXT DEFAULT '',
    interviewer_response TEXT DEFAULT '',
    answered_at DOUBLE PRECISION,
    UNIQUE (interview_id, question_index)
);

CREATE INDEX IF NOT EXISTS idx_interview_qa_clerk_uid ON public.interview_qa_pairs(clerk_user_id);
CREATE INDEX IF NOT EXISTS idx_interview_qa_interview ON public.interview_qa_pairs(interview_id, question_index);

-- -----------------------------------------------------------------------------
-- 7. Interview Reports & Scorecards
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.interview_reports (
    id TEXT PRIMARY KEY,
    interview_id TEXT UNIQUE NOT NULL REFERENCES public.interviews(room_code) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    overall_score DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    completed_at DOUBLE PRECISION NOT NULL,
    published_at DOUBLE PRECISION,
    available_at DOUBLE PRECISION NOT NULL,
    report_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_interview_reports_clerk_uid ON public.interview_reports(clerk_user_id);

-- -----------------------------------------------------------------------------
-- 8. Monitoring Events & Proctoring Consents
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.monitoring_events (
    id TEXT PRIMARY KEY,
    interview_id TEXT NOT NULL REFERENCES public.interviews(room_code) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    severity TEXT DEFAULT 'warn',
    inconclusive BOOLEAN DEFAULT FALSE,
    has_evidence BOOLEAN DEFAULT FALSE,
    evidence_uri TEXT,
    details TEXT DEFAULT '',
    created_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_monitoring_events_clerk_uid ON public.monitoring_events(clerk_user_id);

CREATE TABLE IF NOT EXISTS public.monitoring_consents (
    id TEXT PRIMARY KEY,
    interview_id TEXT UNIQUE NOT NULL REFERENCES public.interviews(room_code) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    camera_mic_consent BOOLEAN DEFAULT TRUE,
    ai_evaluation_consent BOOLEAN DEFAULT TRUE,
    retention_days INTEGER DEFAULT 90,
    consented_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_monitoring_consents_clerk_uid ON public.monitoring_consents(clerk_user_id);

-- -----------------------------------------------------------------------------
-- 9. Email Delivery Logs & Privacy Requests
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.email_delivery_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    interview_id TEXT,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    provider_message_id TEXT,
    failure_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_email_logs_clerk_uid ON public.email_delivery_logs(clerk_user_id);

CREATE TABLE IF NOT EXISTS public.privacy_requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    clerk_user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    request_type TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    requested_at DOUBLE PRECISION
);

-- =============================================================================
-- ROW LEVEL SECURITY (RLS) POLICIES
-- Enforces strict isolation: authenticated users can only read/write their own rows.
-- =============================================================================

ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.candidate_dossiers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.resume_facts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.interviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.interview_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.interview_qa_pairs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.interview_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.monitoring_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.monitoring_consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_delivery_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.privacy_requests ENABLE ROW LEVEL SECURITY;

-- Users table policies
DROP POLICY IF EXISTS users_select_own ON public.users;
DROP POLICY IF EXISTS users_insert_own ON public.users;
DROP POLICY IF EXISTS users_update_own ON public.users;
DROP POLICY IF EXISTS users_delete_own ON public.users;

CREATE POLICY users_select_own ON public.users
    FOR SELECT USING (clerk_user_id = public.requesting_clerk_user_id() OR id = public.requesting_clerk_user_id());
CREATE POLICY users_insert_own ON public.users
    FOR INSERT WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR id = public.requesting_clerk_user_id());
CREATE POLICY users_update_own ON public.users
    FOR UPDATE USING (clerk_user_id = public.requesting_clerk_user_id() OR id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR id = public.requesting_clerk_user_id());
CREATE POLICY users_delete_own ON public.users
    FOR DELETE USING (clerk_user_id = public.requesting_clerk_user_id() OR id = public.requesting_clerk_user_id());

-- Candidate dossiers policies
DROP POLICY IF EXISTS dossiers_all_own ON public.candidate_dossiers;
CREATE POLICY dossiers_all_own ON public.candidate_dossiers
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Resume facts policies
DROP POLICY IF EXISTS resume_facts_all_own ON public.resume_facts;
CREATE POLICY resume_facts_all_own ON public.resume_facts
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Interviews policies
DROP POLICY IF EXISTS interviews_all_own ON public.interviews;
CREATE POLICY interviews_all_own ON public.interviews
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Interview plans policies
DROP POLICY IF EXISTS interview_plans_all_own ON public.interview_plans;
CREATE POLICY interview_plans_all_own ON public.interview_plans
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Interview Q&A pairs policies
DROP POLICY IF EXISTS interview_qa_all_own ON public.interview_qa_pairs;
CREATE POLICY interview_qa_all_own ON public.interview_qa_pairs
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Interview reports policies
DROP POLICY IF EXISTS interview_reports_all_own ON public.interview_reports;
CREATE POLICY interview_reports_all_own ON public.interview_reports
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id());

-- Monitoring events policies
DROP POLICY IF EXISTS monitoring_events_all_own ON public.monitoring_events;
CREATE POLICY monitoring_events_all_own ON public.monitoring_events
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id());

-- Monitoring consents policies
DROP POLICY IF EXISTS monitoring_consents_all_own ON public.monitoring_consents;
CREATE POLICY monitoring_consents_all_own ON public.monitoring_consents
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR candidate_id = public.requesting_clerk_user_id());

-- Email delivery logs policies
DROP POLICY IF EXISTS email_logs_all_own ON public.email_delivery_logs;
CREATE POLICY email_logs_all_own ON public.email_delivery_logs
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());

-- Privacy requests policies
DROP POLICY IF EXISTS privacy_requests_all_own ON public.privacy_requests;
CREATE POLICY privacy_requests_all_own ON public.privacy_requests
    FOR ALL
    USING (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id())
    WITH CHECK (clerk_user_id = public.requesting_clerk_user_id() OR user_id = public.requesting_clerk_user_id());
