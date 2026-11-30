import os
import sys
import hmac
import json
import time
import base64
import hashlib
import logging
import urllib.request
import urllib.error
from typing import Optional, Dict, Any

try:
    import jwt
    from jwt import PyJWKClient
except ImportError:
    jwt = None
    PyJWKClient = None

from backend.config import settings

logger = logging.getLogger("ZavranAI.ClerkAuth")

_JWK_CLIENT_CACHE: Dict[str, PyJWKClient] = {}
_CLERK_USER_CACHE: Dict[str, Dict[str, Any]] = {}
_CLERK_USER_CACHE_TTL = 120.0


def _is_test_runtime() -> bool:
    return (
        os.getenv("ZAVRAN_ALLOW_TEST_TOKENS", "").lower() in ("1", "true", "yes")
        or "pytest" in sys.modules
        or "unittest" in sys.modules
    )


def _resolve_role_from_env_or_claims(user_id: str, payload: Optional[Dict[str, Any]] = None) -> str:
    """Resolves application RBAC role ('candidate', 'interviewer', 'admin')."""
    if payload:
        for claim_key in ("app_role", "role"):
            val = payload.get(claim_key)
            if isinstance(val, str) and val.lower() in ("candidate", "interviewer", "admin"):
                return val.lower()
        pub_meta = payload.get("public_metadata") or {}
        if isinstance(pub_meta, dict):
            val = pub_meta.get("role") or pub_meta.get("app_role")
            if isinstance(val, str) and val.lower() in ("candidate", "interviewer", "admin"):
                return val.lower()

    admin_ids = {x.strip() for x in os.getenv("ZAVRAN_ADMIN_USER_IDS", "").split(",") if x.strip()}
    if user_id in admin_ids:
        return "admin"
    interviewer_ids = {x.strip() for x in os.getenv("ZAVRAN_INTERVIEWER_USER_IDS", "").split(",") if x.strip()}
    if user_id in interviewer_ids:
        return "interviewer"

    try:
        from backend.database import get_user_app_role
        db_role = get_user_app_role(user_id)
        if db_role in ("candidate", "interviewer", "admin"):
            return db_role
    except Exception:
        pass
    return "candidate"


def _get_signing_secret() -> str:
    secret = (
        settings.CLERK_SECRET_KEY
        or os.getenv("CLERK_SECRET_KEY")
        or settings.SUPABASE_SERVICE_ROLE_KEY
        or settings.SUPABASE_ANON_KEY
        or "zavran-dev-signing-secret"
    )
    return secret


