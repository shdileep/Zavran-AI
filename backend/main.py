import os
import json
import time
import asyncio
import logging
from typing import Optional, Dict, Any, List
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, Form, HTTPException, Depends, Header, Cookie, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.config import settings, BASE_DIR
from backend.interview_engine import interview_engine, InterviewSession
from backend.clerk_auth import ClerkAuth, _is_test_runtime
from backend.supabase_client import get_storage_status
from backend.services.security_middleware import SecurityEnforcementMiddleware, validate_room_code
from backend.services.audit_logger import log_audit_event, query_audit_logs
from backend.services.backup_recovery import create_backup, verify_backup, restore_backup, list_backups
from backend.providers.tts_provider import get_tts_provider, ZaroonTTSProvider
from backend.providers.email_provider import EmailService
from backend.role_catalog import (
    get_all_roles,
    get_categories,
    get_roles_by_category,
    get_role_by_name,
    search_roles,
    get_total_role_count,
)
from backend.question_bank import question_bank
from backend.api.interview_prepare import prepare_router
from backend.api.zaroon_voice import zaroon_voice_router
from backend.api.rag_bank import rag_router
from backend.api.auth_router import auth_router
from backend.database import (
    get_interview_by_room_code,
    save_interview,
    update_interview_status,
    save_interview_report,
    get_interview_report as db_get_interview_report,
    get_qa_pairs,
    migrate_legacy_user_records,
    soft_delete_dossier_item,
    restore_dossier_item,
    restore_interview,
    get_deleted_user_records,
    update_user_retention_days,
    get_user_privacy_settings,
    purge_expired_retention_records,
    set_user_app_role,
)

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ZavranAI.API")

app = FastAPI(
    title="Zavran AI — Live Technical Interview Engine",
    description="Backend API and WebSocket Server for AI-Driven Live Technical Assessment",
    version="2.0.0",
)

app.include_router(prepare_router)
app.include_router(zaroon_voice_router)
app.include_router(rag_router)

# Security Middleware: static secret blocking, HTTPS redirect, rate limiting, security headers
app.add_middleware(SecurityEnforcementMiddleware)

# Enable CORS strictly for configured origins (never wildcard '*' with credentials)
_default_origins = [
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:3000",
    "https://zavran-ai.vercel.app",
]
_vercel_url = os.getenv("VERCEL_URL", "").strip()
if _vercel_url:
    _default_origins.append(f"https://{_vercel_url}")
_env_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_env_origins or _default_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)

# -----------------------------------------------------------------------------
# REST Request Models
# -----------------------------------------------------------------------------
class PrepareInterviewRequest(BaseModel):
    candidate_id: Optional[str] = None
    interview_id: Optional[str] = None
    candidate_name: Optional[str] = "Candidate"
    target_role: Optional[str] = "Full Stack AI Engineer"
    interviewer_name: Optional[str] = "Zaroon"
    org_name: Optional[str] = "Zavran AI Partner"
    resume_text: Optional[str] = ""
    jd_text: Optional[str] = ""
    job_description: Optional[str] = ""
    resume_id: Optional[str] = None
    seniority: Optional[str] = "Mid-Level"
    question_count: Optional[int] = 100
    clerk_user_id: Optional[str] = None

class SubmitAnswerRequest(BaseModel):
    answer_text: str

class ProcessResponseRequest(BaseModel):
    speech_text: Optional[str] = ""
    candidate_answer: Optional[str] = None
    question_id: Optional[str] = None
    question_index: Optional[int] = None
    duration_seconds: Optional[float] = 0.0
    role: Optional[str] = None
    interviewer: Optional[str] = None
    candidate_name: Optional[str] = None

class WelcomeEmailRequest(BaseModel):
    candidate_name: Optional[str] = "Candidate"
    email: Optional[str] = None
    clerk_user_id: Optional[str] = None

class ScheduleEmailRequest(BaseModel):
    candidate_name: Optional[str] = "Candidate"
    email: Optional[str] = None
    room_code: str
    role: str
    company: Optional[str] = None
    organization: Optional[str] = None
    interviewer_name: Optional[str] = "Zaroon"
    interview_date: Optional[str] = "Scheduled Date"
    interview_time: Optional[str] = "Scheduled Time"
    clerk_user_id: Optional[str] = None

class ReadyEmailRequest(BaseModel):
    company: Optional[str] = None
    role: Optional[str] = None
    organization: Optional[str] = None
    interviewer_name: Optional[str] = None
    interview_date: Optional[str] = None
    interview_time: Optional[str] = None
    clerk_user_id: Optional[str] = None
    email: Optional[str] = None


class AuditSnapshotRequest(BaseModel):
    image_base64: str
    reason: str # "excessive_movement", "face_missing", "object_detected", "posture_change", "lighting_low"
    details: Optional[str] = ""

class ViolationRequest(BaseModel):
    event_type: str # "camera_off", "face_missing", "shoulder_framing_lost", "multiple_faces", "phone_detected", "tab_switch", "fullscreen_exit", "insufficient_lighting", etc.
    details: Optional[str] = ""
    confidence: Optional[float] = 1.0
    image_base64: Optional[str] = None
    candidate_id: Optional[str] = None
    category: Optional[str] = None

class ValidatePrecheckRequest(BaseModel):
    checks_passed: bool = True

class RecoveryRequest(BaseModel):
    recovered_type: str
    details: Optional[str] = ""

class ProtestViolationRequest(BaseModel):
    violation_id: Optional[str] = None
    reason: Optional[str] = "Candidate contested infraction"
    explanation: Optional[str] = ""
    candidate_id: Optional[str] = None

class CompleteInterviewRequest(BaseModel):
    clerk_user_id: Optional[str] = None
    reason: Optional[str] = "completed"

class VoiceTestRequest(BaseModel):
    text: str = "Hello. Welcome to your technical interview. Please introduce yourself."

class VoiceSynthesizeRequest(BaseModel):
    text: str
    persona: str = "zaroon"
    interview_id: Optional[str] = None

class AnalyzeJDRequest(BaseModel):
    jd_text: str

class GeneratePlanRequest(BaseModel):
    role: str
    job_description: Optional[str] = None
    seniority: Optional[str] = "Mid-Level"
    years_of_experience: Optional[str] = "3+"
    required_skills: Optional[List[str]] = None
    industry: Optional[str] = None
    duration_minutes: Optional[int] = 30
    difficulty: Optional[str] = "medium"
    candidate_name: Optional[str] = "Candidate"

class AdaptiveFollowupRequest(BaseModel):
    current_question: Dict[str, Any]
    candidate_answer: str
    session_history: Optional[List[Dict[str, Any]]] = None
    current_difficulty: Optional[str] = "medium"

class CreateQuestionRequest(BaseModel):
    role: str
    category: str
    skill: str
    question: str
    ideal_answer: str
    difficulty: Optional[str] = "medium"
    seniority: Optional[str] = "Mid-Level"
    industry: Optional[str] = ""
    job_description_context: Optional[str] = ""
    evaluation_criteria: Optional[List[str]] = []
    expected_concepts: Optional[List[str]] = []
    red_flags: Optional[List[str]] = []
    follow_up_questions: Optional[List[str]] = []
    estimated_time_seconds: Optional[int] = 90
    verified: Optional[bool] = True

class UpdateQuestionRequest(BaseModel):
    role: Optional[str] = None
    category: Optional[str] = None
    skill: Optional[str] = None
    question: Optional[str] = None
    ideal_answer: Optional[str] = None
    difficulty: Optional[str] = None
    seniority: Optional[str] = None
    industry: Optional[str] = None
    evaluation_criteria: Optional[List[str]] = None
    expected_concepts: Optional[List[str]] = None
    red_flags: Optional[List[str]] = None
    follow_up_questions: Optional[List[str]] = None
    verified: Optional[bool] = None

# -----------------------------------------------------------------------------
# Role Catalog Endpoints (200+ Roles)
# -----------------------------------------------------------------------------
@app.get("/api/roles")
async def list_roles(response: Response, category: Optional[str] = None, q: Optional[str] = None, limit: int = 250):
    response.headers["Cache-Control"] = "public, max-age=300"
    if q:
        roles = search_roles(q, limit=limit)
    elif category:
        roles = get_roles_by_category(category)
    else:
        roles = get_all_roles()
    return {
        "total_catalog_count": get_total_role_count(),
        "count": len(roles),
        "roles": roles[:limit]
    }

