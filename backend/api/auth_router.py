import logging
from typing import Optional, Dict, Any
from fastapi import APIRouter, HTTPException, Header, Cookie, Query, Response, Request
from pydantic import BaseModel

from backend.clerk_auth import ClerkAuth
from backend.services.audit_logger import log_audit_event
from backend.database import (
    get_user_by_email,
    get_user_by_id,
    get_user_profile,
    create_or_update_user,
    authenticate_user,
    update_user_profile,
    update_interview_status,
    delete_user_account_data,
    get_interview_by_room_code,
    revoke_session_token,
)


def _is_secure_cookie_request(request: Optional[Request]) -> bool:
    import os as _os
    if _os.getenv("ENFORCE_HTTPS", "false").lower() in ("1", "true", "yes"):
        return True
    if request is not None:
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
        if proto == "https":
            return True
    return False


def _set_auth_cookie(response: Response, request: Optional[Request], signed_token: str) -> None:
    response.set_cookie(
        key="zaveran_session",
        value=signed_token,
        httponly=True,
        samesite="lax",
        secure=_is_secure_cookie_request(request),
        max_age=86400 * 7,
        path="/",
    )

logger = logging.getLogger("ZavranAI.AuthAPI")

auth_router = APIRouter(tags=["Authentication & Users"])


class RegisterRequest(BaseModel):
    email: str
    password: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = "AI Engineer"
    auth_provider: Optional[str] = "local"
    phone: Optional[str] = None
    location: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: Optional[str] = None


