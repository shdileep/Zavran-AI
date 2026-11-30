"""
Zavran AI — Zero-Trust API Security Middleware, Rate Limiting, Path Guard,
Body Caps, Content-Type / Magic-Byte File Verification & Security Headers
"""

from __future__ import annotations

import os
import re
import time
import threading
import logging
from collections import defaultdict, deque
from typing import Dict, Deque, Tuple, Optional

from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from backend.services.observability import observability

logger = logging.getLogger("ZavranAI.SecurityMiddleware")

# Sensitive paths that must NEVER be served by static file handlers
BLOCKED_PATH_PREFIXES = (
    "/.env",
    "/.git",
    "/.github",
    "/.pytest_cache",
    "/.dist",
    "/backend",
    "/storage",
    "/supabase",
    "/scripts",
    "/notebooks",
    "/bank",
    "/prompts",
    "/tests_output",
    "/docs",
)
BLOCKED_EXTENSIONS = (".py", ".pyc", ".db", ".sqlite", ".sqlite3", ".sql", ".env", ".bak", ".zavbak", ".enc", ".log")
ROOM_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
ALLOWED_RESUME_EXTENSIONS = {".pdf", ".docx", ".txt"}
ALLOWED_AUDIO_EXTENSIONS = {".wav", ".mp3", ".webm", ".ogg", ".m4a"}
MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_AUDIO_BYTES = 25 * 1024 * 1024   # 25 MB
MAX_REQUEST_BODY_BYTES = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(15 * 1024 * 1024)))

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://cdn.jsdelivr.net https://unpkg.com https://cdnjs.cloudflare.com https://*.clerk.accounts.dev https://*.clerk.com; "
    "worker-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.tailwindcss.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data: blob: https:; "
    "media-src 'self' data: blob:; "
    "connect-src 'self' ws: wss: https://*.clerk.accounts.dev https://*.clerk.com https://*.supabase.co https://storage.googleapis.com https://cdn.jsdelivr.net; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self';"
)


def is_sensitive_static_path(path: str) -> bool:
    p = (path or "").strip().lower()
    if not p or p == "/":
        return False
    if ".." in p or "\\" in p or "%2e" in p or "%5c" in p:
        return True
    for prefix in BLOCKED_PATH_PREFIXES:
        if p == prefix or p.startswith(prefix + "/") or p.startswith(prefix + "."):
            return True
    for ext in BLOCKED_EXTENSIONS:
        if p.endswith(ext):
            return True
    if os.path.basename(p).startswith("."):
        return True
    return False


def resolve_client_identity(request: Request) -> str:
    """
    Resolves rate-limit key without trusting unverified X-Forwarded-For headers unless
    TRUST_PROXY_HEADERS=true (preventing X-Forwarded-For rate-limit bypass spoofing).
    """
    peer_ip = request.client.host if request.client else "unknown"
    trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "false").lower() in ("1", "true", "yes")
    if trust_proxy:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        return xff or peer_ip
    return peer_ip