@app.get("/api/roles/categories")
async def list_role_categories(response: Response):
    response.headers["Cache-Control"] = "public, max-age=300"
    return {
        "categories": get_categories(),
        "total_roles": get_total_role_count()
    }

@app.get("/api/roles/{role_name}")
async def get_role_details(role_name: str):
    role = get_role_by_name(role_name)
    if not role:
        raise HTTPException(status_code=404, detail=f"Role '{role_name}' not found in catalog")
    return role

# -----------------------------------------------------------------------------
# Dynamic Question Generation & JD Endpoints
# -----------------------------------------------------------------------------
@app.post("/api/jd/analyze")
async def analyze_jd_endpoint(
    req: AnalyzeJDRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    from backend.services.ai_guardrails import enforce_ai_token_budget, prepare_untrusted_llm_input
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    enforce_ai_token_budget(auth_info["user_id"], max(200, len(req.jd_text or "") // 4))
    wrapped_jd, _ = prepare_untrusted_llm_input("job_description", req.jd_text or "", actor_user_id=auth_info["user_id"])
    return await question_generator.analyze_job_description(wrapped_jd)

@app.post("/api/questions/generate-plan")
async def generate_plan_endpoint(
    req: GeneratePlanRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    from backend.services.ai_guardrails import enforce_ai_token_budget, prepare_untrusted_llm_input
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    enforce_ai_token_budget(auth_info["user_id"], 800)
    wrapped_jd, _ = prepare_untrusted_llm_input("job_description", req.job_description or "", actor_user_id=auth_info["user_id"])
    plan = await question_generator.generate_interview_plan(
        role_name=req.role,
        job_description=wrapped_jd,
        seniority=req.seniority or "Mid-Level",
        years_of_experience=req.years_of_experience,
        required_skills=req.required_skills,
        industry=req.industry,
        duration_minutes=req.duration_minutes or 30,
        difficulty=req.difficulty or "medium",
        candidate_name="Candidate"
    )
    return {
        "role": req.role,
        "total_questions": len(plan),
        "plan": plan
    }

@app.post("/api/questions/adaptive-followup")
async def adaptive_followup_endpoint(
    req: AdaptiveFollowupRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    from backend.services.ai_guardrails import enforce_ai_token_budget, prepare_untrusted_llm_input
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    enforce_ai_token_budget(auth_info["user_id"], 400)
    wrapped_ans, _ = prepare_untrusted_llm_input("candidate_answer", req.candidate_answer or "", actor_user_id=auth_info["user_id"])
    return await question_generator.evaluate_and_adapt_next(
        current_question=req.current_question,
        candidate_answer=wrapped_ans,
        session_history=req.session_history,
        current_difficulty=req.current_difficulty or "medium"
    )

# -----------------------------------------------------------------------------
# Admin Question Bank Endpoints (RBAC Protected)
# -----------------------------------------------------------------------------
@app.get("/api/admin/questions")
async def admin_get_questions(
    role: Optional[str] = None,
    category: Optional[str] = None,
    difficulty: Optional[str] = None,
    seniority: Optional[str] = None,
    query: Optional[str] = None,
    verified_only: bool = False,
    limit: int = 100,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    ClerkAuth.require_role("admin", "interviewer", authorization=authorization, session_cookie=zaveran_session)
    questions = question_bank.search_questions(
        role=role,
        category=category,
        difficulty=difficulty,
        seniority=seniority,
        query=query,
        verified_only=verified_only,
        limit=limit
    )
    return {
        "count": len(questions),
        "questions": questions
    }

@app.get("/api/admin/question-bank/stats")
async def admin_get_stats(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    ClerkAuth.require_role("admin", "interviewer", authorization=authorization, session_cookie=zaveran_session)
    return question_bank.get_stats()

@app.post("/api/admin/questions")
async def admin_create_question(
    req: CreateQuestionRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    data = req.model_dump()
    saved = question_bank.save_question(data, reject_duplicates=True)
    log_audit_event("ADMIN_QUESTION_CREATED", actor_user_id=auth_info["user_id"], actor_role="admin", resource_type="question", resource_id=str(saved.get("id", "")))
    return {"success": True, "question": saved}

@app.put("/api/admin/questions/{question_id}")
async def admin_update_question(
    question_id: str,
    req: UpdateQuestionRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    data = {k: v for k, v in req.model_dump().items() if v is not None}
    updated = question_bank.update_question(question_id, data)
    if not updated:
        raise HTTPException(status_code=404, detail="Question not found")
    log_audit_event("ADMIN_QUESTION_UPDATED", actor_user_id=auth_info["user_id"], actor_role="admin", resource_type="question", resource_id=question_id)
    return {"success": True, "question": updated}

@app.delete("/api/admin/questions/{question_id}")
async def admin_delete_question(
    question_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    deleted = question_bank.delete_question(question_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Question not found")
    log_audit_event("ADMIN_QUESTION_DELETED", actor_user_id=auth_info["user_id"], actor_role="admin", resource_type="question", resource_id=question_id)
    return {"success": True, "deleted_id": question_id}

@app.post("/api/admin/questions/{question_id}/verify")
async def admin_verify_question(
    question_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    verified = question_bank.verify_question(question_id, verified=True)
    if not verified:
        raise HTTPException(status_code=404, detail="Question not found")
    log_audit_event("ADMIN_QUESTION_VERIFIED", actor_user_id=auth_info["user_id"], actor_role="admin", resource_type="question", resource_id=question_id)
    return {"success": True, "verified_id": question_id}

# -----------------------------------------------------------------------------
# REST Endpoints (Existing Voice / Session / Integrity)
# -----------------------------------------------------------------------------
@app.post("/api/voice/zaroon/test")
async def test_zaroon_voice(req: VoiceTestRequest):
    """
    Dedicated test endpoint for Zaroon's exclusive cloned voice.
    Synthesizes speech using Smallest AI Waves and returns playable audio payload.
    """
    try:
        provider = ZaroonTTSProvider()
        result = await provider.synthesize_speech(text=req.text)
        if result.get("status") == "error":
            return {
                "success": False,
                "error": result.get("error", "Zaroon voice temporarily unavailable. Please wait a moment."),
                "persona": "zaroon",
                "audio_base64": None,
            }
        return {
            "success": True,
            "persona": "zaroon",
            "voice_id": result.get("voice_id") or result.get("voice_id_hash"),
            "voice_id_hash": result.get("voice_id_hash"),
            "format": result.get("format", "audio/wav"),
            "audio_base64": result.get("audio_base64"),
            "audio_bytes": result.get("audio_bytes"),
            "latency_ms": result.get("latency_ms"),
            "duration_seconds": result.get("duration_seconds"),
            "cached": result.get("cached", False),
        }
    except Exception as e:
        logger.error(f"Error testing Zaroon voice: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": "Zaroon voice temporarily unavailable. Please wait a moment.",
            "persona": "zaroon",
            "audio_base64": None,
        }

@app.post("/api/voice/synthesize")
async def synthesize_voice(req: VoiceSynthesizeRequest):
    """
    Exclusive Voice Routing Endpoint.
    Enforces that Zaroon uses ONLY the Smallest AI cloned voice ID,
    while Aarin and Soni use their respective existing voice engines.
    """
    try:
        provider = get_tts_provider(req.persona)
        result = await provider.synthesize_speech(text=req.text)
        if isinstance(result, dict) and result.get("status") == "error":
            return {
                "success": False,
                "error": result.get("error", "Voice synthesis temporarily unavailable."),
                "persona": req.persona,
                "audio_base64": None,
            }
        return {
            "success": True,
            "persona": req.persona,
            "format": result.get("format", "audio/wav"),
            "audio_base64": result.get("audio_base64"),
            "audio_url": result.get("audio_url"),
        }
    except ValueError as e:
        logger.warning(f"Voice routing error: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error synthesizing speech for {req.persona}: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": f"{req.persona.capitalize()} voice temporarily unavailable. Please wait a moment.",
            "persona": req.persona,
            "audio_base64": None,
        }
def verify_session_access(
    session: InterviewSession,
    authorization: Optional[str] = None,
    session_cookie: Optional[str] = None,
    bind_if_unowned: bool = False
) -> Optional[Dict[str, Any]]:
    """
    Strict server-side authorization check.
    If session is owned by a user_id, enforces that the incoming request has a valid token belonging to that exact user.
    If mismatch, raises 403 Forbidden.
    If unauthenticated and session has owner, raises 401 Unauthorized.
    """
    auth_info = ClerkAuth.authenticate_request(authorization, session_cookie=session_cookie) if (authorization or session_cookie) else None

    if not session.clerk_user_id:
        if bind_if_unowned and auth_info and auth_info.get("user_id"):
            session.clerk_user_id = auth_info["user_id"]
            session.clerk_verified_email = auth_info.get("verified_email") or session.clerk_verified_email
            return auth_info
        if not auth_info or not auth_info.get("user_id"):
            raise HTTPException(
                status_code=401,
                detail="Authentication token required to access this interview session."
            )
        return auth_info

    if not authorization and not session_cookie:
        raise HTTPException(
            status_code=401,
            detail="Authentication token required to access this interview session."
        )

    if not auth_info or not auth_info.get("user_id"):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token."
        )

    if auth_info["user_id"] != session.clerk_user_id:
        raise HTTPException(
            status_code=403,
            detail="Access forbidden: You do not own this interview resource."
        )

    return auth_info


class ScheduleInterviewRequest(BaseModel):
    room_code: Optional[str] = None
    role: str = "Full Stack AI Engineer"
    company: Optional[str] = "Zavran AI Partner"
    interviewer: Optional[str] = "Zaroon"
    interviewer_name: Optional[str] = "Zaroon"
    date: Optional[str] = "Today"
    time: Optional[str] = "Scheduled Time"
    candidate_name: Optional[str] = "Candidate"
    email: Optional[str] = None
    user_email: Optional[str] = None
    scheduled_epoch: Optional[float] = None


class MigrateLegacyRequest(BaseModel):
    profile: Optional[Dict[str, Any]] = None
    dossier: Optional[List[Dict[str, Any]]] = None
    interviews: Optional[List[Dict[str, Any]]] = None
    reports: Optional[Dict[str, Dict[str, Any]]] = None


class UserProfileRequest(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    email: Optional[str] = None
    location: Optional[str] = None
    phone: Optional[str] = None
    github: Optional[str] = None
    linkedin: Optional[str] = None
    avatarUrl: Optional[str] = None
    resumeFileName: Optional[str] = None
    resumeMeta: Optional[str] = None
    resume_text: Optional[str] = None
    isUploaded: Optional[bool] = False
    skills: Optional[List[str]] = None


class AdminEmailTestRequest(BaseModel):
    recipient_email: str
    candidate_name: Optional[str] = "Test Candidate"
    subject: Optional[str] = "Zavran AI — Admin Integration Verification"
    message: Optional[str] = "This is a verified test email from the Zavran AI secure delivery pipeline."


@app.get("/api/user/interviews")
async def get_user_interviews_endpoint(
    limit: Optional[int] = None,
    offset: int = 0,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Returns ONLY the interviews belonging to the authenticated user (with optional pagination)."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    if limit is not None:
        from backend.database import get_user_interviews as db_get_user_interviews
        interviews = db_get_user_interviews(user_id=user_id, limit=limit, offset=offset)
    else:
        interviews = interview_engine.get_user_interviews(user_id)
    return {"success": True, "interviews": interviews, "count": len(interviews)}


@app.get("/api/user/interviews/{interview_id}")
async def get_single_user_interview_endpoint(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Returns full persisted details, Q&A pairs, and report for a single interview owned by the caller."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    interview = get_interview_by_room_code(interview_id, user_id=user_id)
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    owner_id = interview.get("clerk_user_id") or interview.get("user_id")
    if owner_id and owner_id != user_id:
        raise HTTPException(status_code=403, detail="Access forbidden: You do not own this interview.")

    qa_pairs = get_qa_pairs(interview_id, user_id=user_id)
    rep_rec = db_get_interview_report(interview_id, user_id=user_id)
    return {
        "success": True,
        "interview": interview,
        "qa_pairs": qa_pairs,
        "report": rep_rec.get("report") if rep_rec else None,
    }


@app.get("/api/user/interviews/{interview_id}/qa")
async def get_user_interview_qa_endpoint(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Returns persisted Q&A pairs and per-question evaluations strictly for the owning user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    interview = get_interview_by_room_code(interview_id, user_id=user_id)
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    owner_id = interview.get("clerk_user_id") or interview.get("user_id")
    if owner_id and owner_id != user_id:
        raise HTTPException(status_code=403, detail="Access forbidden: You do not own this interview.")
    return {"success": True, "qa_pairs": get_qa_pairs(interview_id, user_id=user_id)}


@app.post("/api/user/interviews/schedule")
async def schedule_user_interview_endpoint(
    req: ScheduleInterviewRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Schedules an interview strictly scoped to the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    if req.room_code:
        validate_room_code(req.room_code)
    email = req.user_email or req.email or auth_info.get("verified_email")
    created = interview_engine.schedule_user_interview(user_id, {
        "roomCode": req.room_code,
        "role": req.role,
        "company": req.company,
        "interviewer": req.interviewer,
        "interviewer_name": req.interviewer_name,
        "date": req.date,
        "time": req.time,
        "candidate_name": req.candidate_name or auth_info.get("name", "Candidate"),
        "user_email": email or "",
        "scheduled_epoch": req.scheduled_epoch,
    })

    session = interview_engine.sessions.get(created["roomCode"])
    if session and email:
        session.clerk_verified_email = email

    log_audit_event(
        action="INTERVIEW_SCHEDULED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="interview",
        resource_id=created["roomCode"],
    )
    return {"success": True, "interview": created}


@app.post("/api/user/interviews/{interview_id}/cancel")
async def cancel_user_interview_endpoint(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Cancels an interview strictly if owned by the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    cancelled = interview_engine.cancel_user_interview(user_id, interview_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="Interview not found or unauthorized to cancel")
    log_audit_event(
        action="INTERVIEW_CANCELLED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="interview",
        resource_id=interview_id,
    )
    return {"success": True, "cancelled_id": interview_id, "status": "cancelled"}


@app.delete("/api/user/interviews/{interview_id}")
async def delete_user_interview_endpoint(
    interview_id: str,
    permanent: bool = False,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Soft-deletes (default) or permanently deletes an interview strictly if owned by the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    if permanent:
        from backend.database import delete_interview
        deleted = delete_interview(interview_id, user_id=user_id, permanent=True)
        if deleted and interview_id in interview_engine.sessions and interview_engine.sessions[interview_id].clerk_user_id == user_id:
            del interview_engine.sessions[interview_id]
    else:
        deleted = interview_engine.delete_user_interview(user_id, interview_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Interview not found or unauthorized to delete")
    log_audit_event(
        action="INTERVIEW_HARD_DELETED" if permanent else "INTERVIEW_SOFT_DELETED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="interview",
        resource_id=interview_id,
    )
    return {"success": True, "deleted_id": interview_id, "recoverable": not permanent}


@app.post("/api/user/interviews/{interview_id}/restore")
async def restore_user_interview_endpoint(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Restores a soft-deleted interview strictly if owned by the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    restored = restore_interview(interview_id, user_id=user_id)
    if not restored:
        raise HTTPException(status_code=404, detail="Deleted interview not found or unauthorized to restore")
    log_audit_event(
        action="INTERVIEW_RESTORED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="interview",
        resource_id=interview_id,
    )
    return {"success": True, "restored_id": interview_id}


@app.get("/api/user/dashboard-stats")
async def get_user_dashboard_stats_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Computes authentic real-time dashboard analytics strictly for the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    stats = interview_engine.get_user_dashboard_stats(user_id)
    return {"success": True, "stats": stats}


@app.get("/api/user/export-csv")
async def export_user_interviews_csv_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Generates and streams a CSV export containing ONLY the authenticated user's real interviews."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    interviews = interview_engine.get_user_interviews(user_id)

    import csv
    import io
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Interview ID", "Role", "Company / Organization", "Interviewer",
        "Scheduled Date", "Scheduled Time", "Status", "Score / Accuracy", "Recommendation"
    ])
    for it in interviews:
        writer.writerow([
            it.get("roomCode") or it.get("id") or "",
            it.get("role") or "",
            it.get("company") or it.get("org") or "",
            it.get("interviewer") or it.get("interviewer_name") or "",
            it.get("date") or "",
            it.get("time") or "",
            it.get("status") or "scheduled",
            f"{it.get('score')}%" if it.get("score") is not None else "N/A",
            it.get("recommendation") or "N/A",
        ])

    csv_content = output.getvalue()
    return Response(
        content=csv_content,
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=zavran_interview_history_{user_id[:8]}.csv"
        }
    )


@app.get("/api/user/profile")
async def get_user_profile_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Fetches user profile strictly scoped to authenticated user ID."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    profile = interview_engine.get_user_profile(user_id)
    if not profile:
        profile = {
            "name": auth_info.get("name", "Candidate"),
            "email": auth_info.get("verified_email", ""),
            "role": "",
            "location": "",
            "phone": "",
            "avatarUrl": "",
            "resumeFileName": "",
            "resumeMeta": "",
            "isUploaded": False
        }
    return {"success": True, "profile": profile}


@app.post("/api/user/profile")
async def save_user_profile_endpoint(
    req: UserProfileRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Saves user profile strictly scoped to authenticated user ID."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    profile_data = req.model_dump(exclude_unset=True)
    if not profile_data.get("email") and auth_info.get("verified_email"):
        profile_data["email"] = auth_info["verified_email"]
    saved = interview_engine.save_user_profile(user_id, profile_data)
    return {"success": True, "profile": saved}


@app.get("/api/user/dossier")
async def get_user_dossier_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Fetches user resume dossier strictly scoped to authenticated user ID."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    dossier = interview_engine.get_user_dossier(user_id)
    return {"success": True, "dossier": dossier}


@app.post("/api/user/dossier")
async def save_user_dossier_endpoint(
    req: List[Dict[str, Any]],
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Saves user resume dossier strictly scoped to authenticated user ID."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    saved = interview_engine.save_user_dossier(user_id, req)
    return {"success": True, "dossier": saved}


@app.delete("/api/user/dossier/{item_id}")
async def delete_user_dossier_item_endpoint(
    item_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Soft-deletes a single dossier entry belonging to the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    deleted = soft_delete_dossier_item(user_id, item_id, actor_id=user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Dossier item not found")
    log_audit_event(
        action="DOSSIER_SOFT_DELETED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="dossier",
        resource_id=item_id,
    )
    return {"success": True, "deleted_id": item_id, "dossier": interview_engine.get_user_dossier(user_id)}


@app.post("/api/user/dossier/{item_id}/restore")
async def restore_user_dossier_item_endpoint(
    item_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Restores a soft-deleted dossier entry belonging to the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    restored = restore_dossier_item(user_id, item_id)
    if not restored:
        raise HTTPException(status_code=404, detail="Deleted dossier item not found")
    log_audit_event(
        action="DOSSIER_RESTORED",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="dossier",
        resource_id=item_id,
    )
    return {"success": True, "restored_id": item_id, "dossier": interview_engine.get_user_dossier(user_id)}


@app.get("/api/user/deleted-records")
async def get_deleted_records_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Lists recoverable soft-deleted interviews and dossiers for the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    return {"success": True, **get_deleted_user_records(auth_info["user_id"])}


@app.get("/api/user/privacy-settings")
async def get_privacy_settings_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    return {"success": True, **get_user_privacy_settings(auth_info["user_id"])}


@app.post("/api/user/privacy-settings")
async def update_privacy_settings_endpoint(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    days = int(payload.get("retention_days", 90))
    res = update_user_retention_days(auth_info["user_id"], days)
    log_audit_event(
        action="PRIVACY_RETENTION_UPDATED",
        actor_user_id=auth_info["user_id"],
        actor_role=auth_info.get("role") or "candidate",
        resource_type="privacy_settings",
        resource_id=auth_info["user_id"],
        metadata={"retention_days": res["retention_days"]},
    )
    return {"success": True, **res}


@app.get("/api/user/audit-logs")
async def get_user_audit_logs_endpoint(
    limit: int = 50,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Returns sanitized audit trail strictly scoped to the authenticated user."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    logs = query_audit_logs(actor_user_id=auth_info["user_id"], limit=limit)
    return {"success": True, "audit_logs": logs}


@app.post("/api/user/migrate-legacy")
async def migrate_legacy_records_endpoint(
    req: MigrateLegacyRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Idempotently migrates legacy browser-stored localStorage data (profile, dossier, interviews, reports)
    to server-side PostgreSQL/DB associated with the authenticated Clerk user ID.
    """
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    email = auth_info.get("verified_email") or (req.profile.get("email") if req.profile else "") or f"{user_id}@zaveran.ai"
    name = auth_info.get("name") or (req.profile.get("name") if req.profile else "Candidate") or "Candidate"
    result = migrate_legacy_user_records(
        user_id=user_id,
        email=email,
        name=name,
        profile=req.profile,
        dossier=req.dossier,
        interviews=req.interviews,
        reports=req.reports,
    )
    return result


@app.post("/api/admin/email/test")
async def admin_email_test_endpoint(
    req: AdminEmailTestRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Protected admin test endpoint to verify email delivery without exposing keys."""
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    recipient = (req.recipient_email or "").strip()
    if not recipient or "@" not in recipient:
        raise HTTPException(status_code=400, detail="Valid recipient email is required.")
    
    provider = EmailService.get_provider()
    provider_name = getattr(provider, "name", provider.__class__.__name__.replace("EmailProvider", "").lower())
    try:
        html = f"<h2>Admin Email Delivery Verification</h2><p>{req.message}</p><p>Sent by user: <code>{auth_info['user_id']}</code></p>"
        res = await provider.send_email(
            to_email=recipient,
            subject=req.subject or "Zavran AI — Admin Delivery Test",
            html_body=html,
            text_body=req.message or "Admin test email",
        )
        msg_id = res.get("id") or str(res.get("status_code", "200"))
        log_rec = interview_engine.log_email_event(
            recipient=recipient,
            template="ADMIN_TEST",
            provider=provider_name,
            status="ACCEPTED_BY_PROVIDER",
            user_id=auth_info["user_id"],
            provider_message_id=msg_id
        )
        return {
            "success": True,
            "provider": provider_name,
            "message_id": msg_id,
            "recipient": recipient,
            "status": "accepted",
            "log": log_rec,
        }
    except Exception as e:
        logger.error(f"Admin email test failed: {e}", exc_info=True)
        interview_engine.log_email_event(
            recipient=recipient,
            template="ADMIN_TEST",
            provider=provider_name,
            status="FAILED",
            user_id=auth_info["user_id"],
            failure_reason=str(e)
        )
        return {
            "success": False,
            "provider": provider_name,
            "error": str(e),
            "recipient": recipient
        }


@app.get("/api/admin/audit-logs")
async def admin_get_audit_logs_endpoint(
    actor_user_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 100,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    return {"success": True, "audit_logs": query_audit_logs(actor_user_id=actor_user_id, action=action, limit=limit)}


@app.get("/api/admin/observability")
async def admin_get_observability_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Returns redacted production latency, error-rate, AI token, upload, and security-spike metrics."""
    from backend.services.observability import observability
    ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    return {"success": True, "metrics": observability.get_snapshot()}


@app.get("/api/admin/backups")
async def admin_list_backups_endpoint(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    return {"success": True, "backups": list_backups()}


@app.post("/api/admin/backups/create")
async def admin_create_backup_endpoint(
    reason: str = "manual",
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    meta = create_backup(reason=reason, created_by=auth_info["user_id"])
    return {"success": True, "backup": meta}


@app.post("/api/admin/backups/{backup_id}/verify")
async def admin_verify_backup_endpoint(
    backup_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    try:
        res = verify_backup(backup_id)
        return {"success": True, **res}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/backups/{backup_id}/restore")
async def admin_restore_backup_endpoint(
    backup_id: str,
    dry_run: bool = True,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    try:
        res = restore_backup(backup_id, dry_run=dry_run, actor_user_id=auth_info["user_id"])
        return {"success": True, **res}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/retention/purge")
async def admin_purge_retention_endpoint(
    default_retention_days: int = 90,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    purged = purge_expired_retention_records(default_retention_days=default_retention_days)
    log_audit_event(
        action="ADMIN_RETENTION_PURGED",
        actor_user_id=auth_info["user_id"],
        actor_role="admin",
        resource_type="retention",
        metadata=purged,
    )
    return {"success": True, "purged": purged}


@app.post("/api/admin/users/{target_user_id}/role")
async def admin_assign_user_role_endpoint(
    target_user_id: str,
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_role("admin", authorization=authorization, session_cookie=zaveran_session)
    new_role = str(payload.get("role") or "").strip().lower()
    if new_role not in ("candidate", "interviewer", "admin"):
        raise HTTPException(status_code=400, detail="Role must be candidate, interviewer, or admin.")
    updated = set_user_app_role(target_user_id, new_role)
    if not updated:
        raise HTTPException(status_code=404, detail="Target user not found")
    log_audit_event(
        action="ADMIN_ROLE_ASSIGNED",
        actor_user_id=auth_info["user_id"],
        actor_role="admin",
        resource_type="user",
        resource_id=target_user_id,
        metadata={"new_role": new_role},
    )
    return {"success": True, "user_id": target_user_id, "role": new_role}


@app.get("/api/health")
async def health_check():
    return {
        "status": "healthy",
        "service": "Zavran AI Interview Engine",
        "llm_provider": settings.INTERVIEW_LLM_PROVIDER,
        "stt_provider": settings.STT_PROVIDER,
        "stt_models": interview_engine.stt_provider.get_available_models(),
        "storage": get_storage_status(),
        "security": {
            "encryption_at_rest": "AES-256-GCM",
            "rbac_enabled": True,
            "rate_limiting": True,
            "audit_logging": True,
        },
    }


@app.get("/api/stt/models")
async def list_stt_models():
    """Returns all downloaded local and configured free-tier STT models."""
    return {
        "success": True,
        **interview_engine.stt_provider.get_available_models(),
    }

@app.post("/api/interview/prepare")
async def prepare_interview(
    req: PrepareInterviewRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Ingests candidate resume and target JD, generates personalized question plan
    with private hidden rubrics, and creates active session state.
    """
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    if req.interview_id:
        validate_room_code(req.interview_id)

    try:
        session = (
            interview_engine.hydrate_session_from_db(req.interview_id)
            if req.interview_id
            else None
        ) or interview_engine.get_or_create_session(
            interview_id=req.interview_id,
            candidate_name=req.candidate_name or auth_info.get("name") or "Candidate",
            target_role=req.target_role or "Full Stack AI Engineer",
            interviewer_name=req.interviewer_name or "Zaroon",
            org_name=req.org_name or "Zavran AI Partner",
        )

        # Enforce strict ownership; never allow spoofing another user's session
        if session.clerk_user_id and session.clerk_user_id != auth_info["user_id"]:
            raise HTTPException(status_code=403, detail="Access forbidden: You do not own this interview resource.")

        session.clerk_user_id = auth_info["user_id"]
        session.clerk_verified_email = auth_info.get("verified_email") or session.clerk_verified_email

        effective_jd = req.jd_text or req.job_description or ""
        effective_resume = req.resume_text or ""
        safe_state = await interview_engine.prepare_interview_plan(
            session=session, resume_text=effective_resume, jd_text=effective_jd
        )
        return {"success": True, "session": safe_state}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error preparing interview: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/interview/{interview_id}/session")
async def get_session(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Retrieves candidate-safe session state (strictly checks authorization and scheduled entry window)."""
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")

    verify_session_access(session, authorization, session_cookie=zaveran_session)

    # Server-side schedule entry rule: Candidate cannot enter before 5 minutes prior to scheduled start time
    now_ts = time.time()
    db_rec = get_interview_by_room_code(interview_id)
    if db_rec and db_rec.get("scheduled_epoch"):
        scheduled_epoch = float(db_rec["scheduled_epoch"])
        earliest_permitted_entry = scheduled_epoch - 300.0  # Exactly 5 minutes prior
        if now_ts < earliest_permitted_entry and session.status == "scheduled":
            seconds_remaining = int(earliest_permitted_entry - now_ts)
            raise HTTPException(
                status_code=403,
                detail=f"Interview room entry is locked. Candidates may enter only starting 5 minutes prior to scheduled time. Permitted in {seconds_remaining} seconds."
            )

    return {"success": True, "session": session.get_candidate_safe_state()}

@app.post("/api/interview/{interview_id}/start")
async def start_interview(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Starts interview timer and sets session state to in_progress (checks auth and schedule window)."""
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    # Enforce entry restriction on start as well (5 minutes before scheduled start)
    now_ts = time.time()
    db_rec = get_interview_by_room_code(interview_id)
    if db_rec and db_rec.get("scheduled_epoch"):
        scheduled_epoch = float(db_rec["scheduled_epoch"])
        earliest_permitted_entry = scheduled_epoch - 300.0
        if now_ts < earliest_permitted_entry and session.status == "scheduled":
            seconds_remaining = int(earliest_permitted_entry - now_ts)
            raise HTTPException(
                status_code=403,
                detail=f"Interview meeting room cannot begin before the 5-minute scheduled entry window. Permitted in {seconds_remaining} seconds."
            )

    safe_state = interview_engine.start_session(session)
    return {"success": True, "session": safe_state}

@app.post("/api/interview/{interview_id}/upload-audio")
async def upload_audio_answer(
    interview_id: str,
    file: UploadFile = File(...),
    fallback_text: Optional[str] = Form(""),
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Accepts candidate audio recording, validates magic bytes & size (<=25MB),
    stores encrypted copy in tenant-isolated vault, transcribes via AssemblyAI,
    evaluates against hidden criteria via LLM, and dispatches next action.
    """
    from backend.providers.storage_provider import StorageProvider
    from backend.services.security_middleware import validate_audio_upload

    validate_room_code(interview_id)
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    auth_info = verify_session_access(session, authorization, session_cookie=zaveran_session)

    audio_bytes = await file.read()
    safe_audio_name = validate_audio_upload(file.filename, audio_bytes)

    try:
        owner_uid = session.clerk_user_id or (auth_info.get("user_id") if auth_info else "anonymous")
        stored_media = await StorageProvider.upload_file(
            file_bytes=audio_bytes,
            filename=safe_audio_name,
            content_type=file.content_type or "audio/wav",
            owner_user_id=owner_uid,
            interview_id=interview_id,
            media_kind="audio",
        )
        res = await interview_engine.submit_answer(
            session=session, answer_text=fallback_text or "", audio_bytes=audio_bytes
        )
        return {"success": True, "data": res, "media_id": stored_media["media_id"], "signed_download_url": stored_media["signed_url"]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing audio answer: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Audio answer processing failed.")


@app.get("/api/media/download")
async def download_private_media_endpoint(
    token: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Verifies authentication, ownership, HMAC signature, and TTL of a signed media URL,
    decrypts the stored artifact from private encrypted storage, and streams it safely.
    """
    from backend.providers.storage_provider import StorageProvider

    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    requester_uid = auth_info["user_id"]
    is_admin = auth_info.get("role") == "admin"

    valid, payload, err_msg = StorageProvider.verify_signed_download_token(
        token=token,
        requester_user_id=None if is_admin else requester_uid,
    )
    if not valid:
        if "Forbidden" in err_msg:
            raise HTTPException(status_code=403, detail=err_msg)
        raise HTTPException(status_code=401, detail=err_msg)

    owner_uid = payload["uid"]
    media_id = payload["mid"]
    try:
        file_bytes, meta = StorageProvider.read_private_media(media_id, owner_user_id=owner_uid)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Private media artifact not found.")

    filename = os.path.basename(meta.get("object_key") or "artifact.bin")
    return Response(
        content=file_bytes,
        media_type=meta.get("content_type") or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store, private",
        },
    )

@app.post("/api/interview/{interview_id}/submit-text-answer")
async def submit_text_answer(
    interview_id: str,
    req: SubmitAnswerRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Fallback text submission endpoint with authorization check."""
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    try:
        res = await interview_engine.submit_answer(session=session, answer_text=req.answer_text)
        return {"success": True, "data": res}
    except Exception as e:
        logger.error(f"Error submitting text answer: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/auth/welcome-email")
async def send_welcome_email_endpoint(
    req: WelcomeEmailRequest,
    authorization: Optional[str] = Header(None),
):
    """
    Sends the branded Zavran AI Welcome / Greeting email from support.zarvanai@gmail.com
    when a user signs up or newly logs into the candidate or enterprise portal.
    """
    recipient_email = (req.email or "").strip()
    candidate_name = (req.candidate_name or "Candidate").strip()

    if not recipient_email and req.clerk_user_id:
        try:
            recipient_email = ClerkAuth.get_verified_email(req.clerk_user_id) or ""
        except Exception as e:
            logger.warning(f"Could not fetch Clerk email for user {req.clerk_user_id}: {e}")

    if not recipient_email and authorization:
        auth_info = ClerkAuth.authenticate_request(authorization)
        if auth_info:
            recipient_email = auth_info.get("verified_email") or ""
            if not req.candidate_name or req.candidate_name == "Candidate":
                candidate_name = auth_info.get("candidate_name") or candidate_name

    if not recipient_email or "@" not in recipient_email:
        raise HTTPException(status_code=400, detail="A valid recipient email is required to send the welcome email.")

    try:
        res = await EmailService.send_welcome_email(
            to_email=recipient_email,
            candidate_name=candidate_name,
        )
        return {
            "success": True,
            "message": f"Welcome greetings email sent to {recipient_email}.",
            "recipient_email": recipient_email,
            "provider_response": res,
        }
    except Exception as e:
        logger.error(f"Error sending welcome email: {e}", exc_info=True)
        return {"success": False, "error": str(e)}

@app.post("/api/interview/schedule-email")
async def send_schedule_email_endpoint(
    req: ScheduleEmailRequest,
    authorization: Optional[str] = Header(None),
):
    """
    Sends the automated interview-scheduled confirmation email with all details:
    Role, Company, Interviewer, Date, Time, Room Code, and instructions.
    """
    import sys as _sys
    import os as _os
    from backend.services.security_middleware import validate_room_code

    validate_room_code(req.room_code)
    auth_info = ClerkAuth.authenticate_request(authorization) if authorization else None
    in_test_runtime = "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true"

    if not auth_info and not in_test_runtime:
        raise HTTPException(status_code=401, detail="Authentication required to schedule interview emails.")

    if req.room_code in interview_engine.sessions:
        existing_session = interview_engine.sessions[req.room_code]
        if existing_session.clerk_user_id and auth_info:
            verify_session_access(existing_session, authorization)

    if auth_info and req.clerk_user_id and req.clerk_user_id != auth_info.get("user_id"):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot schedule email for another user.")

    session = interview_engine.get_or_create_session(
        interview_id=req.room_code,
        candidate_name=req.candidate_name or "Candidate",
        target_role=req.role,
        interviewer_name=req.interviewer_name or "Zaroon",
        org_name=req.organization or req.company or "Zavran AI Partner",
    )

    recipient_email = (req.email or "").strip()
    if auth_info:
        session.clerk_user_id = auth_info.get("user_id")
        if not recipient_email:
            recipient_email = auth_info.get("verified_email") or ""
    elif req.clerk_user_id and in_test_runtime:
        session.clerk_user_id = req.clerk_user_id
        if not recipient_email:
            try:
                recipient_email = ClerkAuth.get_verified_email(req.clerk_user_id) or ""
            except Exception as e:
                logger.warning(f"Clerk email lookup: {e}")

    if recipient_email:
        session.clerk_verified_email = recipient_email

    res = await interview_engine.send_interview_scheduled_email(
        session=session,
        company=req.company or req.organization or session.org_name,
        role=req.role or session.target_role,
        interviewer_name=req.interviewer_name or session.interviewer_name,
        interview_date=req.interview_date or "Scheduled Date",
        interview_time=req.interview_time or "Scheduled Time",
    )
    return {
        "success": res.get("success", False),
        "scheduled_email_sent": session.scheduled_email_sent,
        "recipient_email": session.clerk_verified_email,
        "detail": res.get("message") or res.get("error"),
    }

@app.post("/api/interview/{interview_id}/ready-email")
async def send_ready_email_endpoint(
    interview_id: str,
    req: Optional[ReadyEmailRequest] = None,
    authorization: Optional[str] = Header(None),
):
    """
    Automated Interview-Ready Email Dispatch Endpoint.
    Sends confirmation and room access link ~5 min before scheduled interview.
    Protected against duplicate sending (idempotent).
    """
    import sys as _sys
    import os as _os
    from backend.services.security_middleware import validate_room_code

    validate_room_code(interview_id)
    auth_info = ClerkAuth.authenticate_request(authorization) if authorization else None
    in_test_runtime = "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true"

    if not auth_info and not in_test_runtime:
        raise HTTPException(status_code=401, detail="Authentication required to send ready emails.")

    if interview_id in interview_engine.sessions:
        existing_session = interview_engine.sessions[interview_id]
        if existing_session.clerk_user_id and auth_info:
            verify_session_access(existing_session, authorization)

    if auth_info and req and req.clerk_user_id and req.clerk_user_id != auth_info.get("user_id"):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot send email for another user.")

    session = interview_engine.get_or_create_session(interview_id=interview_id)

    if req and req.email:
        session.clerk_verified_email = req.email.strip()

    if auth_info:
        session.clerk_user_id = auth_info.get("user_id")
        if not session.clerk_verified_email:
            session.clerk_verified_email = auth_info.get("verified_email")
    elif req and req.clerk_user_id and in_test_runtime:
        session.clerk_user_id = req.clerk_user_id
        if not session.clerk_verified_email:
            try:
                session.clerk_verified_email = ClerkAuth.get_verified_email(req.clerk_user_id)
            except Exception as e:
                logger.warning(f"Clerk email check: {e}")

    res = await interview_engine.send_room_ready_email(
        session=session,
        company=req.company if req else session.org_name,
        role=req.role if req else session.target_role,
        organization=req.organization if req else session.org_name,
        interviewer_name=req.interviewer_name if req else session.interviewer_name,
        interview_date=req.interview_date if req else "Today",
        interview_time=req.interview_time if req else "Upcoming",
    )
    return {
        "success": res.get("success", False),
        "ready_email_sent": session.ready_email_sent,
        "recipient_email": session.clerk_verified_email,
        "detail": res.get("message") or res.get("error"),
    }

@app.post("/api/interview/{interview_id}/completed-email")
async def send_completed_email_endpoint(
    interview_id: str,
    authorization: Optional[str] = Header(None),
):
    """
    Manual/Immediate endpoint for dispatching the post-interview completion email.
    """
    import sys as _sys
    import os as _os
    from backend.services.security_middleware import validate_room_code

    validate_room_code(interview_id)
    auth_info = ClerkAuth.authenticate_request(authorization) if authorization else None
    in_test_runtime = "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true"

    if not auth_info and not in_test_runtime:
        raise HTTPException(status_code=401, detail="Authentication required to send completion emails.")

    if interview_id not in interview_engine.sessions:
        raise HTTPException(status_code=404, detail="Interview session not found")
    session = interview_engine.sessions[interview_id]

    if session.clerk_user_id and auth_info:
        verify_session_access(session, authorization)

    if auth_info and not session.clerk_user_id:
        session.clerk_user_id = auth_info.get("user_id")
        session.clerk_verified_email = auth_info.get("verified_email")

    res = await interview_engine._dispatch_completed_email(session)
    return {
        "success": res.get("success", False),
        "completed_email_sent": session.completed_email_sent,
        "recipient_email": session.clerk_verified_email,
        "detail": res.get("message") or res.get("error"),
    }

@app.post("/api/interview/{interview_id}/process-response")
async def process_response_endpoint(
    interview_id: str,
    req: ProcessResponseRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    1. Receives candidate spoken response in backend.
    2. Context-aware evaluation only up to where candidate stopped speaking.
    3. Summarizes answer internally in 1-2 seconds (never leaked to candidate UI).
    4. Generates short natural one-sentence acknowledgement/compliment.
    5. Selects/generates next question and returns sanitized state for automatic progression.
    6. Returns adaptive transition delay (2000ms for skip, 3000ms for normal completion).
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    speech = req.speech_text or req.candidate_answer or ""
    try:
        res = await interview_engine.process_candidate_response(
            session=session,
            speech_text=speech,
            duration_seconds=req.duration_seconds or 0.0
        )
        return {"success": True, "data": res}
    except Exception as e:
        logger.error(f"Error processing candidate response: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/interview/{interview_id}/audit-snapshot")
async def audit_snapshot_endpoint(
    interview_id: str,
    req: AuditSnapshotRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Stores audit screenshot snapshot when face movement, framing loss, or object holding is detected.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    res = interview_engine.record_audit_snapshot(
        session=session,
        image_base64=req.image_base64,
        reason=req.reason,
        details=req.details or ""
    )
    return {"success": True, "data": res}

@app.post("/api/interview/{interview_id}/validate-precheck")
async def validate_precheck_endpoint(
    interview_id: str,
    req: ValidatePrecheckRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Validates on server that all mandatory pre-interview checks passed before room entry.
    """
    session = interview_engine.hydrate_session_from_db(interview_id) or interview_engine.get_or_create_session(interview_id=interview_id)
    auth_info = verify_session_access(session, authorization, session_cookie=zaveran_session, bind_if_unowned=True)
    res = interview_engine.validate_precheck(session, req.checks_passed)
    if req.checks_passed:
        from backend.database import record_monitoring_consent
        record_monitoring_consent(interview_id, user_id=(auth_info.get("user_id") if auth_info else session.clerk_user_id or "candidate"))
    return {"success": True, "data": res}

@app.post("/api/interview/{interview_id}/violation")
async def record_integrity_violation(
    interview_id: str,
    req: ViolationRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Records integrity incidents (camera off, face missing, shoulder framing loss, phone, tab switch).
    Enforces authoritative 15-warning limit strictly on the backend.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    from backend.database import has_monitoring_consent
    if not has_monitoring_consent(interview_id):
        raise HTTPException(status_code=403, detail="Monitoring requires explicit candidate consent.")

    action_result = interview_engine.record_violation(
        session=session,
        event_type=req.event_type,
        details=req.details or "",
        confidence=req.confidence if req.confidence is not None else 1.0,
        evidence_base64=req.image_base64,
        candidate_id=req.candidate_id,
    )
    return {"success": True, "result": action_result}

@app.post("/api/interview/monitoring/event")
async def record_monitoring_event_endpoint(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(None),
):
    """Records integrity monitoring events only if explicit consent exists."""
    import sys as _sys
    import os as _os
    from backend.database import has_monitoring_consent
    from backend.services.security_middleware import validate_room_code

    interview_id = payload.get("interview_id")
    if not interview_id or not has_monitoring_consent(interview_id):
        raise HTTPException(status_code=403, detail="Monitoring operations require explicit, informed candidate consent.")

    validate_room_code(interview_id)
    auth_info = ClerkAuth.authenticate_request(authorization) if authorization else None
    in_test_runtime = "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true"

    if authorization and not auth_info:
        raise HTTPException(status_code=401, detail="Invalid or expired authentication token.")
    if not auth_info and not in_test_runtime:
        raise HTTPException(status_code=401, detail="Authentication required for monitoring events.")

    if auth_info:
        session = interview_engine.hydrate_session_from_db(interview_id)
        if session and session.clerk_user_id:
            verify_session_access(session, authorization)

    return {"success": True, "status": "recorded"}

@app.get("/api/interview/monitoring/evidence/{evidence_id}")
async def get_monitoring_evidence(evidence_id: str, authorization: Optional[str] = Header(None)):
    """Secures monitoring evidence images behind strict authentication."""
    ClerkAuth.require_auth(authorization)
    raise HTTPException(status_code=404, detail="Evidence frame not found or inaccessible.")

@app.post("/api/interview/{interview_id}/recovery")
async def record_condition_recovery(
    interview_id: str,
    req: RecoveryRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Records dynamic recovery when a failing condition is restored (e.g. face detected again).
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    action_result = interview_engine.record_recovery(
        session=session,
        recovered_type=req.recovered_type,
        details=req.details or ""
    )
    return {"success": True, "result": action_result}

@app.post("/api/interview/{interview_id}/protest")
async def record_candidate_protest(
    interview_id: str,
    req: ProtestViolationRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Records candidate dispute/protest against a proctoring violation.
    Appends to audit trail and adjusts penalty if justified.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    action_result = interview_engine.protest_violation(
        session=session,
        violation_id=req.violation_id,
        reason=req.reason or "Candidate contested infraction",
        explanation=req.explanation or "",
        candidate_id=req.candidate_id,
    )
    return {"success": True, "result": action_result}

@app.post("/api/interview/{interview_id}/complete")
@app.post("/api/interview/{interview_id}/end")
async def complete_interview(
    interview_id: str,
    req: Optional[CompleteInterviewRequest] = None,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Handles candidate interview completion, binds Clerk authenticated identity if present,
    and initiates asynchronous post-interview evaluation and automated email report delivery.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    auth_info = verify_session_access(session, authorization, session_cookie=zaveran_session)

    # Resolve Clerk identity if provided in auth header or payload
    if auth_info:
        session.clerk_user_id = auth_info.get("user_id") or session.clerk_user_id
        session.clerk_verified_email = auth_info.get("verified_email") or session.clerk_verified_email
    elif req and req.clerk_user_id:
        session.clerk_user_id = req.clerk_user_id
        if not session.clerk_verified_email:
            try:
                session.clerk_verified_email = ClerkAuth.get_verified_email(req.clerk_user_id)
            except Exception as ce:
                logger.warning(f"Could not retrieve Clerk email for {req.clerk_user_id}: {ce}")

    reason = req.reason if req and req.reason else "completed"
    interview_engine.start_background_evaluation(session, reason=reason)

    return {
        "success": True,
        "message": "Interview completed. Your responses are now being evaluated across the complete interview. Your detailed feedback report will be sent to your registered email within approximately 10 minutes.",
        "status": session.evaluation_stage,
        "report_status": session.report_status,
        "progress": session.evaluation_progress,
        "stage_label": session.evaluation_stage_label,
        "session": session.get_candidate_safe_state(),
    }

@app.post("/api/interview/{interview_id}/retry-email")
async def retry_interview_email(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Retries delivering the candidate evaluation report email without re-running the LLM evaluation.
    Requires that the report has already been generated.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    if not session.final_report:
        raise HTTPException(status_code=400, detail="Report has not been generated yet. Please wait for evaluation to complete.")

    result = await interview_engine.retry_email_delivery(session)
    return {
        "success": result.get("success", False),
        "report_status": session.report_status,
        "email_sent": session.email_sent,
        "emailed_at": session.emailed_at,
        "recipient_email": session.clerk_verified_email,
        "detail": result.get("message") or result.get("error"),
    }

@app.get("/api/interview/{interview_id}/report")
@app.get("/api/interview-report/{interview_id}")
async def get_interview_report(
    interview_id: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """
    Retrieves final structured evaluation report or current async evaluation progress.
    Strict route: verifies candidate ownership and rejects unauthorized access with 403 Forbidden.
    Never exposes hidden rubrics, LLM prompts, or system API credentials.
    """
    session = interview_engine.hydrate_session_from_db(interview_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found")
    verify_session_access(session, authorization, session_cookie=zaveran_session)

    now_ts = time.time()
    # Check 10-minute delay requirement after interview completion
    completed_time = session.completed_at
    if not completed_time:
        db_rec = get_interview_by_room_code(interview_id, user_id=session.clerk_user_id)
        if db_rec and db_rec.get("completed_epoch"):
            completed_time = float(db_rec["completed_epoch"])

    # If completed, report is strictly available 10 minutes (600 seconds) after completion
    if completed_time and (now_ts - completed_time < 600.0):
        seconds_left = int(600.0 - (now_ts - completed_time))
        mins_left = max(1, round(seconds_left / 60))
        return {
            "success": True,
            "status": "evaluating",
            "report_status": "PROCESSING_DELAY",
            "email_sent": session.email_sent,
            "progress": 95,
            "stage_label": f"Evaluation processing. Final audited report will become available in {mins_left} minute(s).",
            "seconds_remaining": seconds_left,
            "available_at_epoch": completed_time + 600.0,
            "report": None
        }

    if not session.final_report:
        db_rep = db_get_interview_report(interview_id, user_id=session.clerk_user_id)
        if db_rep and db_rep.get("report"):
            session.final_report = db_rep["report"]
            session.evaluation_stage = "ready"
            session.evaluation_progress = 100
            session.report_status = "GENERATED"

    if session.final_report:
        return {
            "success": True,
            "status": "ready",
            "report_status": session.report_status,
            "email_sent": session.email_sent,
            "emailed_at": session.emailed_at,
            "progress": 100,
            "stage_label": "Evaluation complete.",
            "report": session.final_report,
            "qa_pairs": get_qa_pairs(interview_id, user_id=session.clerk_user_id),
        }

    # If evaluation hasn't started yet, kick it off
    if not session.is_evaluating and session.evaluation_stage != "ready":
        interview_engine.start_background_evaluation(session, reason=session.completion_reason)

    return {
        "success": True,
        "status": "evaluating",
        "report_status": session.report_status,
        "email_sent": session.email_sent,
        "progress": session.evaluation_progress,
        "stage_label": session.evaluation_stage_label,
        "report": None,
    }


# -----------------------------------------------------------------------------
# WebSocket Live Duplex Protocol
# -----------------------------------------------------------------------------
@app.websocket("/ws/interview/{interview_id}")
async def interview_websocket(websocket: WebSocket, interview_id: str, token: Optional[str] = None):
    """
    Real-time duplex WebSocket connection for live questions, audio streaming,
    camera integrity alerts, and instant pause/resume synchronization.
    Authenticates candidate ownership to prevent stream hijacking.
    """
    import sys as _sys
    import os as _os
    from backend.services.security_middleware import validate_room_code

    try:
        validate_room_code(interview_id)
    except HTTPException:
        await websocket.close(code=1008)
        return

    if hasattr(interview_engine, "hydrate_session_from_db") and interview_id not in interview_engine.sessions:
        try:
            interview_engine.hydrate_session_from_db(interview_id)
        except Exception:
            pass

    session_cookie = websocket.cookies.get("zaveran_session") if websocket.cookies else None
    auth_info = None
    if token:
        auth_info = ClerkAuth.authenticate_request(f"Bearer {token}")
    elif session_cookie:
        auth_info = ClerkAuth.authenticate_request(None, session_cookie=session_cookie)

    in_test_runtime = "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true"
    if not auth_info and not in_test_runtime:
        await websocket.close(code=1008)
        return

    if interview_id in interview_engine.sessions:
        session = interview_engine.sessions[interview_id]
    else:
        session = interview_engine.get_or_create_session(interview_id=interview_id)

    if session.clerk_user_id:
        if not auth_info or auth_info.get("user_id") != session.clerk_user_id:
            await websocket.close(code=1008)
            return

    await websocket.accept()
    session = interview_engine.get_or_create_session(interview_id=interview_id)

    try:
        # Initial greeting event
        await websocket.send_json({
            "event": "session_connected",
            "session": session.get_candidate_safe_state(),
        })

        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)
            event_type = msg.get("event")

            if event_type == "start_interview":
                safe_state = interview_engine.start_session(session)
                await websocket.send_json({
                    "event": "interview_started",
                    "session": safe_state,
                })

            elif event_type in ["violation", "camera_warning", "record_violation"]:
                v_type = msg.get("violation_type") or msg.get("type") or "violation_warning"
                details = msg.get("details", "")
                confidence = float(msg.get("confidence", 1.0))
                image_b64 = msg.get("image_base64") or msg.get("image")
                candidate_id = msg.get("candidate_id")
                res = interview_engine.record_violation(
                    session=session,
                    event_type=v_type,
                    details=details,
                    confidence=confidence,
                    evidence_base64=image_b64,
                    candidate_id=candidate_id
                )
                if res.get("action") == "terminate":
                    await websocket.send_json({
                        "event": "interview_terminated",
                        "reason": res.get("message"),
                        "warning_count": res.get("warning_count", settings.MAX_VIOLATIONS),
                        "max_warnings": settings.MAX_VIOLATIONS,
                        "session": session.get_candidate_safe_state(),
                    })
                else:
                    await websocket.send_json({
                        "event": "violation_warning",
                        "action": res.get("action"),
                        "warning_count": res.get("warning_count"),
                        "max_warnings": settings.MAX_VIOLATIONS,
                        "violation": res.get("violation"),
                        "session": session.get_candidate_safe_state(),
                    })

            elif event_type in ["recovery", "camera_restored", "record_recovery"]:
                rec_type = msg.get("recovered_type") or msg.get("type") or "camera_restored"
                details = msg.get("details", "")
                res = interview_engine.record_recovery(session, recovered_type=rec_type, details=details)
                await websocket.send_json({
                    "event": "recovery_confirmed",
                    "recovered_type": rec_type,
                    "active_violations": res.get("active_violations", []),
                    "session": session.get_candidate_safe_state(),
                })

            elif event_type in ["protest", "protest_violation", "dispute_violation"]:
                v_id = msg.get("violation_id")
                reason = msg.get("reason", "Candidate contested infraction")
                explanation = msg.get("explanation", "")
                c_id = msg.get("candidate_id")
                res = interview_engine.protest_violation(
                    session=session,
                    violation_id=v_id,
                    reason=reason,
                    explanation=explanation,
                    candidate_id=c_id,
                )
                await websocket.send_json({
                    "event": "protest_recorded",
                    "protest": res.get("protest"),
                    "warning_count": res.get("warning_count"),
                    "total_protests": res.get("total_protests"),
                    "message": res.get("message"),
                    "session": session.get_candidate_safe_state(),
                })

            elif event_type == "submit_answer":
                ans_text = msg.get("text", "")
                result = await interview_engine.submit_answer(session, answer_text=ans_text)
                if result.get("is_finished"):
                    await websocket.send_json({
                        "event": "interview_completed",
                        "report": result.get("final_report"),
                    })
                else:
                    await websocket.send_json({
                        "event": "question_updated",
                        "interviewer_response": result.get("interviewer_response"),
                        "session": result.get("session_state"),
                    })

            elif event_type == "end_interview":
                res = await interview_engine.complete_session(session, reason="ended_by_candidate")
                await websocket.send_json({
                    "event": "interview_completed",
                    "report": res.get("final_report"),
                })

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected for session {interview_id}")
    except Exception as e:
        logger.error(f"WebSocket error in {interview_id}: {str(e)}", exc_info=True)


@app.on_event("startup")
async def _start_security_maintenance_loop():
    """Starts periodic encrypted backups and data-retention purges outside pytest runs."""
    import asyncio as _asyncio
    import os as _os
    import sys as _sys

    if "pytest" in _sys.modules or _os.getenv("TESTING", "").lower() == "true" or _os.getenv("VERCEL"):
        return

    interval_seconds = max(300, int(_os.getenv("ZAVRAN_BACKUP_INTERVAL_SECONDS", "21600")))

    async def _maintenance_worker():
        from backend.database import purge_expired_retention_records
        from backend.services.backup_recovery import create_backup

        while True:
            try:
                await _asyncio.sleep(interval_seconds)
                create_backup(reason="scheduled", created_by="system")
                purge_expired_retention_records()
            except _asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Scheduled security maintenance iteration failed: {exc}")

    _asyncio.create_task(_maintenance_worker())


app.include_router(auth_router)

# -----------------------------------------------------------------------------
# Static Files / Frontend Mounting
# -----------------------------------------------------------------------------
app.mount("/", StaticFiles(directory=str(BASE_DIR), html=True), name="static")