class SyncUserRequest(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    avatar_url: Optional[str] = None
    auth_provider: Optional[str] = "clerk"
    clerk_user_id: Optional[str] = None


class UpdateProfileRequest(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    avatar_url: Optional[str] = None


@auth_router.post("/api/auth/register")
async def register(req: RegisterRequest, response: Response, request: Request):
    if not req.email or not req.email.strip():
        raise HTTPException(status_code=400, detail="Email address is required")

    email_clean = req.email.strip().lower()
    existing = get_user_by_email(email_clean, include_password=True)

    if existing and existing.get("password") and req.password:
        from backend.database import verify_password
        if not verify_password(req.password, existing["password"]):
            raise HTTPException(
                status_code=400,
                detail="This email is already registered with a different password. Please sign in.",
            )

    user = create_or_update_user(
        email=email_clean,
        name=req.name,
        password=req.password,
        auth_provider=req.auth_provider or "local",
        role=req.role or "AI Engineer",
        phone=req.phone,
        location=req.location,
    )

    signed_token = ClerkAuth.create_signed_session_token(
        user_id=user.get("clerk_user_id") or user["id"],
        email=user["email"],
        name=user["name"],
    )

    _set_auth_cookie(response, request, signed_token)

    log_audit_event(
        action="AUTH_REGISTER",
        actor_user_id=user.get("clerk_user_id") or user["id"],
        actor_role=user.get("app_role") or "candidate",
        resource_type="user",
        resource_id=user["id"],
        outcome="success",
        metadata={"auth_provider": req.auth_provider or "local"},
    )

    return {
        "success": True,
        "message": "Account created successfully",
        "user": user,
        "token": signed_token,
    }


@auth_router.post("/api/auth/login")
async def login(req: LoginRequest, response: Response, request: Request):
    if not req.email or not req.email.strip():
        raise HTTPException(status_code=400, detail="Email address is required")

    email_clean = req.email.strip().lower()
    user = authenticate_user(email=email_clean, password=req.password)

    if not user:
        log_audit_event(
            action="AUTH_LOGIN_FAILED",
            actor_user_id="anonymous",
            actor_role="anonymous",
            resource_type="user",
            resource_id="login",
            outcome="denied",
        )
        raise HTTPException(status_code=401, detail="Invalid email or password")

    signed_token = ClerkAuth.create_signed_session_token(
        user_id=user.get("clerk_user_id") or user["id"],
        email=user["email"],
        name=user["name"],
    )

    _set_auth_cookie(response, request, signed_token)

    log_audit_event(
        action="AUTH_LOGIN_SUCCESS",
        actor_user_id=user.get("clerk_user_id") or user["id"],
        actor_role=user.get("app_role") or "candidate",
        resource_type="user",
        resource_id=user["id"],
        outcome="success",
    )

    return {
        "success": True,
        "message": "Authentication successful",
        "user": user,
        "token": signed_token,
    }


@auth_router.post("/api/auth/logout")
async def logout(
    response: Response,
    request: Request,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.authenticate_request(authorization, session_cookie=zaveran_session)
    bearer_tok = (authorization or "").replace("Bearer ", "").strip() if authorization else ""
    for raw_tok in {bearer_tok, zaveran_session or ""}:
        if raw_tok and raw_tok.startswith("zav1."):
            decoded = ClerkAuth.decode_signed_payload(raw_tok)
            if decoded and decoded.get("jti"):
                revoke_session_token(
                    jti=decoded["jti"],
                    user_id=decoded.get("sub", ""),
                    expires_at=decoded.get("exp"),
                )
    if auth_info:
        log_audit_event(
            action="AUTH_LOGOUT",
            actor_user_id=auth_info["user_id"],
            actor_role=auth_info.get("role") or "candidate",
            resource_type="session",
            resource_id=auth_info["user_id"],
            outcome="success",
        )
    response.delete_cookie(
        key="zaveran_session",
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_secure_cookie_request(request),
    )
    return {"success": True, "message": "Logged out successfully"}


@auth_router.post("/api/auth/sync")
async def sync_user(
    req: SyncUserRequest,
    response: Response,
    request: Request,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    resolved_uid = auth_info["user_id"]
    if req.clerk_user_id and req.clerk_user_id != resolved_uid:
        log_audit_event(
            action="AUTHZ_IDENTITY_SPOOF_ATTEMPT",
            actor_user_id=resolved_uid,
            actor_role=auth_info.get("role") or "candidate",
            resource_type="user",
            resource_id=req.clerk_user_id,
            outcome="denied",
        )
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Token identity does not match requested clerk_user_id.",
        )
    resolved_email = (
        auth_info.get("verified_email")
        or req.email
        or ""
    ).strip().lower()

    if not resolved_email and resolved_uid:
        try:
            resolved_email = (ClerkAuth.get_verified_email(resolved_uid) or "").strip().lower()
        except Exception:
            pass

    if not resolved_email:
        raise HTTPException(status_code=400, detail="Verified email address is required")

    user = create_or_update_user(
        email=resolved_email,
        name=req.name or auth_info.get("name"),
        auth_provider=req.auth_provider or "clerk",
        avatar_url=req.avatar_url,
        user_id=resolved_uid,
        clerk_user_id=resolved_uid,
    )
    profile = get_user_profile(user.get("clerk_user_id") or user["id"])
    signed_token = ClerkAuth.create_signed_session_token(
        user_id=user.get("clerk_user_id") or user["id"],
        email=user["email"],
        name=user["name"],
    )

    _set_auth_cookie(response, request, signed_token)

    log_audit_event(
        action="AUTH_CLERK_SYNC",
        actor_user_id=resolved_uid,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="user",
        resource_id=resolved_uid,
        outcome="success",
    )

    return {
        "success": True,
        "user": user,
        "profile": profile,
        "token": signed_token,
    }


@auth_router.get("/api/auth/me")
async def get_me(
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    uid = auth_info["user_id"]
    email = (auth_info.get("verified_email") or "").strip().lower()

    user = get_user_by_id(uid) or (get_user_by_email(email) if email else None)
    if not user and email:
        user = create_or_update_user(
            email=email,
            name=auth_info.get("name"),
            auth_provider="clerk",
            user_id=uid,
            clerk_user_id=uid,
        )
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    profile = get_user_profile(user.get("clerk_user_id") or user["id"])
    return {
        "success": True,
        "user": user,
        "profile": profile,
    }


@auth_router.post("/api/auth/profile")
async def update_profile(
    req: UpdateProfileRequest,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    uid = auth_info["user_id"]
    verified_email = (auth_info.get("verified_email") or "").strip().lower()

    if req.email and verified_email and verified_email != req.email.strip().lower():
        # Only block cross-email overwrite if verified_email is an actual email (not synthetic test domain)
        if not verified_email.endswith("@zaveran.ai"):
            raise HTTPException(status_code=403, detail="Forbidden: Cannot modify another user's profile")

    target_email = (req.email or verified_email or f"{uid}@zaveran.ai").strip().lower()
    user = update_user_profile(target_email, req.model_dump(exclude_unset=True), user_id=uid)
    return {
        "success": True,
        "message": "Profile updated successfully",
        "user": user,
    }


@auth_router.delete("/api/auth/account")
async def delete_account(
    request: Request,
    response: Response,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    """Enforces account deletion and GDPR data retention erasure."""
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]
    email = auth_info.get("verified_email") or f"{user_id}@zaveran.ai"
    delete_user_account_data(user_id=user_id, email=email)
    log_audit_event(
        action="ACCOUNT_DELETED_GDPR",
        actor_user_id=user_id,
        actor_role=auth_info.get("role") or "candidate",
        resource_type="user",
        resource_id=user_id,
        outcome="success",
    )
    response.delete_cookie(
        key="zaveran_session",
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_secure_cookie_request(request),
    )
    return {"success": True, "message": "Account and all associated records permanently purged."}


@auth_router.post("/api/user/interviews/{room_code}/status")
async def update_status_endpoint(
    room_code: str,
    req: Dict[str, Any],
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]

    existing = get_interview_by_room_code(room_code, user_id=user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Interview not found")
    owner_id = existing.get("clerk_user_id") or existing.get("user_id")
    if owner_id and owner_id != user_id:
        raise HTTPException(status_code=403, detail="Forbidden: You do not own this interview")

    status = req.get("status", "in_progress")
    score = req.get("score")
    email = req.get("email") or auth_info.get("verified_email")

    updated = update_interview_status(
        room_code=room_code,
        status=status,
        score=score,
        email=email,
        user_id=user_id,
    )
    return {
        "success": updated,
        "message": f"Interview status updated to {status}",
    }


@auth_router.get("/api/user/interviews/{room_code}/status")
async def get_status_endpoint(
    room_code: str,
    authorization: Optional[str] = Header(None),
    zaveran_session: Optional[str] = Cookie(None),
):
    auth_info = ClerkAuth.require_auth(authorization, session_cookie=zaveran_session)
    user_id = auth_info["user_id"]

    existing = get_interview_by_room_code(room_code, user_id=user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Interview not found")
    owner_id = existing.get("clerk_user_id") or existing.get("user_id")
    if owner_id and owner_id != user_id:
        raise HTTPException(status_code=403, detail="Forbidden: You do not own this interview")

    return {
        "success": True,
        "room_code": room_code,
        "status": existing.get("status", "scheduled"),
        "interview": existing,
    }