class SlidingWindowRateLimiter:
    """Thread-safe sliding window rate limiter keyed by (tier, client_key)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._windows: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)
        self.limits: Dict[str, Tuple[int, int]] = {
            "auth": (int(os.getenv("RATE_LIMIT_AUTH_PER_MIN", "30")), 60),
            "heavy": (int(os.getenv("RATE_LIMIT_HEAVY_PER_MIN", "60")), 60),
            "api": (int(os.getenv("RATE_LIMIT_API_PER_MIN", "180")), 60),
        }

    def set_limits(self, tier: str, max_requests: int, window_seconds: int = 60):
        with self._lock:
            self.limits[tier] = (max_requests, window_seconds)

    def reset(self):
        with self._lock:
            self._windows.clear()

    def classify_tier(self, path: str) -> Optional[str]:
        if not path.startswith("/api/"):
            return None
        if path.startswith("/api/auth/login") or path.startswith("/api/auth/register") or path.startswith("/api/auth/sync"):
            return "auth"
        if (
            path.startswith("/api/rag/")
            or path.startswith("/api/voice/")
            or path.startswith("/api/questions/")
            or path == "/api/jd/analyze"
            or "/process-response" in path
            or "/upload-audio" in path
        ):
            return "heavy"
        if path == "/api/health":
            return None
        return "api"

    def check(self, client_key: str, path: str) -> Tuple[bool, int, int]:
        tier = self.classify_tier(path)
        if not tier:
            return True, 0, 0
        max_req, window_s = self.limits.get(tier, (180, 60))
        now = time.monotonic()
        bucket_key = (tier, client_key)
        with self._lock:
            dq = self._windows[bucket_key]
            cutoff = now - window_s
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= max_req:
                retry_after = max(1, int(window_s - (now - dq[0])))
                return False, retry_after, max_req
            dq.append(now)
            return True, 0, max_req - len(dq)


rate_limiter = SlidingWindowRateLimiter()


class SecurityEnforcementMiddleware(BaseHTTPMiddleware):
    """
    Zero-Trust Security Middleware:
      1. Sensitive static file & path traversal guard
      2. Optional HTTPS enforcement in production (ENFORCE_HTTPS=true)
      3. Request payload size limit (MAX_REQUEST_BODY_BYTES -> 413)
      4. Proxy-safe sliding-window rate limiting (429 + Retry-After)
      5. Security response headers (CSP, HSTS, X-Frame-Options, nosniff, Cache-Control)
      6. Structured latency & security-spike telemetry
    """

    async def dispatch(self, request: Request, call_next):
        start_t = time.monotonic()
        path = request.url.path or "/"
        client_ip = resolve_client_identity(request)

        # 1. Block sensitive paths before StaticFiles
        if is_sensitive_static_path(path):
            observability.record_request(path, 404, (time.monotonic() - start_t) * 1000.0, client_ip)
            return JSONResponse(status_code=404, content={"detail": "Not found"})

        # 2. Enforce HTTPS when explicitly enabled for non-local production hosts
        enforce_https = os.getenv("ENFORCE_HTTPS", "false").lower() in ("1", "true", "yes")
        if enforce_https:
            host = (request.headers.get("host") or "").split(":")[0].lower()
            proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
            if host not in ("localhost", "127.0.0.1", "testserver") and proto == "http":
                https_url = str(request.url).replace("http://", "https://", 1)
                return RedirectResponse(url=https_url, status_code=307)

        # 3. Request size limit (DoS protection)
        content_len = request.headers.get("content-length")
        max_allowed = MAX_AUDIO_BYTES if "/upload-audio" in path else MAX_REQUEST_BODY_BYTES
        if content_len:
            try:
                if int(content_len) > max_allowed:
                    observability.record_request(path, 413, (time.monotonic() - start_t) * 1000.0, client_ip)
                    return JSONResponse(status_code=413, content={"detail": "Request payload exceeds allowed size limit."})
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})

        # 4. Proxy-safe API rate limiting
        allowed, retry_after, _ = rate_limiter.check(client_ip, path)
        if not allowed:
            try:
                from backend.services.audit_logger import log_audit_event
                log_audit_event(
                    action="RATE_LIMIT_EXCEEDED",
                    actor_user_id="anonymous",
                    actor_role="anonymous",
                    resource_type="endpoint",
                    resource_id=path,
                    outcome="blocked",
                    ip_address=client_ip,
                    metadata={"retry_after": retry_after},
                )
            except Exception:
                pass
            observability.record_request(path, 429, (time.monotonic() - start_t) * 1000.0, client_ip)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please slow down and try again."},
                headers={"Retry-After": str(retry_after)},
            )

        response = await call_next(request)

        # 5. Security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=(self), geolocation=()"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers.setdefault("Content-Security-Policy", CSP_POLICY)
        if path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store, no-cache, must-revalidate, private")
            response.headers["Pragma"] = "no-cache"

        observability.record_request(path, response.status_code, (time.monotonic() - start_t) * 1000.0, client_ip)
        return response


def validate_room_code(room_code: str) -> str:
    code = (room_code or "").strip()
    if not code or not ROOM_CODE_RE.match(code):
        raise HTTPException(
            status_code=400,
            detail="Invalid room code format. Use 3-64 alphanumeric, hyphen, or underscore characters.",
        )
    return code


def sanitize_filename(filename: Optional[str]) -> str:
    raw = os.path.basename(filename or "upload.pdf").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    if not cleaned or cleaned.startswith("."):
        cleaned = "resume_" + cleaned.lstrip(".")
    return cleaned[:120]


def validate_resume_upload(filename: Optional[str], contents: bytes) -> str:
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        if filename and (".." in filename or "/" in filename or "\\" in filename):
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Invalid filename: path traversal is not permitted.")
    safe_name = sanitize_filename(filename)
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        observability.record_upload(ok=False)
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed types: {', '.join(sorted(ALLOWED_RESUME_EXTENSIONS))}.",
        )
    if not contents or len(contents) == 0:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(contents) > MAX_RESUME_BYTES:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=413, detail="Uploaded resume exceeds maximum size limit of 10 MB.")

    # Magic-byte & active-content validation (prevents MIME/extension spoofing)
    head = contents[:4096]
    if ext == ".pdf":
        if not head.lstrip().startswith(b"%PDF-"):
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Invalid PDF signature: file content does not match .pdf format.")
        lower_bytes = contents[:262144].lower()
        if any(sig in lower_bytes for sig in (b"/javascript", b"/js ", b"/launch", b"/openaction")):
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Security check rejected active/scripted PDF actions.")
    elif ext == ".docx":
        if not head.startswith(b"PK\x03\x04"):
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Invalid DOCX archive signature.")
        if b"vbaProject.bin" in contents[:1048576]:
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Macro-enabled documents are not permitted.")
    elif ext == ".txt":
        if head.startswith((b"MZ", b"\x7fELF", b"#!")):
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Executable content is not permitted in text uploads.")
        if b"\x00" in head:
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Binary null bytes are not permitted in text uploads.")
        try:
            contents[:16384].decode("utf-8")
        except UnicodeDecodeError:
            observability.record_upload(ok=False)
            raise HTTPException(status_code=400, detail="Text resume must be valid UTF-8 encoded text.")

    observability.record_upload(ok=True)
    return safe_name


def validate_audio_upload(filename: Optional[str], contents: bytes) -> str:
    if filename and (".." in filename or "/" in filename or "\\" in filename):
        observability.record_upload(ok=False)
        raise HTTPException(status_code=400, detail="Invalid audio filename.")
    safe_name = sanitize_filename(filename or "answer.wav")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=400, detail=f"Unsupported audio format '{ext}'.")
    if not contents:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=400, detail="Uploaded audio is empty.")
    if len(contents) > MAX_AUDIO_BYTES:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=413, detail="Audio upload exceeds maximum 25 MB limit.")

    head = contents[:16]
    valid_magic = (
        head.startswith(b"RIFF")
        or head.startswith(b"ID3")
        or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
        or head.startswith(b"\x1a\x45\xdf\xa3")
        or head.startswith(b"OggS")
        or b"ftyp" in head[:12]
    )
    if not valid_magic:
        observability.record_upload(ok=False)
        raise HTTPException(status_code=400, detail="Invalid audio file header signature.")
    observability.record_upload(ok=True)
    return safe_name