class ClerkAuth:
    """
    Clerk Authentication Helper for backend session verification,
    JWKS cryptographic JWT verification, signed backend cookie tokens,
    user profile retrieval, and verified candidate email extraction.
    """
    BASE_URL = "https://api.clerk.com/v1"

    @classmethod
    def get_secret_key(cls) -> Optional[str]:
        return settings.CLERK_SECRET_KEY or os.getenv("CLERK_SECRET_KEY")

    @classmethod
    def get_publishable_key(cls) -> Optional[str]:
        return settings.CLERK_PUBLISHABLE_KEY or os.getenv("CLERK_PUBLISHABLE_KEY")

    @classmethod
    def get_clerk_issuer_domain(cls) -> Optional[str]:
        pk = cls.get_publishable_key() or ""
        parts = pk.split("_")
        if len(parts) < 3:
            return None
        encoded = parts[2]
        encoded += "=" * (-len(encoded) % 4)
        try:
            decoded = base64.b64decode(encoded).decode("utf-8", errors="ignore").strip().rstrip("$")
            if "." in decoded:
                return decoded
        except Exception:
            pass
        return None

    @classmethod
    def get_jwks_url(cls) -> Optional[str]:
        domain = cls.get_clerk_issuer_domain()
        if not domain:
            return None
        return f"https://{domain}/.well-known/jwks.json"

    @classmethod
    def _get_jwk_client(cls, jwks_url: str) -> PyJWKClient:
        if jwks_url not in _JWK_CLIENT_CACHE:
            _JWK_CLIENT_CACHE[jwks_url] = PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)
        return _JWK_CLIENT_CACHE[jwks_url]

    @classmethod
    def get_headers(cls) -> Dict[str, str]:
        key = cls.get_secret_key()
        if not key:
            raise ValueError("CLERK_SECRET_KEY is not configured in .env")
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "ZavranBackend/1.0"
        }

    @classmethod
    def extract_verified_email_from_user_obj(cls, user_obj: Dict[str, Any]) -> Optional[str]:
        """
        Parses Clerk User JSON object to find the verified primary email address.
        Enforces strict priority:
          1. Verified email matching primary_email_address_id
          2. Any verified email in email_addresses
          3. Primary email if verification block is absent
        """
        if not user_obj:
            return None

        primary_id = user_obj.get("primary_email_address_id")
        email_addresses = user_obj.get("email_addresses", [])

        for email_item in email_addresses:
            email_id = email_item.get("id")
            email_addr = email_item.get("email_address")
            verification = email_item.get("verification") or {}
            if email_id == primary_id and verification.get("status") == "verified":
                return email_addr

        for email_item in email_addresses:
            email_addr = email_item.get("email_address")
            verification = email_item.get("verification") or {}
            if verification.get("status") == "verified":
                return email_addr

        for email_item in email_addresses:
            if email_item.get("id") == primary_id:
                return email_item.get("email_address")

        return None

    @classmethod
    def get_user(cls, user_id: str) -> Optional[Dict[str, Any]]:
        """Fetch user data from Clerk REST API with short-lived in-memory cache."""
        if not user_id:
            return None
        cached = _CLERK_USER_CACHE.get(user_id)
        if cached and (time.time() - cached["ts"] < _CLERK_USER_CACHE_TTL):
            return cached["data"]

        key = cls.get_secret_key()
        if not key:
            logger.warning("CLERK_SECRET_KEY not set. Cannot fetch remote Clerk user.")
            return None

        url = f"{cls.BASE_URL}/users/{user_id}"
        try:
            req = urllib.request.Request(url, headers=cls.get_headers(), method="GET")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    _CLERK_USER_CACHE[user_id] = {"ts": time.time(), "data": data}
                    return data
        except urllib.error.HTTPError as e:
            logger.error(f"Error fetching Clerk user {user_id}: {e.code} - {e.read().decode('utf-8', errors='ignore')}")
        except Exception as e:
            logger.error(f"Unexpected error calling Clerk API: {e}")
        return None

    @classmethod
    def get_verified_email(cls, user_id: str) -> Optional[str]:
        """Authoritative backend retrieval of the verified email associated with a Clerk user."""
        user_obj = cls.get_user(user_id)
        if user_obj:
            return cls.extract_verified_email_from_user_obj(user_obj)
        return None

    @classmethod
    def verify_session_token(cls, session_token: str) -> Optional[Dict[str, Any]]:
        """Verify session token against Clerk API."""
        key = cls.get_secret_key()
        if not key:
            logger.warning("CLERK_SECRET_KEY not set. Cannot verify remote session.")
            return None

        url = f"{cls.BASE_URL}/sessions/{session_token}/verify"
        try:
            req = urllib.request.Request(url, headers=cls.get_headers(), method="POST", data=b"{}")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            logger.error(f"Clerk token verification failed: {e.code} - {e.read().decode('utf-8', errors='ignore')}")
        except Exception as e:
            logger.error(f"Unexpected error verifying token: {e}")
        return None

    @classmethod
    def create_signed_session_token(cls, user_id: str, email: str, name: str = "Candidate", ttl_seconds: int = 86400 * 7) -> str:
        """Issues an HMAC-SHA256 signed session token with unique jti for revocation support."""
        import uuid as _uuid
        now_ts = int(time.time())
        payload = {
            "sub": user_id,
            "email": (email or "").strip().lower(),
            "name": name or "Candidate",
            "jti": _uuid.uuid4().hex,
            "iat": now_ts,
            "exp": now_ts + ttl_seconds,
            "typ": "zavran_session",
        }
        payload_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("utf-8").rstrip("=")
        sig = hmac.new(_get_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")
        return f"zav1.{payload_b64}.{sig_b64}"

    @classmethod
    def decode_signed_payload(cls, token: str) -> Optional[Dict[str, Any]]:
        if not token or not token.startswith("zav1."):
            return None
        parts = token.split(".")
        if len(parts) != 3:
            return None
        _, payload_b64, sig_b64 = parts
        expected_sig = hmac.new(_get_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("utf-8").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            return json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except Exception:
            return None

    @classmethod
    def verify_signed_session_token(cls, token: str) -> Optional[Dict[str, Any]]:
        payload = cls.decode_signed_payload(token)
        if not payload:
            return None
        try:
            if payload.get("exp", 0) < time.time():
                return None
            jti = payload.get("jti")
            if jti:
                from backend.database import is_token_revoked
                if is_token_revoked(jti):
                    return None
            user_id = payload.get("sub")
            if not user_id:
                return None
            return {
                "user_id": user_id,
                "verified_email": payload.get("email"),
                "name": payload.get("name") or "Candidate",
                "role": _resolve_role_from_env_or_claims(user_id, payload),
                "jti": jti or "",
                "exp": payload.get("exp"),
                "session_id": f"zav_sess_{user_id}",
                "auth_method": "signed_session",
            }
        except Exception:
            return None

    @classmethod
    def verify_clerk_jwt(cls, token: str) -> Optional[Dict[str, Any]]:
        """
        Cryptographically verifies a Clerk session JWT using Clerk's JWKS endpoint.
        """
        jwks_url = cls.get_jwks_url()
        if jwks_url:
            try:
                jwk_client = cls._get_jwk_client(jwks_url)
                signing_key = jwk_client.get_signing_key_from_jwt(token)
                domain = cls.get_clerk_issuer_domain()
                payload = jwt.decode(
                    token,
                    signing_key.key,
                    algorithms=["RS256"],
                    issuer=f"https://{domain}" if domain else None,
                    options={"verify_aud": False},
                    leeway=60,
                )
                user_id = payload.get("sub") or payload.get("user_id")
                if not user_id:
                    return None
                email = payload.get("email") or payload.get("primary_email")
                name = payload.get("name") or payload.get("full_name")
                if not email and cls.get_secret_key():
                    user_obj = cls.get_user(user_id)
                    if user_obj:
                        email = cls.extract_verified_email_from_user_obj(user_obj)
                        if not name:
                            fn = user_obj.get("first_name") or ""
                            ln = user_obj.get("last_name") or ""
                            name = f"{fn} {ln}".strip() or None
                return {
                    "user_id": user_id,
                    "verified_email": email,
                    "name": name or "Candidate",
                    "role": _resolve_role_from_env_or_claims(user_id, payload),
                    "session_id": payload.get("sid") or payload.get("session_id"),
                    "auth_method": "clerk_jwt",
                    "raw_jwt": token,
                }
            except Exception as e:
                logger.warning(f"Clerk JWKS JWT verification failed: {e}")
                return None

        # Only in test environments without Clerk PK/JWKS, allow unverified test JWT decode
        if _is_test_runtime():
            try:
                payload = jwt.decode(token, options={"verify_signature": False})
                user_id = payload.get("sub") or payload.get("user_id")
                if user_id:
                    return {
                        "user_id": user_id,
                        "verified_email": payload.get("email") or payload.get("primary_email"),
                        "name": payload.get("name") or payload.get("full_name") or "Candidate",
                        "role": _resolve_role_from_env_or_claims(user_id, payload),
                        "session_id": payload.get("sid") or payload.get("session_id"),
                        "auth_method": "test_jwt",
                    }
            except Exception:
                pass
        return None

    @classmethod
    def authenticate_request(
        cls,
        auth_header: Optional[str] = None,
        session_cookie: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Authenticates an incoming request from Authorization Bearer header or HttpOnly session cookie.
        Returns dict with {user_id, verified_email, name, session_id} or None.
        """
        token = None
        if auth_header:
            parts = auth_header.strip().split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1].strip()
        if not token and session_cookie:
            token = session_cookie.strip()

        if not token:
            return None

        # 1. Signed Zavran session token (for local/email-password accounts & cookies)
        if token.startswith("zav1."):
            return cls.verify_signed_session_token(token)

        # 2. Clerk JWT Tokens (3 dot-separated segments)
        if token.count(".") == 2:
            return cls.verify_clerk_jwt(token)

        # 3. Clerk Session token lookup (`sess_...`)
        if token.startswith("sess_"):
            session_info = cls.verify_session_token(token)
            if session_info and session_info.get("user_id"):
                user_id = session_info["user_id"]
                user_obj = cls.get_user(user_id) or {}
                verified_email = cls.extract_verified_email_from_user_obj(user_obj)
                first_name = user_obj.get("first_name", "")
                last_name = user_obj.get("last_name", "")
                name = f"{first_name} {last_name}".strip() or "Candidate"
                return {
                    "user_id": user_id,
                    "verified_email": verified_email,
                    "name": name,
                    "role": _resolve_role_from_env_or_claims(user_id),
                    "session_id": session_info.get("id"),
                    "auth_method": "clerk_session",
                }
            return None

        # 4. Raw identifier tokens (`user_...`, `usr_...`, `test_...`):
        # Permitted ONLY in automated test runtime (`unittest`/`pytest`) or explicit dev-test flag.
        if _is_test_runtime() and (
            token.startswith("user_") or token.startswith("test_") or token.startswith("usr_") or "@" in token
        ):
            email = token if "@" in token else f"{token}@zaveran.ai"
            name_raw = (
                token.split("@")[0]
                .replace("usr_", "")
                .replace("user_", "")
                .replace("test_", "")
                .replace("_", " ")
                .title()
            )
            name = name_raw.strip() or "Candidate"
            return {
                "user_id": token,
                "verified_email": email,
                "name": name,
                "role": _resolve_role_from_env_or_claims(token),
                "session_id": f"sess_{token}",
                "auth_method": "test_token",
            }

        return None

    @classmethod
    def require_auth(
        cls,
        authorization: Optional[str] = None,
        session_cookie: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        FastAPI dependency helper to strictly require valid authentication.
        Raises 401 if missing or invalid.
        """
        from fastapi import HTTPException
        auth_info = cls.authenticate_request(authorization, session_cookie=session_cookie)
        if not auth_info or not auth_info.get("user_id"):
            try:
                from backend.services.audit_logger import log_audit_event
                log_audit_event(
                    action="AUTH_DENIED",
                    actor_user_id="anonymous",
                    actor_role="anonymous",
                    outcome="denied",
                    metadata={"reason": "missing_or_invalid_token"},
                )
            except Exception:
                pass
            raise HTTPException(
                status_code=401,
                detail="Invalid, expired, or missing authentication token. Access denied."
            )
        return auth_info

    @classmethod
    def require_role(
        cls,
        *allowed_roles: str,
        authorization: Optional[str] = None,
        session_cookie: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Strict RBAC enforcement helper. Verifies authentication first (401),
        then checks that the caller's role is in `allowed_roles` (403).
        """
        from fastapi import HTTPException
        auth_info = cls.require_auth(authorization, session_cookie=session_cookie)
        role = (auth_info.get("role") or "candidate").lower()
        normalized_allowed = {r.lower() for r in allowed_roles}
        if role not in normalized_allowed:
            try:
                from backend.services.audit_logger import log_audit_event
                log_audit_event(
                    action="AUTHZ_FORBIDDEN",
                    actor_user_id=auth_info["user_id"],
                    actor_role=role,
                    outcome="denied",
                    metadata={"required_roles": sorted(normalized_allowed)},
                )
            except Exception:
                pass
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: Requires one of roles {sorted(normalized_allowed)}."
            )
        return auth_info
