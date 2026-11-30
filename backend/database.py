import os
import re
import sys
import json
import time
import uuid
import hmac
import hashlib
import sqlite3
import tempfile
import logging
import threading
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone

from backend.config import settings, get_writable_dir
from backend.supabase_client import (
    _get_pg_pool,
    ensure_postgres_schema,
    postgres_cursor,
    get_supabase_rest_client,
    get_storage_status,
)
from backend.services.security_crypto import (
    encrypt_text,
    decrypt_text,
    encrypt_json_payload,
    decrypt_json_payload,
)

logger = logging.getLogger("ZavranAI.Database")

_REVOCATION_LOCK = threading.Lock()
_REVOKED_JTI_CACHE: Dict[str, float] = {}

_USER_SAFE_COLS = (
    "id, clerk_user_id, email, name, auth_provider, app_role, role, phone, "
    "location, avatar_url, resume_file_name, resume_meta, resume_text, "
    "is_uploaded, retention_days, deleted_at, deleted_by, created_at, last_login, updated_at"
)
_USER_ALL_COLS = (
    "id, clerk_user_id, email, name, password, auth_provider, app_role, role, phone, "
    "location, avatar_url, resume_file_name, resume_meta, resume_text, "
    "is_uploaded, retention_days, deleted_at, deleted_by, created_at, last_login, updated_at"
)
_DOSSIER_COLS = (
    "id, user_id, clerk_user_id, file_name, file_size, uploaded_at, extracted_text, "
    "skills_json, metadata_json, is_primary, deleted_at, deleted_by, retention_until, created_at, updated_at"
)
_INTERVIEW_COLS = (
    "id, room_code, user_id, clerk_user_id, user_email, candidate_name, role, company, "
    "interviewer, date, time, status, score, recommendation, scheduled_epoch, started_epoch, "
    "completed_epoch, report_available_epoch, duration_seconds, completion_reason, "
    "deleted_at, deleted_by, retention_until, created_at, updated_at"
)
_PLAN_COLS = "id, interview_id, user_id, clerk_user_id, target_role, plan_json, prepared_at"
_QA_COLS = (
    "id, interview_id, user_id, clerk_user_id, question_index, question_id, question_text, "
    "topic, reference_concepts, candidate_answer, concepts_demonstrated, concepts_missing, "
    "incorrect_claims, depth_level, score, scoring_rationale, interviewer_response, answered_at, "
    "deleted_at, deleted_by"
)
_REPORT_COLS = (
    "id, interview_id, candidate_id, clerk_user_id, overall_score, status, "
    "completed_at, published_at, available_at, report_json, deleted_at, deleted_by, retention_until"
)
_MONITORING_COLS = (
    "id, interview_id, candidate_id, clerk_user_id, signal_type, confidence, severity, "
    "inconclusive, has_evidence, evidence_uri, details, created_at, deleted_at, retention_until"
)
_AUDIT_COLS = (
    "id, actor_user_id, actor_role, action, resource_type, resource_id, "
    "outcome, ip_address, metadata_json, created_at"
)
_BACKUP_COLS = (
    "id, backup_reason, storage_backend, checksum_sha256, encrypted, "
    "record_counts_json, verified_at, created_by, created_at"
)
_MEDIA_COLS = (
    "id, owner_user_id, interview_id, object_key, media_kind, content_type, "
    "size_bytes, sha256, storage_backend, deleted_at, created_at"
)

DB_DIR = str(get_writable_dir("backend", "data"))
if ("pytest" in sys.modules or "unittest" in sys.modules) and not os.getenv("ZAVRAN_USE_PROD_DB"):
    DB_PATH = os.getenv("ZAVRAN_DB_PATH") or os.path.join(tempfile.gettempdir(), f"zavran_test_{os.getpid()}.db")
else:
    DB_PATH = os.getenv("ZAVRAN_DB_PATH") or os.path.join(DB_DIR, "users.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


# -----------------------------------------------------------------------------
# Password Hashing Helpers (PBKDF2-HMAC-SHA256)
# -----------------------------------------------------------------------------
def hash_password(password: str) -> str:
    if not password:
        return ""
    if password.startswith("pbkdf2_sha256$"):
        return password
    salt = uuid.uuid4().hex
    dk = hashlib.pbkdf2_hmac("sha256", password.strip().encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    if not password:
        return False
    if stored_hash.startswith("pbkdf2_sha256$"):
        try:
            _, salt, expected_hex = stored_hash.split("$", 2)
            dk = hashlib.pbkdf2_hmac("sha256", password.strip().encode("utf-8"), salt.encode("utf-8"), 120_000)
            return hmac.compare_digest(dk.hex(), expected_hex)
        except Exception:
            return False
    # Legacy plaintext fallback during transition
    return hmac.compare_digest(stored_hash, password.strip())


def _safe_user_dict(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    d = dict(row)
    has_pwd = bool(d.get("password"))
    d.pop("password", None)
    d["has_password"] = has_pwd
    d["phone"] = decrypt_text(d.get("phone"))
    d["resume_text"] = decrypt_text(d.get("resume_text"))
    if not d.get("app_role"):
        d["app_role"] = "candidate"
    if not d.get("clerk_user_id"):
        d["clerk_user_id"] = d.get("id")
    return d


def _normalize_interview_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    d = dict(row)
    d["roomCode"] = d.get("room_code") or d.get("id") or ""
    d["room_code"] = d["roomCode"]
    d["timeSlot"] = d.get("time") or ""
    d["org"] = d.get("company") or "Zavran AI Partner"
    d["interviewer_name"] = d.get("interviewer") or "Zaroon"
    if not d.get("clerk_user_id"):
        d["clerk_user_id"] = d.get("user_id") or ""
    return d


def _parse_scheduled_epoch(date_val: str, time_val: str) -> float:
    try:
        time_part = str(time_val).split("–")[0].split("-")[0].strip()
        d_str = str(date_val).strip()
        if d_str.lower() == "today":
            d_str = datetime.now().strftime("%Y-%m-%d")
        for fmt in [
            "%Y-%m-%d %I:%M %p",
            "%B %d, %Y %I:%M %p",
            "%b %d, %Y %I:%M %p",
            "%d %B %Y %I:%M %p",
            "%Y/%m/%d %I:%M %p",
            "%Y-%m-%d %H:%M",
            "%Y/%m/%d %H:%M",
        ]:
            try:
                return datetime.strptime(f"{d_str} {time_part}", fmt).timestamp()
            except Exception:
                pass
    except Exception:
        pass
    return time.time()


def _use_postgres() -> bool:
    if _get_pg_pool() is not None:
        return ensure_postgres_schema()
    return False


def _use_supabase_rest() -> Optional[Any]:
    if _use_postgres():
        return None
    if not settings.SUPABASE_SERVICE_ROLE_KEY:
        return None
    client = get_supabase_rest_client()
    if client and client.ping():
        return client
    return None


# -----------------------------------------------------------------------------
# SQLite Local Fallback Initialization
# -----------------------------------------------------------------------------
def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    if _use_postgres():
        return

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        clerk_user_id TEXT UNIQUE,
        email TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        password TEXT DEFAULT '',
        auth_provider TEXT DEFAULT 'clerk',
        app_role TEXT DEFAULT 'candidate',
        role TEXT DEFAULT 'AI Engineer',
        phone TEXT DEFAULT '',
        location TEXT DEFAULT '',
        avatar_url TEXT DEFAULT '',
        resume_file_name TEXT DEFAULT '',
        resume_meta TEXT DEFAULT '',
        resume_text TEXT DEFAULT '',
        is_uploaded INTEGER DEFAULT 0,
        retention_days INTEGER DEFAULT 90,
        deleted_at TEXT,
        deleted_by TEXT,
        created_at TEXT,
        last_login TEXT,
        updated_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS candidate_dossiers (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        clerk_user_id TEXT NOT NULL,
        file_name TEXT NOT NULL,
        file_size TEXT DEFAULT '',
        uploaded_at TEXT DEFAULT '',
        extracted_text TEXT DEFAULT '',
        skills_json TEXT DEFAULT '[]',
        metadata_json TEXT DEFAULT '{}',
        is_primary INTEGER DEFAULT 1,
        deleted_at TEXT,
        deleted_by TEXT,
        retention_until TEXT,
        created_at TEXT,
        updated_at TEXT,
        UNIQUE(user_id, file_name)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS interviews (
        id TEXT PRIMARY KEY,
        room_code TEXT UNIQUE NOT NULL,
        user_id TEXT,
        clerk_user_id TEXT,
        user_email TEXT NOT NULL,
        candidate_name TEXT NOT NULL,
        role TEXT NOT NULL,
        company TEXT NOT NULL,
        interviewer TEXT NOT NULL,
        date TEXT NOT NULL,
        time TEXT NOT NULL,
        status TEXT DEFAULT 'scheduled',
        score REAL,
        recommendation TEXT,
        scheduled_epoch REAL,
        started_epoch REAL,
        completed_epoch REAL,
        report_available_epoch REAL,
        duration_seconds INTEGER DEFAULT 0,
        completion_reason TEXT,
        deleted_at TEXT,
        deleted_by TEXT,
        retention_until TEXT,
        created_at TEXT,
        updated_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS resume_facts (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        clerk_user_id TEXT,
        email TEXT NOT NULL,
        skills TEXT,
        experience_summary TEXT,
        projects TEXT,
        extracted_facts_json TEXT,
        created_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS interview_plans (
        id TEXT PRIMARY KEY,
        interview_id TEXT UNIQUE NOT NULL,
        user_id TEXT,
        clerk_user_id TEXT,
        target_role TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        prepared_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS interview_qa_pairs (
        id TEXT PRIMARY KEY,
        interview_id TEXT NOT NULL,
        user_id TEXT DEFAULT '',
        clerk_user_id TEXT DEFAULT '',
        question_index INTEGER NOT NULL,
        question_id TEXT NOT NULL,
        question_text TEXT NOT NULL,
        topic TEXT DEFAULT '',
        reference_concepts TEXT DEFAULT '[]',
        candidate_answer TEXT DEFAULT '',
        concepts_demonstrated TEXT DEFAULT '[]',
        concepts_missing TEXT DEFAULT '[]',
        incorrect_claims TEXT DEFAULT '[]',
        depth_level INTEGER DEFAULT 2,
        score REAL DEFAULT 0,
        scoring_rationale TEXT DEFAULT '',
        interviewer_response TEXT DEFAULT '',
        answered_at REAL,
        UNIQUE(interview_id, question_index)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS monitoring_events (
        id TEXT PRIMARY KEY,
        interview_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        clerk_user_id TEXT DEFAULT '',
        signal_type TEXT NOT NULL,
        confidence REAL NOT NULL,
        severity TEXT,
        inconclusive INTEGER DEFAULT 0,
        has_evidence INTEGER DEFAULT 0,
        evidence_uri TEXT,
        details TEXT,
        created_at REAL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS monitoring_consents (
        id TEXT PRIMARY KEY,
        interview_id TEXT UNIQUE NOT NULL,
        candidate_id TEXT NOT NULL,
        clerk_user_id TEXT DEFAULT '',
        camera_mic_consent INTEGER DEFAULT 1,
        ai_evaluation_consent INTEGER DEFAULT 1,
        retention_days INTEGER DEFAULT 90,
        consented_at REAL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS interview_reports (
        id TEXT PRIMARY KEY,
        interview_id TEXT UNIQUE NOT NULL,
        candidate_id TEXT NOT NULL,
        clerk_user_id TEXT DEFAULT '',
        overall_score REAL NOT NULL,
        status TEXT NOT NULL,
        completed_at REAL NOT NULL,
        published_at REAL,
        available_at REAL NOT NULL,
        report_json TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS email_delivery_logs (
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
        created_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS privacy_requests (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        clerk_user_id TEXT DEFAULT '',
        email TEXT NOT NULL,
        request_type TEXT NOT NULL,
        status TEXT DEFAULT 'pending',
        requested_at REAL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS audit_logs (
        id TEXT PRIMARY KEY,
        actor_user_id TEXT NOT NULL,
        actor_role TEXT DEFAULT 'candidate',
        action TEXT NOT NULL,
        resource_type TEXT DEFAULT '',
        resource_id TEXT DEFAULT '',
        outcome TEXT DEFAULT 'success',
        ip_address TEXT DEFAULT '',
        metadata_json TEXT DEFAULT '{}',
        created_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS backup_snapshots (
        id TEXT PRIMARY KEY,
        backup_reason TEXT DEFAULT 'scheduled',
        storage_backend TEXT NOT NULL,
        checksum_sha256 TEXT NOT NULL,
        encrypted INTEGER DEFAULT 1,
        record_counts_json TEXT DEFAULT '{}',
        verified_at TEXT,
        created_by TEXT DEFAULT 'system',
        created_at TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS revoked_tokens (
        jti TEXT PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '',
        revoked_at TEXT NOT NULL,
        expires_at REAL NOT NULL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS media_objects (
        id TEXT PRIMARY KEY,
        owner_user_id TEXT NOT NULL,
        interview_id TEXT DEFAULT '',
        object_key TEXT UNIQUE NOT NULL,
        media_kind TEXT NOT NULL DEFAULT 'resume',
        content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
        size_bytes INTEGER NOT NULL DEFAULT 0,
        sha256 TEXT NOT NULL DEFAULT '',
        storage_backend TEXT NOT NULL DEFAULT 'private_encrypted_local',
        deleted_at TEXT,
        created_at TEXT
    )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_interviews_clerk_created ON interviews(clerk_user_id, created_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_dossiers_clerk_updated ON candidate_dossiers(clerk_user_id, updated_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_media_owner ON media_objects(owner_user_id, created_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_revoked_expires ON revoked_tokens(expires_at)")

    # Lightweight column migrations for older SQLite DBs
    migrations = {
        "users": [
            ("clerk_user_id", "TEXT"),
            ("app_role", "TEXT DEFAULT 'candidate'"),
            ("resume_meta", "TEXT DEFAULT ''"),
            ("is_uploaded", "INTEGER DEFAULT 0"),
            ("retention_days", "INTEGER DEFAULT 90"),
            ("deleted_at", "TEXT"),
            ("deleted_by", "TEXT"),
            ("updated_at", "TEXT"),
        ],
        "candidate_dossiers": [
            ("deleted_at", "TEXT"),
            ("deleted_by", "TEXT"),
            ("retention_until", "TEXT"),
        ],
        "interviews": [
            ("user_id", "TEXT"),
            ("clerk_user_id", "TEXT"),
            ("recommendation", "TEXT"),
            ("scheduled_epoch", "REAL"),
            ("started_epoch", "REAL"),
            ("completed_epoch", "REAL"),
            ("report_available_epoch", "REAL"),
            ("duration_seconds", "INTEGER DEFAULT 0"),
            ("completion_reason", "TEXT"),
            ("deleted_at", "TEXT"),
            ("deleted_by", "TEXT"),
            ("retention_until", "TEXT"),
            ("updated_at", "TEXT"),
        ],
        "resume_facts": [("clerk_user_id", "TEXT")],
        "interview_plans": [("user_id", "TEXT"), ("clerk_user_id", "TEXT")],
        "interview_qa_pairs": [
            ("user_id", "TEXT DEFAULT ''"),
            ("clerk_user_id", "TEXT DEFAULT ''"),
            ("incorrect_claims", "TEXT DEFAULT '[]'"),
            ("depth_level", "INTEGER DEFAULT 2"),
            ("interviewer_response", "TEXT DEFAULT ''"),
            ("deleted_at", "TEXT"),
            ("deleted_by", "TEXT"),
        ],
        "monitoring_events": [
            ("clerk_user_id", "TEXT DEFAULT ''"),
            ("deleted_at", "TEXT"),
            ("retention_until", "TEXT"),
        ],
        "monitoring_consents": [("clerk_user_id", "TEXT DEFAULT ''")],
        "interview_reports": [
            ("clerk_user_id", "TEXT DEFAULT ''"),
            ("deleted_at", "TEXT"),
            ("deleted_by", "TEXT"),
            ("retention_until", "TEXT"),
        ],
    }
    for tbl, cols in migrations.items():
        cursor.execute(f"PRAGMA table_info({tbl})")
        existing_cols = {col[1] for col in cursor.fetchall()}
        for col_name, col_def in cols:
            if col_name not in existing_cols:
                try:
                    cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
                except Exception:
                    pass

    conn.commit()
    conn.close()
    logger.info(f"Database schema initialized at {DB_PATH}")


init_db()


# -----------------------------------------------------------------------------
# User & Profile Persistence
# -----------------------------------------------------------------------------
def _derive_display_name(email_clean: str, name: Optional[str]) -> str:
    if not name or name.strip() == "" or name.lower() == "candidate" or name.startswith("usr_") or name.startswith("user_"):
        prefix = email_clean.split("@")[0].replace(".", " ").replace("_", " ")
        return " ".join([word.capitalize() for word in prefix.split()]) or "Candidate"
    return name.strip()


def get_user_by_email(email: str, include_password: bool = False) -> Optional[Dict[str, Any]]:
    if not email:
        return None
    email_clean = email.strip().lower()
    cols = _USER_ALL_COLS if include_password else _USER_SAFE_COLS

    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute(f"SELECT {cols} FROM users WHERE LOWER(email) = %s LIMIT 1", (email_clean,))
            row = cur.fetchone()
            return dict(row) if (row and include_password) else _safe_user_dict(row)

    sb = _use_supabase_rest()
    if sb:
        rows = sb.select("users", {"email": f"ilike.{email_clean}"}, limit=1, columns=cols.replace(" ", ""))
        row = rows[0] if rows else None
        return dict(row) if (row and include_password) else _safe_user_dict(row)

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"SELECT {cols} FROM users WHERE LOWER(email) = ?", (email_clean,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(row) if include_password else _safe_user_dict(dict(row))


def get_user_by_id(user_id: str, include_password: bool = False) -> Optional[Dict[str, Any]]:
    if not user_id:
        return None
    cols = _USER_ALL_COLS if include_password else _USER_SAFE_COLS

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                f"SELECT {cols} FROM users WHERE id = %s OR clerk_user_id = %s LIMIT 1",
                (user_id, user_id),
            )
            row = cur.fetchone()
            return dict(row) if (row and include_password) else _safe_user_dict(row)

    sb = _use_supabase_rest()
    if sb:
        rows = sb.select("users", {"or": f"(id.eq.{user_id},clerk_user_id.eq.{user_id})"}, limit=1, columns=cols.replace(" ", ""))
        row = rows[0] if rows else None
        return dict(row) if (row and include_password) else _safe_user_dict(row)

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"SELECT {cols} FROM users WHERE id = ? OR clerk_user_id = ?", (user_id, user_id))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(row) if include_password else _safe_user_dict(dict(row))


def create_or_update_user(
    email: str,
    name: Optional[str] = None,
    password: Optional[str] = None,
    auth_provider: str = "clerk",
    role: Optional[str] = None,
    phone: Optional[str] = None,
    location: Optional[str] = None,
    avatar_url: Optional[str] = None,
    resume_file_name: Optional[str] = None,
    resume_meta: Optional[str] = None,
    resume_text: Optional[str] = None,
    is_uploaded: Optional[bool] = None,
    user_id: Optional[str] = None,
    clerk_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not email:
        raise ValueError("Email is required")

    email_clean = email.strip().lower()
    resolved_clerk_id = (clerk_user_id or user_id or "").strip() or None
    existing = (get_user_by_id(resolved_clerk_id, include_password=True) if resolved_clerk_id else None) or get_user_by_email(email_clean, include_password=True)
    now = datetime.now(timezone.utc).isoformat()
    clean_name = _derive_display_name(email_clean, name)

    if not resolved_clerk_id:
        if existing and existing.get("clerk_user_id"):
            resolved_clerk_id = existing["clerk_user_id"]
        elif existing and existing.get("id"):
            resolved_clerk_id = existing["id"]
        else:
            import base64
            resolved_clerk_id = "usr_" + base64.b64encode(email_clean.encode()).decode().replace("=", "")

    # If user previously registered locally (`usr_...`) and later signs in via Clerk (`user_...`),
    # preserve their authoritative Clerk ID as `clerk_user_id` while keeping stable DB lookups.
    final_id = existing["id"] if existing else resolved_clerk_id
    if clerk_user_id and clerk_user_id.startswith("user_"):
        final_clerk_uid = clerk_user_id
    else:
        final_clerk_uid = (existing.get("clerk_user_id") if existing else None) or resolved_clerk_id

    pwd_hash = hash_password(password) if password else (existing.get("password", "") if existing else "")

    raw_phone = phone if phone is not None else (existing.get("phone") if existing else "")
    raw_resume_text = resume_text if resume_text is not None else (existing.get("resume_text") if existing else "")

    record = {
        "id": final_id,
        "clerk_user_id": final_clerk_uid,
        "email": email_clean,
        "name": clean_name or (existing.get("name") if existing else "Candidate"),
        "password": pwd_hash,
        "auth_provider": auth_provider or (existing.get("auth_provider") if existing else "clerk"),
        "app_role": (existing.get("app_role") if existing else None) or "candidate",
        "role": role if role is not None else (existing.get("role") if existing else "AI Engineer"),
        "phone": encrypt_text(raw_phone),
        "location": location if location is not None else (existing.get("location") if existing else ""),
        "avatar_url": avatar_url if avatar_url is not None else (existing.get("avatar_url") if existing else ""),
        "resume_file_name": resume_file_name if resume_file_name is not None else (existing.get("resume_file_name") if existing else ""),
        "resume_meta": resume_meta if resume_meta is not None else (existing.get("resume_meta") if existing else ""),
        "resume_text": encrypt_text(raw_resume_text),
        "is_uploaded": bool(is_uploaded) if is_uploaded is not None else bool(existing.get("is_uploaded") if existing else False),
        "last_login": now,
        "updated_at": now,
    }

    if _use_postgres():
        with postgres_cursor(clerk_user_id=final_clerk_uid) as cur:
            cur.execute("""
                INSERT INTO users (
                    id, clerk_user_id, email, name, password, auth_provider, role, phone, location,
                    avatar_url, resume_file_name, resume_meta, resume_text, is_uploaded, created_at, last_login, updated_at
                ) VALUES (
                    %(id)s, %(clerk_user_id)s, %(email)s, %(name)s, %(password)s, %(auth_provider)s,
                    %(role)s, %(phone)s, %(location)s, %(avatar_url)s, %(resume_file_name)s,
                    %(resume_meta)s, %(resume_text)s, %(is_uploaded)s, NOW(), NOW(), NOW()
                )
                ON CONFLICT (email) DO UPDATE SET
                    clerk_user_id = COALESCE(NULLIF(EXCLUDED.clerk_user_id, ''), users.clerk_user_id),
                    name = EXCLUDED.name,
                    password = COALESCE(NULLIF(EXCLUDED.password, ''), users.password),
                    auth_provider = EXCLUDED.auth_provider,
                    role = EXCLUDED.role,
                    phone = EXCLUDED.phone,
                    location = EXCLUDED.location,
                    avatar_url = EXCLUDED.avatar_url,
                    resume_file_name = EXCLUDED.resume_file_name,
                    resume_meta = EXCLUDED.resume_meta,
                    resume_text = EXCLUDED.resume_text,
                    is_uploaded = EXCLUDED.is_uploaded,
                    last_login = NOW(),
                    updated_at = NOW()
            """, record)
        return get_user_by_email(email_clean)

    sb = _use_supabase_rest()
    if sb:
        payload = dict(record)
        payload["created_at"] = (existing.get("created_at") if existing else None) or now
        sb.upsert("users", payload, on_conflict="email")
        return get_user_by_email(email_clean)

    conn = get_connection()
    cursor = conn.cursor()
    if existing:
        cursor.execute("""
            UPDATE users SET
                clerk_user_id = ?, name = ?, password = ?, auth_provider = ?, role = ?,
                phone = ?, location = ?, avatar_url = ?, resume_file_name = ?,
                resume_meta = ?, resume_text = ?, is_uploaded = ?, last_login = ?, updated_at = ?
            WHERE id = ?
        """, (
            record["clerk_user_id"], record["name"], record["password"], record["auth_provider"],
            record["role"], record["phone"], record["location"], record["avatar_url"],
            record["resume_file_name"], record["resume_meta"], record["resume_text"],
            1 if record["is_uploaded"] else 0, now, now, existing["id"],
        ))
    else:
        cursor.execute("""
            INSERT INTO users (
                id, clerk_user_id, email, name, password, auth_provider, role, phone, location,
                avatar_url, resume_file_name, resume_meta, resume_text, is_uploaded, created_at, last_login, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            record["id"], record["clerk_user_id"], record["email"], record["name"], record["password"],
            record["auth_provider"], record["role"], record["phone"], record["location"],
            record["avatar_url"], record["resume_file_name"], record["resume_meta"],
            record["resume_text"], 1 if record["is_uploaded"] else 0, now, now, now,
        ))
    conn.commit()
    conn.close()
    return get_user_by_email(email_clean)


def authenticate_user(email: str, password: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not email:
        return None
    email_clean = email.strip().lower()
    user = get_user_by_email(email_clean, include_password=True)

    if not user:
        if password:
            return create_or_update_user(email=email_clean, password=password, auth_provider="local")
        return None

    stored_pwd = user.get("password") or ""
    if stored_pwd:
        if not password or not verify_password(password, stored_pwd):
            return None
        # Upgrade legacy plaintext hash transparently
        if not stored_pwd.startswith("pbkdf2_sha256$"):
            create_or_update_user(email=email_clean, password=password, auth_provider=user.get("auth_provider", "local"))
    elif password:
        # User previously created via OAuth/sync and now sets a password
        create_or_update_user(email=email_clean, password=password, auth_provider=user.get("auth_provider", "local"))

    now = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user.get("clerk_user_id") or user["id"]) as cur:
            cur.execute("UPDATE users SET last_login = NOW(), updated_at = NOW() WHERE id = %s", (user["id"],))
    elif (sb := _use_supabase_rest()):
        sb.update("users", {"id": f"eq.{user['id']}"}, {"last_login": now, "updated_at": now})
    else:
        conn = get_connection()
        conn.execute("UPDATE users SET last_login = ?, updated_at = ? WHERE id = ?", (now, now, user["id"]))
        conn.commit()
        conn.close()

    return get_user_by_email(email_clean)


def update_user_profile(
    email_or_id: str,
    profile_data: Dict[str, Any],
    user_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    target_user = (get_user_by_id(user_id) if user_id else None) or (
        get_user_by_email(email_or_id) if email_or_id and "@" in email_or_id else get_user_by_id(email_or_id)
    )
    email_clean = (
        (profile_data.get("email") or (target_user.get("email") if target_user else "") or (email_or_id if "@" in email_or_id else ""))
        .strip()
        .lower()
    )
    if not target_user:
        if not email_clean:
            email_clean = f"{user_id or email_or_id}@zaveran.ai"
        return create_or_update_user(
            email=email_clean,
            name=profile_data.get("name"),
            role=profile_data.get("role") or profile_data.get("target_role"),
            phone=profile_data.get("phone"),
            location=profile_data.get("location"),
            avatar_url=profile_data.get("avatar_url") or profile_data.get("avatarUrl"),
            resume_file_name=profile_data.get("resume_file_name") or profile_data.get("resumeFileName"),
            resume_meta=profile_data.get("resume_meta") or profile_data.get("resumeMeta"),
            resume_text=profile_data.get("resume_text"),
            is_uploaded=profile_data.get("is_uploaded") if "is_uploaded" in profile_data else profile_data.get("isUploaded"),
            user_id=user_id,
            clerk_user_id=user_id,
        )

    mapping = {
        "name": profile_data.get("name"),
        "role": profile_data.get("role") if "role" in profile_data else profile_data.get("target_role"),
        "phone": encrypt_text(profile_data.get("phone")) if "phone" in profile_data else None,
        "location": profile_data.get("location"),
        "avatar_url": profile_data.get("avatar_url") if "avatar_url" in profile_data else profile_data.get("avatarUrl"),
        "resume_file_name": profile_data.get("resume_file_name") if "resume_file_name" in profile_data else profile_data.get("resumeFileName"),
        "resume_meta": profile_data.get("resume_meta") if "resume_meta" in profile_data else profile_data.get("resumeMeta"),
        "resume_text": encrypt_text(profile_data.get("resume_text")) if "resume_text" in profile_data else None,
        "is_uploaded": profile_data.get("is_uploaded") if "is_uploaded" in profile_data else profile_data.get("isUploaded"),
    }
    updates = {k: v for k, v in mapping.items() if v is not None}
    if not updates:
        return target_user

    now = datetime.now(timezone.utc).isoformat()
    uid = target_user["id"]
    clerk_uid = target_user.get("clerk_user_id") or uid

    if _use_postgres():
        updates["updated_at"] = now
        set_sql = ", ".join(f"{k} = %s" for k in updates.keys())
        vals = list(updates.values()) + [uid]
        with postgres_cursor(clerk_user_id=clerk_uid) as cur:
            cur.execute(f"UPDATE users SET {set_sql} WHERE id = %s", tuple(vals))
        return get_user_by_id(uid)

    if (sb := _use_supabase_rest()):
        updates["updated_at"] = now
        sb.update("users", {"id": f"eq.{uid}"}, updates)
        return get_user_by_id(uid)

    conn = get_connection()
    updates_sqlite = dict(updates)
    if "is_uploaded" in updates_sqlite:
        updates_sqlite["is_uploaded"] = 1 if updates_sqlite["is_uploaded"] else 0
    updates_sqlite["updated_at"] = now
    set_sql = ", ".join(f"{k} = ?" for k in updates_sqlite.keys())
    vals = list(updates_sqlite.values()) + [uid]
    conn.execute(f"UPDATE users SET {set_sql} WHERE id = ?", tuple(vals))
    conn.commit()
    conn.close()
    return get_user_by_id(uid)


def save_user_profile(
    user_id: str,
    email: str = "",
    name: str = "",
    target_role: str = "",
    skills: Optional[List[str]] = None,
    experience_years: int = 0,
    **extra,
) -> Dict[str, Any]:
    clean_email = (email or extra.get("email") or "").strip().lower()
    if not clean_email:
        existing = get_user_by_id(user_id)
        clean_email = (existing.get("email") if existing else "") or f"{user_id}@zaveran.ai"

    role_val = target_role or extra.get("role") or ""
    u = create_or_update_user(
        email=clean_email,
        name=name or extra.get("name"),
        role=role_val or None,
        phone=extra.get("phone"),
        location=extra.get("location"),
        avatar_url=extra.get("avatarUrl") or extra.get("avatar_url"),
        resume_file_name=extra.get("resumeFileName") or extra.get("resume_file_name"),
        resume_meta=extra.get("resumeMeta") or extra.get("resume_meta"),
        resume_text=extra.get("resume_text"),
        is_uploaded=extra.get("isUploaded") if "isUploaded" in extra else extra.get("is_uploaded"),
        user_id=user_id,
        clerk_user_id=user_id,
    )

    if skills is not None:
        rf_id = f"rf_{user_id}"
        now = datetime.now(timezone.utc).isoformat()
        skills_list = list(skills or [])
        exp_summary = f"{experience_years} years experience" if experience_years else ""

        if _use_postgres():
            with postgres_cursor(clerk_user_id=user_id) as cur:
                cur.execute("""
                    INSERT INTO resume_facts (id, user_id, clerk_user_id, email, skills, experience_summary, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, NOW(), NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        email = EXCLUDED.email,
                        skills = EXCLUDED.skills,
                        experience_summary = EXCLUDED.experience_summary,
                        updated_at = NOW()
                """, (rf_id, u["id"], user_id, clean_email, json.dumps(skills_list), exp_summary))
        elif (sb := _use_supabase_rest()):
            sb.upsert("resume_facts", {
                "id": rf_id,
                "user_id": u["id"],
                "clerk_user_id": user_id,
                "email": clean_email,
                "skills": skills_list,
                "experience_summary": exp_summary,
                "created_at": now,
                "updated_at": now,
            }, on_conflict="id")
        else:
            conn = get_connection()
            conn.execute("""
                INSERT OR REPLACE INTO resume_facts (
                    id, user_id, clerk_user_id, email, skills, experience_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (rf_id, u["id"], user_id, clean_email, json.dumps(skills_list), exp_summary, now))
            conn.commit()
            conn.close()

    return get_user_profile(user_id) or u


def get_user_profile(user_id: str) -> Optional[Dict[str, Any]]:
    u = get_user_by_id(user_id)
    if not u:
        return None

    skills: List[str] = []
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute("SELECT skills FROM resume_facts WHERE user_id = %s OR clerk_user_id = %s LIMIT 1", (u["id"], user_id))
            rf = cur.fetchone()
            if rf and rf.get("skills"):
                skills = rf["skills"] if isinstance(rf["skills"], list) else json.loads(rf["skills"])
    elif (sb := _use_supabase_rest()):
        rows = sb.select("resume_facts", {"or": f"(user_id.eq.{u['id']},clerk_user_id.eq.{user_id})"}, limit=1)
        if rows and rows[0].get("skills"):
            raw_sk = rows[0]["skills"]
            skills = raw_sk if isinstance(raw_sk, list) else json.loads(raw_sk)
    else:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT skills FROM resume_facts WHERE user_id = ? OR clerk_user_id = ?", (u["id"], user_id))
        rf = cursor.fetchone()
        conn.close()
        if rf and rf["skills"]:
            try:
                skills = json.loads(rf["skills"])
            except Exception:
                skills = []

    raw_resume_text = u.get("resume_text", "") or ""
    gh_match = re.search(r"(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", raw_resume_text, re.IGNORECASE)
    li_match = re.search(r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/(?:in|pub|profile)/[A-Za-z0-9_.-]+", raw_resume_text, re.IGNORECASE)
    gh_url = gh_match.group(0) if gh_match else ""
    if gh_url and not re.match(r"^https?://", gh_url, re.IGNORECASE):
        gh_url = "https://" + gh_url
    li_url = li_match.group(0) if li_match else ""
    if li_url and not re.match(r"^https?://", li_url, re.IGNORECASE):
        li_url = "https://" + li_url

    return {
        "id": u["id"],
        "clerk_user_id": u.get("clerk_user_id") or u["id"],
        "email": u["email"],
        "name": u["name"],
        "role": u.get("role", ""),
        "target_role": u.get("role", ""),
        "location": u.get("location", ""),
        "phone": u.get("phone", ""),
        "github": gh_url,
        "linkedin": li_url,
        "avatarUrl": u.get("avatar_url", ""),
        "avatar_url": u.get("avatar_url", ""),
        "resumeFileName": u.get("resume_file_name", ""),
        "resumeMeta": u.get("resume_meta", ""),
        "resume_text": raw_resume_text,
        "isUploaded": bool(u.get("is_uploaded", False)),
        "skills": skills,
    }


# -----------------------------------------------------------------------------
# Candidate Dossier (Resumes) Persistence
# -----------------------------------------------------------------------------
def save_user_dossier(user_id: str, dossier: List[Dict[str, Any]], email: Optional[str] = None) -> List[Dict[str, Any]]:
    if not user_id:
        return []
    user_rec = get_user_by_id(user_id)
    if not user_rec:
        user_rec = create_or_update_user(
            email=(email or f"{user_id}@zaveran.ai"),
            user_id=user_id,
            clerk_user_id=user_id,
        )
    owner_uid = user_rec["id"]
    now = datetime.now(timezone.utc).isoformat()
    items = dossier if isinstance(dossier, list) else []

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute("DELETE FROM candidate_dossiers WHERE user_id = %s OR clerk_user_id = %s", (owner_uid, user_id))
            for idx, item in enumerate(items):
                item_id = str(item.get("id") or f"dos_{uuid.uuid4().hex[:10]}")
                file_name = str(item.get("fileName") or item.get("file_name") or item.get("name") or f"resume_{idx + 1}.pdf")
                file_size = str(item.get("fileSize") or item.get("file_size") or item.get("size") or "")
                uploaded_at = str(item.get("uploadedAt") or item.get("uploaded_at") or now)
                extracted_text = str(item.get("extractedText") or item.get("extracted_text") or item.get("text") or "")
                enc_extracted = encrypt_text(extracted_text)
                safe_meta = {k: v for k, v in item.items() if k not in ("extractedText", "extracted_text", "text")}
                enc_meta = encrypt_json_payload(safe_meta)
                skills = item.get("skills") or []
                is_primary = bool(item.get("isPrimary", idx == 0))
                cur.execute("""
                    INSERT INTO candidate_dossiers (
                        id, user_id, clerk_user_id, file_name, file_size, uploaded_at,
                        extracted_text, skills_json, metadata_json, is_primary, deleted_at, deleted_by, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, NULL, NULL, NOW(), NOW())
                    ON CONFLICT (user_id, file_name) DO UPDATE SET
                        file_size = EXCLUDED.file_size,
                        uploaded_at = EXCLUDED.uploaded_at,
                        extracted_text = EXCLUDED.extracted_text,
                        skills_json = EXCLUDED.skills_json,
                        metadata_json = EXCLUDED.metadata_json,
                        is_primary = EXCLUDED.is_primary,
                        deleted_at = NULL,
                        deleted_by = NULL,
                        updated_at = NOW()
                """, (
                    item_id, owner_uid, user_id, file_name, file_size, uploaded_at,
                    enc_extracted, json.dumps(skills), enc_meta, is_primary,
                ))
    elif (sb := _use_supabase_rest()):
        sb.delete("candidate_dossiers", {"or": f"(user_id.eq.{owner_uid},clerk_user_id.eq.{user_id})"})
        payloads = []
        for idx, item in enumerate(items):
            extracted_text = str(item.get("extractedText") or item.get("extracted_text") or item.get("text") or "")
            safe_meta = {k: v for k, v in item.items() if k not in ("extractedText", "extracted_text", "text")}
            payloads.append({
                "id": str(item.get("id") or f"dos_{uuid.uuid4().hex[:10]}"),
                "user_id": owner_uid,
                "clerk_user_id": user_id,
                "file_name": str(item.get("fileName") or item.get("file_name") or item.get("name") or f"resume_{idx + 1}.pdf"),
                "file_size": str(item.get("fileSize") or item.get("file_size") or item.get("size") or ""),
                "uploaded_at": str(item.get("uploadedAt") or item.get("uploaded_at") or now),
                "extracted_text": encrypt_text(extracted_text),
                "skills_json": item.get("skills") or [],
                "metadata_json": {"_enc": encrypt_text(json.dumps(safe_meta))},
                "is_primary": bool(item.get("isPrimary", idx == 0)),
                "deleted_at": None,
                "deleted_by": None,
                "created_at": now,
                "updated_at": now,
            })
        if payloads:
            sb.upsert("candidate_dossiers", payloads, on_conflict="user_id,file_name")
    else:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM candidate_dossiers WHERE user_id = ? OR clerk_user_id = ?", (owner_uid, user_id))
        for idx, item in enumerate(items):
            item_id = str(item.get("id") or f"dos_{uuid.uuid4().hex[:10]}")
            file_name = str(item.get("fileName") or item.get("file_name") or item.get("name") or f"resume_{idx + 1}.pdf")
            file_size = str(item.get("fileSize") or item.get("file_size") or item.get("size") or "")
            uploaded_at = str(item.get("uploadedAt") or item.get("uploaded_at") or now)
            extracted_text = str(item.get("extractedText") or item.get("extracted_text") or item.get("text") or "")
            safe_meta = {k: v for k, v in item.items() if k not in ("extractedText", "extracted_text", "text")}
            skills = item.get("skills") or []
            is_primary = 1 if item.get("isPrimary", idx == 0) else 0
            cursor.execute("""
                INSERT OR REPLACE INTO candidate_dossiers (
                    id, user_id, clerk_user_id, file_name, file_size, uploaded_at,
                    extracted_text, skills_json, metadata_json, is_primary, deleted_at, deleted_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
            """, (
                item_id, owner_uid, user_id, file_name, file_size, uploaded_at,
                encrypt_text(extracted_text), json.dumps(skills), encrypt_json_payload(safe_meta), is_primary, now, now,
            ))
        conn.commit()
        conn.close()

    return get_user_dossier(user_id)


def get_user_dossier(user_id: str, include_deleted: bool = False) -> List[Dict[str, Any]]:
    if not user_id:
        return []
    rows: List[Dict[str, Any]] = []

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            del_filter = "" if include_deleted else "AND deleted_at IS NULL"
            cur.execute(
                f"SELECT {_DOSSIER_COLS} FROM candidate_dossiers WHERE (user_id = %s OR clerk_user_id = %s) {del_filter} ORDER BY created_at DESC",
                (user_id, user_id),
            )
            rows = [dict(r) for r in cur.fetchall()]
    elif (sb := _use_supabase_rest()):
        filters = {"or": f"(user_id.eq.{user_id},clerk_user_id.eq.{user_id})"}
        if not include_deleted:
            filters["deleted_at"] = "is.null"
        rows = sb.select("candidate_dossiers", filters, order="created_at.desc", columns=_DOSSIER_COLS.replace(" ", ""))
    else:
        conn = get_connection()
        cursor = conn.cursor()
        del_filter = "" if include_deleted else "AND deleted_at IS NULL"
        cursor.execute(
            f"SELECT {_DOSSIER_COLS} FROM candidate_dossiers WHERE (user_id = ? OR clerk_user_id = ?) {del_filter} ORDER BY created_at DESC",
            (user_id, user_id),
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()

    result = []
    for r in rows:
        meta = decrypt_json_payload(r.get("metadata_json"), default={})
        if not isinstance(meta, dict):
            meta = {}
        skills = r.get("skills_json")
        if isinstance(skills, str):
            try:
                skills = json.loads(skills)
            except Exception:
                skills = []
        dec_extracted = decrypt_text(r.get("extracted_text"))
        entry = dict(meta or {})
        entry.update({
            "id": r.get("id"),
            "fileName": r.get("file_name") or entry.get("fileName") or "",
            "file_name": r.get("file_name") or entry.get("file_name") or "",
            "fileSize": r.get("file_size") or entry.get("fileSize") or "",
            "uploadedAt": r.get("uploaded_at") or entry.get("uploadedAt") or "",
            "extractedText": dec_extracted or entry.get("extractedText") or "",
            "skills": skills or entry.get("skills") or [],
            "isPrimary": bool(r.get("is_primary", True)),
            "deleted_at": r.get("deleted_at"),
        })
        result.append(entry)
    return result


# -----------------------------------------------------------------------------
# Interviews Persistence
# -----------------------------------------------------------------------------
def save_interview(interview: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
    data = dict(interview or {})
    data.update(kwargs)
    room_code = data.get("room_code") or data.get("roomCode") or data.get("id")
    if not room_code:
        room_code = f"ZAV-{str(uuid.uuid4())[:8].upper()}"

    user_id = (data.get("user_id") or data.get("clerk_user_id") or "").strip()
    user_email = (data.get("user_email") or data.get("email") or "").strip().lower()

    if not user_id and user_email:
        u = get_user_by_email(user_email)
        if u:
            user_id = u.get("clerk_user_id") or u["id"]
    elif user_id and not user_email:
        u = get_user_by_id(user_id)
        if u:
            user_email = u["email"]

    clerk_uid = (data.get("clerk_user_id") or user_id or "").strip()
    candidate_name = data.get("candidate_name") or data.get("name") or "Candidate"
    role = data.get("role") or "Full Stack AI Engineer"
    company = data.get("company") or data.get("organization") or data.get("org") or "Zavran AI Partner"
    interviewer = data.get("interviewer") or data.get("interviewer_name") or "Zaroon"
    date_val = data.get("date") or datetime.now(timezone.utc).strftime("%B %d, %Y")
    time_val = data.get("time") or data.get("timeSlot") or "10:00 AM"
    status = data.get("status") or "scheduled"
    score = data.get("score")
    recommendation = data.get("recommendation")
    now = datetime.now(timezone.utc).isoformat()
    scheduled_epoch = data.get("scheduled_epoch") or data.get("scheduledAt") or _parse_scheduled_epoch(date_val, time_val)
    started_epoch = data.get("started_epoch")
    completed_epoch = data.get("completed_epoch")
    report_available_epoch = data.get("report_available_epoch")
    duration_seconds = int(data.get("duration_seconds") or 0)
    completion_reason = data.get("completion_reason")

    rec = {
        "id": room_code,
        "room_code": room_code,
        "user_id": user_id,
        "clerk_user_id": clerk_uid,
        "user_email": user_email,
        "candidate_name": candidate_name,
        "role": role,
        "company": company,
        "interviewer": interviewer,
        "date": date_val,
        "time": time_val,
        "status": status,
        "score": score,
        "recommendation": recommendation,
        "scheduled_epoch": scheduled_epoch,
        "started_epoch": started_epoch,
        "completed_epoch": completed_epoch,
        "report_available_epoch": report_available_epoch,
        "duration_seconds": duration_seconds,
        "completion_reason": completion_reason,
    }

    if _use_postgres():
        with postgres_cursor(clerk_user_id=clerk_uid or None) as cur:
            cur.execute("""
                INSERT INTO interviews (
                    id, room_code, user_id, clerk_user_id, user_email, candidate_name, role, company,
                    interviewer, date, time, status, score, recommendation, scheduled_epoch,
                    started_epoch, completed_epoch, report_available_epoch, duration_seconds,
                    completion_reason, created_at, updated_at
                ) VALUES (
                    %(id)s, %(room_code)s, %(user_id)s, %(clerk_user_id)s, %(user_email)s,
                    %(candidate_name)s, %(role)s, %(company)s, %(interviewer)s, %(date)s, %(time)s,
                    %(status)s, %(score)s, %(recommendation)s, %(scheduled_epoch)s,
                    %(started_epoch)s, %(completed_epoch)s, %(report_available_epoch)s,
                    %(duration_seconds)s, %(completion_reason)s, NOW(), NOW()
                )
                ON CONFLICT (room_code) DO UPDATE SET
                    user_id = COALESCE(NULLIF(EXCLUDED.user_id, ''), interviews.user_id),
                    clerk_user_id = COALESCE(NULLIF(EXCLUDED.clerk_user_id, ''), interviews.clerk_user_id),
                    user_email = COALESCE(NULLIF(EXCLUDED.user_email, ''), interviews.user_email),
                    candidate_name = EXCLUDED.candidate_name,
                    role = EXCLUDED.role,
                    company = EXCLUDED.company,
                    interviewer = EXCLUDED.interviewer,
                    date = EXCLUDED.date,
                    time = EXCLUDED.time,
                    status = EXCLUDED.status,
                    score = COALESCE(EXCLUDED.score, interviews.score),
                    recommendation = COALESCE(EXCLUDED.recommendation, interviews.recommendation),
                    scheduled_epoch = COALESCE(EXCLUDED.scheduled_epoch, interviews.scheduled_epoch),
                    started_epoch = COALESCE(EXCLUDED.started_epoch, interviews.started_epoch),
                    completed_epoch = COALESCE(EXCLUDED.completed_epoch, interviews.completed_epoch),
                    report_available_epoch = COALESCE(EXCLUDED.report_available_epoch, interviews.report_available_epoch),
                    duration_seconds = GREATEST(EXCLUDED.duration_seconds, interviews.duration_seconds),
                    completion_reason = COALESCE(EXCLUDED.completion_reason, interviews.completion_reason),
                    updated_at = NOW()
            """, rec)
    elif (sb := _use_supabase_rest()):
        payload = dict(rec)
        payload["created_at"] = now
        payload["updated_at"] = now
        sb.upsert("interviews", payload, on_conflict="room_code")
    else:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO interviews (
                id, room_code, user_id, clerk_user_id, user_email, candidate_name, role, company,
                interviewer, date, time, status, score, recommendation, scheduled_epoch,
                started_epoch, completed_epoch, report_available_epoch, duration_seconds,
                completion_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            room_code, room_code, user_id, clerk_uid, user_email, candidate_name, role, company,
            interviewer, date_val, time_val, status, score, recommendation, scheduled_epoch,
            started_epoch, completed_epoch, report_available_epoch, duration_seconds,
            completion_reason, now, now,
        ))
        conn.commit()
        conn.close()

    return _normalize_interview_dict(rec)


def get_user_interviews(
    email: Optional[str] = None,
    user_id: Optional[str] = None,
    include_deleted: bool = False,
    limit: Optional[int] = None,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    del_filter = "" if include_deleted else "AND deleted_at IS NULL"
    safe_limit = max(1, min(500, int(limit))) if limit is not None else None
    safe_offset = max(0, int(offset or 0))
    pg_page = f" LIMIT {safe_limit} OFFSET {safe_offset}" if safe_limit is not None else ""
    sq_page = f" LIMIT {safe_limit} OFFSET {safe_offset}" if safe_limit is not None else ""

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            if user_id:
                cur.execute(
                    f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE (clerk_user_id = %s OR user_id = %s) {del_filter} ORDER BY created_at DESC{pg_page}",
                    (user_id, user_id),
                )
            elif email:
                cur.execute(
                    f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE LOWER(user_email) = %s {del_filter} ORDER BY created_at DESC{pg_page}",
                    (email.strip().lower(),),
                )
            else:
                return []
            rows = [dict(r) for r in cur.fetchall()]
    elif (sb := _use_supabase_rest()):
        if user_id:
            filters = {"or": f"(clerk_user_id.eq.{user_id},user_id.eq.{user_id})"}
        elif email:
            filters = {"user_email": f"ilike.{email.strip().lower()}"}
        else:
            return []
        if not include_deleted:
            filters["deleted_at"] = "is.null"
        rows = sb.select("interviews", filters, order="created_at.desc", limit=safe_limit, columns=_INTERVIEW_COLS.replace(" ", ""))
    else:
        conn = get_connection()
        cursor = conn.cursor()
        if user_id:
            cursor.execute(
                f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE (clerk_user_id = ? OR user_id = ?) {del_filter} ORDER BY created_at DESC{sq_page}",
                (user_id, user_id),
            )
        elif email:
            cursor.execute(
                f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE LOWER(user_email) = ? {del_filter} ORDER BY created_at DESC{sq_page}",
                (email.strip().lower(),),
            )
        else:
            conn.close()
            return []
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()

    return [_normalize_interview_dict(r) for r in rows]


def get_interview_by_room_code(room_code: str, user_id: Optional[str] = None, include_deleted: bool = False) -> Optional[Dict[str, Any]]:
    if not room_code:
        return None
    row: Optional[Dict[str, Any]] = None
    del_filter = "" if include_deleted else "AND deleted_at IS NULL"

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE room_code = %s {del_filter} LIMIT 1", (room_code,))
            res = cur.fetchone()
            row = dict(res) if res else None
    elif (sb := _use_supabase_rest()):
        filters = {"room_code": f"eq.{room_code}"}
        if not include_deleted:
            filters["deleted_at"] = "is.null"
        rows = sb.select("interviews", filters, limit=1, columns=_INTERVIEW_COLS.replace(" ", ""))
        row = rows[0] if rows else None
    else:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(f"SELECT {_INTERVIEW_COLS} FROM interviews WHERE room_code = ? {del_filter}", (room_code,))
        res = cursor.fetchone()
        conn.close()
        row = dict(res) if res else None

    return _normalize_interview_dict(row) if row else None


def update_interview_status(
    room_code: str,
    status: str,
    score: Optional[float] = None,
    recommendation: Optional[str] = None,
    email: Optional[str] = None,
    user_id: Optional[str] = None,
    started_epoch: Optional[float] = None,
    completed_epoch: Optional[float] = None,
    report_available_epoch: Optional[float] = None,
    duration_seconds: Optional[int] = None,
    completion_reason: Optional[str] = None,
) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    fields: Dict[str, Any] = {"status": status, "updated_at": now}
    if score is not None:
        fields["score"] = score
    if recommendation is not None:
        fields["recommendation"] = recommendation
    if started_epoch is not None:
        fields["started_epoch"] = started_epoch
    if completed_epoch is not None:
        fields["completed_epoch"] = completed_epoch
    if report_available_epoch is not None:
        fields["report_available_epoch"] = report_available_epoch
    if duration_seconds is not None:
        fields["duration_seconds"] = duration_seconds
    if completion_reason is not None:
        fields["completion_reason"] = completion_reason

    if _use_postgres():
        set_clauses = [f"{k} = %s" for k in fields.keys()]
        params: List[Any] = list(fields.values()) + [room_code]
        where_clauses = ["room_code = %s"]
        if user_id:
            where_clauses.append("(clerk_user_id = %s OR user_id = %s)")
            params.extend([user_id, user_id])
        elif email:
            where_clauses.append("LOWER(user_email) = %s")
            params.append(email.strip().lower())
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                f"UPDATE interviews SET {', '.join(set_clauses)} WHERE {' AND '.join(where_clauses)}",
                tuple(params),
            )
            return cur.rowcount > 0

    if (sb := _use_supabase_rest()):
        filters = {"room_code": f"eq.{room_code}"}
        if user_id:
            filters["or"] = f"(clerk_user_id.eq.{user_id},user_id.eq.{user_id})"
        elif email:
            filters["user_email"] = f"ilike.{email.strip().lower()}"
        updated_rows = sb.update("interviews", filters, fields)
        return len(updated_rows) > 0

    conn = get_connection()
    cursor = conn.cursor()
    set_clauses = [f"{k} = ?" for k in fields.keys()]
    params = list(fields.values()) + [room_code]
    where_clauses = ["room_code = ?"]
    if user_id:
        where_clauses.append("(clerk_user_id = ? OR user_id = ?)")
        params.extend([user_id, user_id])
    elif email:
        where_clauses.append("LOWER(user_email) = ?")
        params.append(email.strip().lower())

    cursor.execute(
        f"UPDATE interviews SET {', '.join(set_clauses)} WHERE {' AND '.join(where_clauses)}",
        tuple(params),
    )
    updated = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def delete_interview(room_code: str, email: Optional[str] = None, user_id: Optional[str] = None, permanent: bool = False) -> bool:
    if not permanent:
        return soft_delete_interview(room_code=room_code, email=email, user_id=user_id, actor_id=user_id or "system")

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            if user_id:
                cur.execute(
                    "DELETE FROM interviews WHERE room_code = %s AND (clerk_user_id = %s OR user_id = %s)",
                    (room_code, user_id, user_id),
                )
            elif email:
                cur.execute(
                    "DELETE FROM interviews WHERE room_code = %s AND LOWER(user_email) = %s",
                    (room_code, email.strip().lower()),
                )
            else:
                cur.execute("DELETE FROM interviews WHERE room_code = %s", (room_code,))
            return cur.rowcount > 0

    if (sb := _use_supabase_rest()):
        filters = {"room_code": f"eq.{room_code}"}
        if user_id:
            filters["or"] = f"(clerk_user_id.eq.{user_id},user_id.eq.{user_id})"
        elif email:
            filters["user_email"] = f"ilike.{email.strip().lower()}"
        deleted_rows = sb.delete("interviews", filters)
        return len(deleted_rows) > 0

    conn = get_connection()
    cursor = conn.cursor()
    if user_id:
        cursor.execute(
            "DELETE FROM interviews WHERE room_code = ? AND (clerk_user_id = ? OR user_id = ?)",
            (room_code, user_id, user_id),
        )
    elif email:
        cursor.execute(
            "DELETE FROM interviews WHERE room_code = ? AND LOWER(user_email) = ?",
            (room_code, email.strip().lower()),
        )
    else:
        cursor.execute("DELETE FROM interviews WHERE room_code = ?", (room_code,))
    deleted = cursor.rowcount > 0
    if deleted:
        for child_tbl in ["interview_plans", "interview_qa_pairs", "interview_reports", "monitoring_events", "monitoring_consents"]:
            cursor.execute(f"DELETE FROM {child_tbl} WHERE interview_id = ?", (room_code,))
    conn.commit()
    conn.close()
    return deleted


def soft_delete_interview(
    room_code: str,
    email: Optional[str] = None,
    user_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    retention_days: int = 90,
) -> bool:
    """Marks an interview (and child Q&A/report) as soft-deleted for controlled recovery."""
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    retention_until = datetime.fromtimestamp(now_dt.timestamp() + max(1, retention_days) * 86400, tz=timezone.utc).isoformat()
    actor = actor_id or user_id or "system"

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            if user_id:
                cur.execute(
                    "UPDATE interviews SET deleted_at = NOW(), deleted_by = %s, retention_until = %s, updated_at = NOW() WHERE room_code = %s AND deleted_at IS NULL AND (clerk_user_id = %s OR user_id = %s)",
                    (actor, retention_until, room_code, user_id, user_id),
                )
            elif email:
                cur.execute(
                    "UPDATE interviews SET deleted_at = NOW(), deleted_by = %s, retention_until = %s, updated_at = NOW() WHERE room_code = %s AND deleted_at IS NULL AND LOWER(user_email) = %s",
                    (actor, retention_until, room_code, email.strip().lower()),
                )
            else:
                cur.execute(
                    "UPDATE interviews SET deleted_at = NOW(), deleted_by = %s, retention_until = %s, updated_at = NOW() WHERE room_code = %s AND deleted_at IS NULL",
                    (actor, retention_until, room_code),
                )
            updated = cur.rowcount > 0
            if updated:
                cur.execute("UPDATE interview_qa_pairs SET deleted_at = NOW(), deleted_by = %s WHERE interview_id = %s", (actor, room_code))
                cur.execute("UPDATE interview_reports SET deleted_at = NOW(), deleted_by = %s, retention_until = %s WHERE interview_id = %s", (actor, retention_until, room_code))
            return updated

    if (sb := _use_supabase_rest()):
        filters = {"room_code": f"eq.{room_code}", "deleted_at": "is.null"}
        if user_id:
            filters["or"] = f"(clerk_user_id.eq.{user_id},user_id.eq.{user_id})"
        elif email:
            filters["user_email"] = f"ilike.{email.strip().lower()}"
        rows = sb.update("interviews", filters, {"deleted_at": now, "deleted_by": actor, "retention_until": retention_until, "updated_at": now})
        if rows:
            try:
                sb.update("interview_reports", {"interview_id": f"eq.{room_code}"}, {"deleted_at": now, "deleted_by": actor, "retention_until": retention_until})
            except Exception:
                pass
        return len(rows) > 0

    conn = get_connection()
    cursor = conn.cursor()
    if user_id:
        cursor.execute(
            "UPDATE interviews SET deleted_at = ?, deleted_by = ?, retention_until = ?, updated_at = ? WHERE room_code = ? AND deleted_at IS NULL AND (clerk_user_id = ? OR user_id = ?)",
            (now, actor, retention_until, now, room_code, user_id, user_id),
        )
    elif email:
        cursor.execute(
            "UPDATE interviews SET deleted_at = ?, deleted_by = ?, retention_until = ?, updated_at = ? WHERE room_code = ? AND deleted_at IS NULL AND LOWER(user_email) = ?",
            (now, actor, retention_until, now, room_code, email.strip().lower()),
        )
    else:
        cursor.execute(
            "UPDATE interviews SET deleted_at = ?, deleted_by = ?, retention_until = ?, updated_at = ? WHERE room_code = ? AND deleted_at IS NULL",
            (now, actor, retention_until, now, room_code),
        )
    updated = cursor.rowcount > 0
    if updated:
        cursor.execute("UPDATE interview_qa_pairs SET deleted_at = ?, deleted_by = ? WHERE interview_id = ?", (now, actor, room_code))
        cursor.execute("UPDATE interview_reports SET deleted_at = ?, deleted_by = ?, retention_until = ? WHERE interview_id = ?", (now, actor, retention_until, room_code))
    conn.commit()
    conn.close()
    return updated


def restore_interview(room_code: str, user_id: Optional[str] = None) -> bool:
    """Restores a soft-deleted interview and its associated Q&A/report records."""
    now = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            if user_id:
                cur.execute(
                    "UPDATE interviews SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = NOW() WHERE room_code = %s AND deleted_at IS NOT NULL AND (clerk_user_id = %s OR user_id = %s)",
                    (room_code, user_id, user_id),
                )
            else:
                cur.execute(
                    "UPDATE interviews SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = NOW() WHERE room_code = %s AND deleted_at IS NOT NULL",
                    (room_code,),
                )
            restored = cur.rowcount > 0
            if restored:
                cur.execute("UPDATE interview_qa_pairs SET deleted_at = NULL, deleted_by = NULL WHERE interview_id = %s", (room_code,))
                cur.execute("UPDATE interview_reports SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL WHERE interview_id = %s", (room_code,))
            return restored

    if (sb := _use_supabase_rest()):
        filters = {"room_code": f"eq.{room_code}", "deleted_at": "not.is.null"}
        if user_id:
            filters["or"] = f"(clerk_user_id.eq.{user_id},user_id.eq.{user_id})"
        rows = sb.update("interviews", filters, {"deleted_at": None, "deleted_by": None, "retention_until": None, "updated_at": now})
        if rows:
            try:
                sb.update("interview_reports", {"interview_id": f"eq.{room_code}"}, {"deleted_at": None, "deleted_by": None, "retention_until": None})
            except Exception:
                pass
        return len(rows) > 0

    conn = get_connection()
    cursor = conn.cursor()
    if user_id:
        cursor.execute(
            "UPDATE interviews SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = ? WHERE room_code = ? AND deleted_at IS NOT NULL AND (clerk_user_id = ? OR user_id = ?)",
            (now, room_code, user_id, user_id),
        )
    else:
        cursor.execute(
            "UPDATE interviews SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = ? WHERE room_code = ? AND deleted_at IS NOT NULL",
            (now, room_code),
        )
    restored = cursor.rowcount > 0
    if restored:
        cursor.execute("UPDATE interview_qa_pairs SET deleted_at = NULL, deleted_by = NULL WHERE interview_id = ?", (room_code,))
        cursor.execute("UPDATE interview_reports SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL WHERE interview_id = ?", (room_code,))
    conn.commit()
    conn.close()
    return restored


# -----------------------------------------------------------------------------
# Interview Plans, Q&A Pairs, Reports & Analytics
# -----------------------------------------------------------------------------
def _ensure_parent_interview_for_fk(interview_id: str, user_id: str = "", role: str = "Technical Assessment"):
    if not interview_id:
        return
    if get_interview_by_room_code(interview_id, user_id=user_id or None):
        return
    save_interview(
        room_code=interview_id,
        user_id=user_id,
        clerk_user_id=user_id,
        user_email=f"{user_id}@zaveran.ai" if user_id else "candidate@zaveran.ai",
        role=role,
        status="in_progress",
    )


def save_interview_plan(interview_id: str, user_id: str, target_role: str, plan_dict: Dict[str, Any]) -> bool:
    if not interview_id:
        return False
    plan_id = f"plan_{interview_id}"
    now = datetime.now(timezone.utc).isoformat()

    if _use_postgres():
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id, role=target_role)
        with postgres_cursor(clerk_user_id=user_id or None) as cur:
            cur.execute("""
                INSERT INTO interview_plans (id, interview_id, user_id, clerk_user_id, target_role, plan_json, prepared_at)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, NOW())
                ON CONFLICT (interview_id) DO UPDATE SET
                    user_id = COALESCE(NULLIF(EXCLUDED.user_id, ''), interview_plans.user_id),
                    clerk_user_id = COALESCE(NULLIF(EXCLUDED.clerk_user_id, ''), interview_plans.clerk_user_id),
                    target_role = EXCLUDED.target_role,
                    plan_json = EXCLUDED.plan_json,
                    prepared_at = NOW()
            """, (plan_id, interview_id, user_id, user_id, target_role, json.dumps(plan_dict)))
        return True

    if (sb := _use_supabase_rest()):
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id, role=target_role)
        sb.upsert("interview_plans", {
            "id": plan_id,
            "interview_id": interview_id,
            "user_id": user_id,
            "clerk_user_id": user_id,
            "target_role": target_role,
            "plan_json": plan_dict,
            "prepared_at": now,
        }, on_conflict="interview_id")
        return True

    conn = get_connection()
    conn.execute("""
        INSERT OR REPLACE INTO interview_plans (
            id, interview_id, user_id, clerk_user_id, target_role, plan_json, prepared_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (plan_id, interview_id, user_id, user_id, target_role, json.dumps(plan_dict), now))
    conn.commit()
    conn.close()
    return True


def get_interview_plan(interview_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not interview_id:
        return None
    row = None
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(f"SELECT {_PLAN_COLS} FROM interview_plans WHERE interview_id = %s LIMIT 1", (interview_id,))
            res = cur.fetchone()
            row = dict(res) if res else None
    elif (sb := _use_supabase_rest()):
        rows = sb.select("interview_plans", {"interview_id": f"eq.{interview_id}"}, limit=1, columns=_PLAN_COLS.replace(" ", ""))
        row = rows[0] if rows else None
    else:
        conn = get_connection()
        res = conn.execute(f"SELECT {_PLAN_COLS} FROM interview_plans WHERE interview_id = ?", (interview_id,)).fetchone()
        conn.close()
        row = dict(res) if res else None

    if not row:
        return None
    plan = row.get("plan_json")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except Exception:
            plan = None
    row["plan"] = plan
    return row


def save_qa_pair(
    interview_id: str,
    question_id: str,
    question_text: str,
    answer_text: str,
    score: float = 0.0,
    feedback: str = "",
    question_index: int = 0,
    user_id: str = "",
    topic: str = "",
    concepts_demonstrated: Optional[List[str]] = None,
    concepts_missing: Optional[List[str]] = None,
    incorrect_claims: Optional[List[str]] = None,
    depth_level: int = 2,
    interviewer_response: str = "",
    reference_concepts: Optional[List[str]] = None,
) -> str:
    pair_id = f"qa_{interview_id}_{question_index}"
    now_epoch = time.time()
    cd_list = list(concepts_demonstrated or [])
    cm_list = list(concepts_missing or [])
    ic_list = list(incorrect_claims or [])
    rc_list = list(reference_concepts or [])
    enc_answer = encrypt_text(answer_text)

    if _use_postgres():
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id)
        with postgres_cursor(clerk_user_id=user_id or None) as cur:
            cur.execute("""
                INSERT INTO interview_qa_pairs (
                    id, interview_id, user_id, clerk_user_id, question_index, question_id, question_text,
                    topic, reference_concepts, candidate_answer, concepts_demonstrated, concepts_missing,
                    incorrect_claims, depth_level, score, scoring_rationale, interviewer_response, answered_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s::jsonb, %s, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s, %s, %s, %s, %s
                )
                ON CONFLICT (interview_id, question_index) DO UPDATE SET
                    question_id = EXCLUDED.question_id,
                    question_text = EXCLUDED.question_text,
                    topic = EXCLUDED.topic,
                    reference_concepts = EXCLUDED.reference_concepts,
                    candidate_answer = EXCLUDED.candidate_answer,
                    concepts_demonstrated = EXCLUDED.concepts_demonstrated,
                    concepts_missing = EXCLUDED.concepts_missing,
                    incorrect_claims = EXCLUDED.incorrect_claims,
                    depth_level = EXCLUDED.depth_level,
                    score = EXCLUDED.score,
                    scoring_rationale = EXCLUDED.scoring_rationale,
                    interviewer_response = EXCLUDED.interviewer_response,
                    answered_at = EXCLUDED.answered_at
            """, (
                pair_id, interview_id, user_id, user_id, question_index, question_id, question_text,
                topic, json.dumps(rc_list), enc_answer, json.dumps(cd_list), json.dumps(cm_list),
                json.dumps(ic_list), depth_level, score, feedback, interviewer_response, now_epoch,
            ))
        return pair_id

    if (sb := _use_supabase_rest()):
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id)
        sb.upsert("interview_qa_pairs", {
            "id": pair_id,
            "interview_id": interview_id,
            "user_id": user_id,
            "clerk_user_id": user_id,
            "question_index": question_index,
            "question_id": question_id,
            "question_text": question_text,
            "topic": topic,
            "reference_concepts": rc_list,
            "candidate_answer": enc_answer,
            "concepts_demonstrated": cd_list,
            "concepts_missing": cm_list,
            "incorrect_claims": ic_list,
            "depth_level": depth_level,
            "score": score,
            "scoring_rationale": feedback,
            "interviewer_response": interviewer_response,
            "answered_at": now_epoch,
        }, on_conflict="interview_id,question_index")
        return pair_id

    conn = get_connection()
    conn.execute("""
        INSERT OR REPLACE INTO interview_qa_pairs (
            id, interview_id, user_id, clerk_user_id, question_index, question_id, question_text,
            topic, reference_concepts, candidate_answer, concepts_demonstrated, concepts_missing,
            incorrect_claims, depth_level, score, scoring_rationale, interviewer_response, answered_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        pair_id, interview_id, user_id, user_id, question_index, question_id, question_text,
        topic, json.dumps(rc_list), enc_answer, json.dumps(cd_list), json.dumps(cm_list),
        json.dumps(ic_list), depth_level, score, feedback, interviewer_response, now_epoch,
    ))
    conn.commit()
    conn.close()
    return pair_id


def get_qa_pairs(interview_id: str, user_id: Optional[str] = None, include_deleted: bool = False) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    del_filter = "" if include_deleted else "AND deleted_at IS NULL"
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                f"SELECT {_QA_COLS} FROM interview_qa_pairs WHERE interview_id = %s {del_filter} ORDER BY question_index ASC",
                (interview_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
    elif (sb := _use_supabase_rest()):
        filters = {"interview_id": f"eq.{interview_id}"}
        if not include_deleted:
            filters["deleted_at"] = "is.null"
        rows = sb.select("interview_qa_pairs", filters, order="question_index.asc", columns=_QA_COLS.replace(" ", ""))
    else:
        conn = get_connection()
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT {_QA_COLS} FROM interview_qa_pairs WHERE interview_id = ? {del_filter} ORDER BY question_index ASC",
                (interview_id,),
            ).fetchall()
        ]
        conn.close()

    results = []
    for d in rows:
        dec_ans = decrypt_text(d.get("candidate_answer"))
        d["candidate_answer"] = dec_ans
        d["answer_text"] = dec_ans
        for json_col in ["reference_concepts", "concepts_demonstrated", "concepts_missing", "incorrect_claims"]:
            val = d.get(json_col)
            if isinstance(val, str):
                try:
                    d[json_col] = json.loads(val)
                except Exception:
                    d[json_col] = []
        results.append(d)
    return results


def save_interview_report(
    interview_id: str,
    candidate_id: str = "",
    report: Optional[Dict[str, Any]] = None,
    overall_score: float = 80.0,
    status: str = "completed",
    completed_at: float = 0.0,
    available_at: float = 0.0,
    **kwargs,
) -> Dict[str, Any]:
    rep_dict = dict(report or {})
    rep_dict.update(kwargs)
    if "overall_score" not in rep_dict:
        rep_dict["overall_score"] = overall_score
    else:
        overall_score = float(rep_dict["overall_score"])

    if not completed_at:
        completed_at = time.time()
    if not available_at:
        available_at = completed_at + 600.0

    report_id = f"rep_{interview_id}"
    clerk_uid = candidate_id or rep_dict.get("clerk_user_id") or ""
    enc_report_json = encrypt_json_payload(rep_dict)

    if _use_postgres():
        _ensure_parent_interview_for_fk(interview_id, user_id=clerk_uid, role=rep_dict.get("role", "Technical Assessment"))
        with postgres_cursor(clerk_user_id=clerk_uid or None) as cur:
            cur.execute("""
                INSERT INTO interview_reports (
                    id, interview_id, candidate_id, clerk_user_id, overall_score,
                    status, completed_at, available_at, report_json, deleted_at, deleted_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, NULL, NULL, NOW(), NOW())
                ON CONFLICT (interview_id) DO UPDATE SET
                    candidate_id = COALESCE(NULLIF(EXCLUDED.candidate_id, ''), interview_reports.candidate_id),
                    clerk_user_id = COALESCE(NULLIF(EXCLUDED.clerk_user_id, ''), interview_reports.clerk_user_id),
                    overall_score = EXCLUDED.overall_score,
                    status = EXCLUDED.status,
                    completed_at = EXCLUDED.completed_at,
                    available_at = EXCLUDED.available_at,
                    report_json = EXCLUDED.report_json,
                    deleted_at = NULL,
                    deleted_by = NULL,
                    updated_at = NOW()
            """, (
                report_id, interview_id, clerk_uid, clerk_uid,
                float(overall_score), status, float(completed_at), float(available_at), enc_report_json,
            ))
    elif (sb := _use_supabase_rest()):
        _ensure_parent_interview_for_fk(interview_id, user_id=clerk_uid, role=rep_dict.get("role", "Technical Assessment"))
        now = datetime.now(timezone.utc).isoformat()
        sb.upsert("interview_reports", {
            "id": report_id,
            "interview_id": interview_id,
            "candidate_id": clerk_uid,
            "clerk_user_id": clerk_uid,
            "overall_score": float(overall_score),
            "status": status,
            "completed_at": float(completed_at),
            "available_at": float(available_at),
            "report_json": json.loads(enc_report_json),
            "deleted_at": None,
            "deleted_by": None,
            "created_at": now,
            "updated_at": now,
        }, on_conflict="interview_id")
    else:
        conn = get_connection()
        conn.execute("""
            INSERT OR REPLACE INTO interview_reports (
                id, interview_id, candidate_id, clerk_user_id, overall_score,
                status, completed_at, available_at, report_json, deleted_at, deleted_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
        """, (
            report_id, interview_id, clerk_uid, clerk_uid,
            float(overall_score), status, float(completed_at), float(available_at), enc_report_json,
        ))
        conn.commit()
        conn.close()

    # Keep parent interview row synchronized with completed status, score & recommendation
    interview_status = "unsuccessful" if str(status).lower() in ("unsuccessful", "failed", "terminated") else "completed"
    update_interview_status(
        room_code=interview_id,
        status=interview_status,
        score=float(overall_score),
        recommendation=rep_dict.get("status") or status,
        completed_epoch=float(completed_at),
        report_available_epoch=float(available_at),
    )

    return {"id": report_id, "available_at": available_at}


def get_interview_report(interview_id: str, user_id: Optional[str] = None, include_deleted: bool = False) -> Optional[Dict[str, Any]]:
    row = None
    del_filter = "" if include_deleted else "AND deleted_at IS NULL"
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(f"SELECT {_REPORT_COLS} FROM interview_reports WHERE interview_id = %s {del_filter} LIMIT 1", (interview_id,))
            res = cur.fetchone()
            row = dict(res) if res else None
    elif (sb := _use_supabase_rest()):
        filters = {"interview_id": f"eq.{interview_id}"}
        if not include_deleted:
            filters["deleted_at"] = "is.null"
        rows = sb.select("interview_reports", filters, limit=1, columns=_REPORT_COLS.replace(" ", ""))
        row = rows[0] if rows else None
    else:
        conn = get_connection()
        res = conn.execute(f"SELECT {_REPORT_COLS} FROM interview_reports WHERE interview_id = ? {del_filter}", (interview_id,)).fetchone()
        conn.close()
        row = dict(res) if res else None

    if not row:
        return None
    row["report"] = decrypt_json_payload(row.get("report_json"), default=None)
    return row


# -----------------------------------------------------------------------------
# Monitoring Events, Consents, Email Logs & Dashboard Analytics
# -----------------------------------------------------------------------------
def record_monitoring_event(
    interview_id: str,
    candidate_id: str,
    signal_type: str,
    confidence: float = 1.0,
    severity: str = "warn",
    inconclusive: bool = False,
    has_evidence: bool = False,
    evidence_uri: Optional[str] = None,
    details: str = "",
) -> str:
    ev_id = f"mev_{uuid.uuid4().hex[:10]}"
    now = time.time()
    if _use_postgres():
        _ensure_parent_interview_for_fk(interview_id, user_id=candidate_id)
        with postgres_cursor(clerk_user_id=candidate_id or None) as cur:
            cur.execute("""
                INSERT INTO monitoring_events (
                    id, interview_id, candidate_id, clerk_user_id, signal_type, confidence,
                    severity, inconclusive, has_evidence, evidence_uri, details, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                ev_id, interview_id, candidate_id, candidate_id, signal_type, float(confidence),
                severity, bool(inconclusive), bool(has_evidence), evidence_uri, details, now,
            ))
    elif (sb := _use_supabase_rest()):
        _ensure_parent_interview_for_fk(interview_id, user_id=candidate_id)
        sb.upsert("monitoring_events", {
            "id": ev_id,
            "interview_id": interview_id,
            "candidate_id": candidate_id,
            "clerk_user_id": candidate_id,
            "signal_type": signal_type,
            "confidence": float(confidence),
            "severity": severity,
            "inconclusive": bool(inconclusive),
            "has_evidence": bool(has_evidence),
            "evidence_uri": evidence_uri,
            "details": details,
            "created_at": now,
        }, on_conflict="id")
    else:
        conn = get_connection()
        conn.execute("""
            INSERT INTO monitoring_events (
                id, interview_id, candidate_id, clerk_user_id, signal_type, confidence,
                severity, inconclusive, has_evidence, evidence_uri, details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            ev_id, interview_id, candidate_id, candidate_id, signal_type, float(confidence),
            severity, 1 if inconclusive else 0, 1 if has_evidence else 0, evidence_uri, details, now,
        ))
        conn.commit()
        conn.close()
    return ev_id


def get_monitoring_events(interview_id: str, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(f"SELECT {_MONITORING_COLS} FROM monitoring_events WHERE interview_id = %s ORDER BY created_at ASC", (interview_id,))
            return [dict(r) for r in cur.fetchall()]
    if (sb := _use_supabase_rest()):
        return sb.select("monitoring_events", {"interview_id": f"eq.{interview_id}"}, order="created_at.asc", columns=_MONITORING_COLS.replace(" ", ""))
    conn = get_connection()
    rows = [dict(r) for r in conn.execute(f"SELECT {_MONITORING_COLS} FROM monitoring_events WHERE interview_id = ? ORDER BY created_at ASC", (interview_id,)).fetchall()]
    conn.close()
    return rows


def record_monitoring_consent(interview_id: str, user_id: str, consent_version: str = "1.0") -> bool:
    c_id = f"mc_{interview_id}"
    now = time.time()
    if _use_postgres():
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id)
        with postgres_cursor(clerk_user_id=user_id or None) as cur:
            cur.execute("""
                INSERT INTO monitoring_consents (
                    id, interview_id, candidate_id, clerk_user_id, camera_mic_consent, ai_evaluation_consent, consented_at
                ) VALUES (%s, %s, %s, %s, TRUE, TRUE, %s)
                ON CONFLICT (interview_id) DO UPDATE SET
                    candidate_id = EXCLUDED.candidate_id,
                    clerk_user_id = EXCLUDED.clerk_user_id,
                    consented_at = EXCLUDED.consented_at
            """, (c_id, interview_id, user_id, user_id, now))
        return True
    if (sb := _use_supabase_rest()):
        _ensure_parent_interview_for_fk(interview_id, user_id=user_id)
        sb.upsert("monitoring_consents", {
            "id": c_id,
            "interview_id": interview_id,
            "candidate_id": user_id,
            "clerk_user_id": user_id,
            "camera_mic_consent": True,
            "ai_evaluation_consent": True,
            "consented_at": now,
        }, on_conflict="interview_id")
        return True
    conn = get_connection()
    conn.execute("""
        INSERT OR REPLACE INTO monitoring_consents (
            id, interview_id, candidate_id, clerk_user_id, camera_mic_consent, ai_evaluation_consent, consented_at
        ) VALUES (?, ?, ?, ?, 1, 1, ?)
    """, (c_id, interview_id, user_id, user_id, now))
    conn.commit()
    conn.close()
    return True


def has_monitoring_consent(interview_id: str) -> bool:
    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute("SELECT id FROM monitoring_consents WHERE interview_id = %s LIMIT 1", (interview_id,))
            return cur.fetchone() is not None
    if (sb := _use_supabase_rest()):
        return len(sb.select("monitoring_consents", {"interview_id": f"eq.{interview_id}"}, limit=1)) > 0
    conn = get_connection()
    row = conn.execute("SELECT id FROM monitoring_consents WHERE interview_id = ?", (interview_id,)).fetchone()
    conn.close()
    return row is not None


def save_email_delivery_log(
    recipient: str,
    template: str,
    provider: str,
    status: str,
    user_id: str = "",
    interview_id: Optional[str] = None,
    provider_message_id: Optional[str] = None,
    failure_reason: Optional[str] = None,
) -> Dict[str, Any]:
    log_id = f"eml_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc).isoformat()
    rec = {
        "id": log_id,
        "user_id": user_id or "system",
        "clerk_user_id": user_id or "system",
        "interview_id": interview_id,
        "recipient": recipient,
        "template": template,
        "provider": provider,
        "status": status,
        "provider_message_id": provider_message_id,
        "failure_reason": failure_reason,
        "created_at": now,
    }
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id or None) as cur:
            cur.execute("""
                INSERT INTO email_delivery_logs (
                    id, user_id, clerk_user_id, interview_id, recipient, template,
                    provider, status, provider_message_id, failure_reason, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            """, (
                log_id, rec["user_id"], rec["clerk_user_id"], interview_id, recipient,
                template, provider, status, provider_message_id, failure_reason,
            ))
    elif (sb := _use_supabase_rest()):
        sb.upsert("email_delivery_logs", rec, on_conflict="id")
    else:
        conn = get_connection()
        conn.execute("""
            INSERT INTO email_delivery_logs (
                id, user_id, clerk_user_id, interview_id, recipient, template,
                provider, status, provider_message_id, failure_reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            log_id, rec["user_id"], rec["clerk_user_id"], interview_id, recipient,
            template, provider, status, provider_message_id, failure_reason, now,
        ))
        conn.commit()
        conn.close()
    return rec


def get_user_dashboard_stats(user_id: str, email: Optional[str] = None) -> Dict[str, Any]:
    interviews = get_user_interviews(email=email, user_id=user_id)
    total = len(interviews)
    scheduled_count = 0
    in_progress_count = 0
    completed_count = 0
    unsuccessful_count = 0
    scores: List[float] = []

    for it in interviews:
        s = (it.get("status") or "").lower()
        if s == "scheduled":
            scheduled_count += 1
        elif s == "in_progress":
            in_progress_count += 1
        elif s in ["completed", "ready"]:
            completed_count += 1
            sc = it.get("score")
            if sc is not None and isinstance(sc, (int, float)) and sc > 0:
                scores.append(float(sc))
        elif s in ["unsuccessful", "cancelled", "failed", "uncompleted", "abandoned"]:
            unsuccessful_count += 1

    avg_score = round(sum(scores) / len(scores), 1) if scores else None
    total_finished = completed_count + unsuccessful_count
    interview_rate = round((completed_count / total_finished) * 100) if total_finished > 0 else 0

    return {
        "total_interviews": total,
        "scheduled_count": scheduled_count,
        "in_progress_count": in_progress_count,
        "completed_count": completed_count,
        "unsuccessful_count": unsuccessful_count,
        "interview_rate": interview_rate,
        "has_evaluations": len(scores) > 0,
        "average_score": avg_score,
        "latest_interview": interviews[0] if interviews else None,
    }


def migrate_legacy_user_records(
    user_id: str,
    email: str,
    name: str = "Candidate",
    profile: Optional[Dict[str, Any]] = None,
    dossier: Optional[List[Dict[str, Any]]] = None,
    interviews: Optional[List[Dict[str, Any]]] = None,
    reports: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Idempotently migrates legacy browser-stored records (profile, dossier, interviews, reports)
    into server-side Supabase PostgreSQL / SQLite bound to the authenticated Clerk user_id.
    Never overwrites newer server-side records with stale browser cache.
    """
    if not user_id:
        raise ValueError("user_id is required for legacy migration")

    migrated_counts = {"profile": 0, "dossier": 0, "interviews": 0, "reports": 0}
    clean_email = (email or f"{user_id}@zaveran.ai").strip().lower()

    # 1. Profile
    existing_profile = get_user_profile(user_id)
    if profile and isinstance(profile, dict):
        if not existing_profile or not existing_profile.get("resumeFileName"):
            save_user_profile(
                user_id=user_id,
                email=clean_email,
                name=profile.get("name") or name,
                target_role=profile.get("role") or profile.get("target_role") or (existing_profile.get("role") if existing_profile else ""),
                phone=profile.get("phone") if profile.get("phone") else (existing_profile.get("phone") if existing_profile else ""),
                location=profile.get("location") if profile.get("location") else (existing_profile.get("location") if existing_profile else ""),
                avatarUrl=profile.get("avatarUrl") or (existing_profile.get("avatarUrl") if existing_profile else ""),
                resumeFileName=profile.get("resumeFileName") or (existing_profile.get("resumeFileName") if existing_profile else ""),
                resumeMeta=profile.get("resumeMeta") or (existing_profile.get("resumeMeta") if existing_profile else ""),
                isUploaded=bool(profile.get("isUploaded")),
            )
            migrated_counts["profile"] = 1

    # 2. Dossier
    if dossier and isinstance(dossier, list) and len(dossier) > 0:
        existing_dossier = get_user_dossier(user_id)
        existing_names = {d.get("fileName") for d in existing_dossier if d.get("fileName")}
        new_items = [d for d in dossier if (d.get("fileName") or d.get("name")) not in existing_names]
        if new_items:
            save_user_dossier(user_id, existing_dossier + new_items, email=clean_email)
            migrated_counts["dossier"] = len(new_items)

    # 3. Interviews (deduplicate by roomCode)
    existing_interviews = get_user_interviews(user_id=user_id)
    existing_codes = {it["room_code"] for it in existing_interviews}
    if interviews and isinstance(interviews, list):
        for item in interviews:
            if not isinstance(item, dict):
                continue
            code = item.get("roomCode") or item.get("room_code") or item.get("id")
            if not code or code in existing_codes:
                continue
            save_interview({
                "room_code": code,
                "user_id": user_id,
                "clerk_user_id": user_id,
                "user_email": clean_email,
                "candidate_name": item.get("candidate_name") or name,
                "role": item.get("role") or "Full Stack AI Engineer",
                "company": item.get("company") or item.get("org") or "Zavran AI Partner",
                "interviewer": item.get("interviewer") or item.get("interviewer_name") or "Zaroon",
                "date": item.get("date") or "",
                "time": item.get("time") or item.get("timeSlot") or "",
                "status": item.get("status") or "scheduled",
                "score": item.get("score"),
                "recommendation": item.get("recommendation"),
                "scheduled_epoch": item.get("scheduled_epoch") or item.get("scheduledAt"),
            })
            existing_codes.add(code)
            migrated_counts["interviews"] += 1

    # 4. Reports
    if reports and isinstance(reports, dict):
        for room_code, rep in reports.items():
            if not room_code or not isinstance(rep, dict):
                continue
            existing_rep = get_interview_report(room_code, user_id=user_id)
            if existing_rep:
                continue
            # Ensure parent interview belongs to this user or create if missing
            parent = get_interview_by_room_code(room_code)
            if parent and parent.get("clerk_user_id") and parent["clerk_user_id"] != user_id:
                continue
            if not parent:
                save_interview({
                    "room_code": room_code,
                    "user_id": user_id,
                    "clerk_user_id": user_id,
                    "user_email": clean_email,
                    "candidate_name": name,
                    "role": rep.get("role") or "Technical Assessment",
                    "company": rep.get("org") or "Zavran AI Partner",
                    "interviewer": rep.get("interviewer") or "Zaroon",
                    "status": "completed",
                    "score": rep.get("overall_score"),
                    "recommendation": rep.get("status"),
                })
            save_interview_report(
                interview_id=room_code,
                candidate_id=user_id,
                report=rep,
                overall_score=float(rep.get("overall_score") or 0.0),
                status="completed",
                completed_at=float(rep.get("completed_at") or time.time() - 700),
                available_at=float(rep.get("available_at") or time.time() - 100),
            )
            migrated_counts["reports"] += 1

    return {"success": True, "migrated": migrated_counts}


def delete_user_account_data(user_id: str, email: str) -> bool:
    """Full GDPR / Privacy data deletion across all tables for user."""
    email_clean = (email or "").strip().lower()

    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute("DELETE FROM email_delivery_logs WHERE clerk_user_id = %s OR user_id = %s", (user_id, user_id))
            cur.execute("DELETE FROM privacy_requests WHERE clerk_user_id = %s OR user_id = %s OR LOWER(email) = %s", (user_id, user_id, email_clean))
            cur.execute("DELETE FROM monitoring_events WHERE clerk_user_id = %s OR candidate_id = %s OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s)", (user_id, user_id, user_id, user_id, email_clean))
            cur.execute("DELETE FROM monitoring_consents WHERE clerk_user_id = %s OR candidate_id = %s OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s)", (user_id, user_id, user_id, user_id, email_clean))
            cur.execute("DELETE FROM interview_reports WHERE clerk_user_id = %s OR candidate_id = %s OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s)", (user_id, user_id, user_id, user_id, email_clean))
            cur.execute("DELETE FROM interview_qa_pairs WHERE clerk_user_id = %s OR user_id = %s OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s)", (user_id, user_id, user_id, user_id, email_clean))
            cur.execute("DELETE FROM interview_plans WHERE clerk_user_id = %s OR user_id = %s OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s)", (user_id, user_id, user_id, user_id, email_clean))
            cur.execute("DELETE FROM candidate_dossiers WHERE clerk_user_id = %s OR user_id = %s", (user_id, user_id))
            cur.execute("DELETE FROM resume_facts WHERE clerk_user_id = %s OR user_id = %s OR LOWER(email) = %s", (user_id, user_id, email_clean))
            cur.execute("DELETE FROM interviews WHERE clerk_user_id = %s OR user_id = %s OR LOWER(user_email) = %s", (user_id, user_id, email_clean))
            cur.execute("DELETE FROM users WHERE clerk_user_id = %s OR id = %s OR LOWER(email) = %s", (user_id, user_id, email_clean))
        return True

    if (sb := _use_supabase_rest()):
        for tbl, col in [
            ("email_delivery_logs", "clerk_user_id"),
            ("privacy_requests", "clerk_user_id"),
            ("monitoring_events", "clerk_user_id"),
            ("monitoring_consents", "clerk_user_id"),
            ("interview_reports", "clerk_user_id"),
            ("interview_qa_pairs", "clerk_user_id"),
            ("interview_plans", "clerk_user_id"),
            ("candidate_dossiers", "clerk_user_id"),
            ("resume_facts", "clerk_user_id"),
            ("interviews", "clerk_user_id"),
            ("users", "clerk_user_id"),
        ]:
            try:
                sb.delete(tbl, {col: f"eq.{user_id}"})
            except Exception:
                pass
        return True

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM email_delivery_logs WHERE clerk_user_id = ? OR user_id = ?", (user_id, user_id))
    cursor.execute("DELETE FROM privacy_requests WHERE clerk_user_id = ? OR user_id = ? OR LOWER(email) = ?", (user_id, user_id, email_clean))
    cursor.execute("DELETE FROM monitoring_events WHERE clerk_user_id = ? OR candidate_id = ? OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?)", (user_id, user_id, user_id, user_id, email_clean))
    cursor.execute("DELETE FROM monitoring_consents WHERE clerk_user_id = ? OR candidate_id = ? OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?)", (user_id, user_id, user_id, user_id, email_clean))
    cursor.execute("DELETE FROM interview_reports WHERE clerk_user_id = ? OR candidate_id = ? OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?)", (user_id, user_id, user_id, user_id, email_clean))
    cursor.execute("DELETE FROM interview_qa_pairs WHERE clerk_user_id = ? OR user_id = ? OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?)", (user_id, user_id, user_id, user_id, email_clean))
    cursor.execute("DELETE FROM interview_plans WHERE clerk_user_id = ? OR user_id = ? OR interview_id IN (SELECT room_code FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?)", (user_id, user_id, user_id, user_id, email_clean))
    cursor.execute("DELETE FROM candidate_dossiers WHERE clerk_user_id = ? OR user_id = ?", (user_id, user_id))
    cursor.execute("DELETE FROM resume_facts WHERE clerk_user_id = ? OR user_id = ? OR LOWER(email) = ?", (user_id, user_id, email_clean))
    cursor.execute("DELETE FROM interviews WHERE clerk_user_id = ? OR user_id = ? OR LOWER(user_email) = ?", (user_id, user_id, email_clean))
    cursor.execute("DELETE FROM media_objects WHERE owner_user_id = ?", (user_id,))
    cursor.execute("DELETE FROM users WHERE clerk_user_id = ? OR id = ? OR LOWER(email) = ?", (user_id, user_id, email_clean))
    conn.commit()
    conn.close()
    try:
        import shutil
        from backend.providers.storage_provider import PRIVATE_STORAGE_DIR, _safe_segment
        user_vault = PRIVATE_STORAGE_DIR / _safe_segment(user_id)
        if user_vault.exists() and user_vault.is_dir():
            shutil.rmtree(user_vault, ignore_errors=True)
    except Exception:
        pass
    return True


# -----------------------------------------------------------------------------
# RBAC Role Management, Soft-Delete Recovery, Audit Logs & Retention Purge
# -----------------------------------------------------------------------------
def get_user_app_role(user_id: str) -> str:
    if not user_id:
        return "candidate"
    u = get_user_by_id(user_id)
    if u and u.get("app_role") in ("candidate", "interviewer", "admin"):
        return u["app_role"]
    return "candidate"


def set_user_app_role(user_id: str, app_role: str) -> bool:
    role_clean = (app_role or "").strip().lower()
    if role_clean not in ("candidate", "interviewer", "admin"):
        raise ValueError("Invalid role; must be candidate, interviewer, or admin")
    now = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute(
                "UPDATE users SET app_role = %s, updated_at = NOW() WHERE clerk_user_id = %s OR id = %s",
                (role_clean, user_id, user_id),
            )
            return cur.rowcount > 0
    if (sb := _use_supabase_rest()):
        rows = sb.update("users", {"or": f"(clerk_user_id.eq.{user_id},id.eq.{user_id})"}, {"app_role": role_clean, "updated_at": now})
        return len(rows) > 0
    conn = get_connection()
    cur = conn.execute(
        "UPDATE users SET app_role = ?, updated_at = ? WHERE clerk_user_id = ? OR id = ?",
        (role_clean, now, user_id, user_id),
    )
    updated = cur.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def soft_delete_dossier_item(user_id: str, item_id: str, actor_id: Optional[str] = None, retention_days: int = 90) -> bool:
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    retention_until = datetime.fromtimestamp(now_dt.timestamp() + max(1, retention_days) * 86400, tz=timezone.utc).isoformat()
    actor = actor_id or user_id
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                "UPDATE candidate_dossiers SET deleted_at = NOW(), deleted_by = %s, retention_until = %s, updated_at = NOW() WHERE (id = %s OR file_name = %s) AND (clerk_user_id = %s OR user_id = %s) AND deleted_at IS NULL",
                (actor, retention_until, item_id, item_id, user_id, user_id),
            )
            return cur.rowcount > 0
    if (sb := _use_supabase_rest()):
        rows = sb.update(
            "candidate_dossiers",
            {"or": f"(id.eq.{item_id},file_name.eq.{item_id})", "clerk_user_id": f"eq.{user_id}", "deleted_at": "is.null"},
            {"deleted_at": now, "deleted_by": actor, "retention_until": retention_until, "updated_at": now},
        )
        return len(rows) > 0
    conn = get_connection()
    cur = conn.execute(
        "UPDATE candidate_dossiers SET deleted_at = ?, deleted_by = ?, retention_until = ?, updated_at = ? WHERE (id = ? OR file_name = ?) AND (clerk_user_id = ? OR user_id = ?) AND deleted_at IS NULL",
        (now, actor, retention_until, now, item_id, item_id, user_id, user_id),
    )
    updated = cur.rowcount > 0
    conn.commit()
    conn.close()
    return updated


def restore_dossier_item(user_id: str, item_id: str) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                "UPDATE candidate_dossiers SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = NOW() WHERE (id = %s OR file_name = %s) AND (clerk_user_id = %s OR user_id = %s) AND deleted_at IS NOT NULL",
                (item_id, item_id, user_id, user_id),
            )
            return cur.rowcount > 0
    if (sb := _use_supabase_rest()):
        rows = sb.update(
            "candidate_dossiers",
            {"or": f"(id.eq.{item_id},file_name.eq.{item_id})", "clerk_user_id": f"eq.{user_id}", "deleted_at": "not.is.null"},
            {"deleted_at": None, "deleted_by": None, "retention_until": None, "updated_at": now},
        )
        return len(rows) > 0
    conn = get_connection()
    cur = conn.execute(
        "UPDATE candidate_dossiers SET deleted_at = NULL, deleted_by = NULL, retention_until = NULL, updated_at = ? WHERE (id = ? OR file_name = ?) AND (clerk_user_id = ? OR user_id = ?) AND deleted_at IS NOT NULL",
        (now, item_id, item_id, user_id, user_id),
    )
    restored = cur.rowcount > 0
    conn.commit()
    conn.close()
    return restored


def get_deleted_user_records(user_id: str) -> Dict[str, List[Dict[str, Any]]]:
    all_interviews = get_user_interviews(user_id=user_id, include_deleted=True)
    deleted_interviews = [it for it in all_interviews if it.get("deleted_at")]
    all_dossiers = get_user_dossier(user_id=user_id, include_deleted=True)
    deleted_dossiers = [d for d in all_dossiers if d.get("deleted_at")]
    return {"interviews": deleted_interviews, "dossiers": deleted_dossiers}


def update_user_retention_days(user_id: str, retention_days: int) -> Dict[str, Any]:
    days = max(7, min(3650, int(retention_days)))
    now = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor(clerk_user_id=user_id) as cur:
            cur.execute(
                "UPDATE users SET retention_days = %s, updated_at = NOW() WHERE clerk_user_id = %s OR id = %s",
                (days, user_id, user_id),
            )
            cur.execute(
                "UPDATE monitoring_consents SET retention_days = %s WHERE clerk_user_id = %s OR candidate_id = %s",
                (days, user_id, user_id),
            )
    elif (sb := _use_supabase_rest()):
        sb.update("users", {"or": f"(clerk_user_id.eq.{user_id},id.eq.{user_id})"}, {"retention_days": days, "updated_at": now})
    else:
        conn = get_connection()
        conn.execute(
            "UPDATE users SET retention_days = ?, updated_at = ? WHERE clerk_user_id = ? OR id = ?",
            (days, now, user_id, user_id),
        )
        conn.execute(
            "UPDATE monitoring_consents SET retention_days = ? WHERE clerk_user_id = ? OR candidate_id = ?",
            (days, user_id, user_id),
        )
        conn.commit()
        conn.close()
    return {"user_id": user_id, "retention_days": days}


def get_user_privacy_settings(user_id: str) -> Dict[str, Any]:
    u = get_user_by_id(user_id)
    days = int(u.get("retention_days") or 90) if u else 90
    return {"user_id": user_id, "retention_days": days, "encryption_at_rest": "AES-256-GCM"}


def purge_expired_retention_records(default_retention_days: int = 90) -> Dict[str, int]:
    """Permanently purges soft-deleted records and monitoring events whose retention period expired."""
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cutoff_epoch = now_dt.timestamp() - max(1, default_retention_days) * 86400
    purged = {"interviews": 0, "dossiers": 0, "reports": 0, "monitoring_events": 0}

    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute("DELETE FROM monitoring_events WHERE (retention_until IS NOT NULL AND retention_until < NOW()) OR created_at < %s", (cutoff_epoch,))
            purged["monitoring_events"] = cur.rowcount
            cur.execute("DELETE FROM interview_reports WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < NOW()")
            purged["reports"] = cur.rowcount
            cur.execute("DELETE FROM candidate_dossiers WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < NOW()")
            purged["dossiers"] = cur.rowcount
            cur.execute("DELETE FROM interviews WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < NOW()")
            purged["interviews"] = cur.rowcount
        return purged

    if (sb := _use_supabase_rest()):
        return purged

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM monitoring_events WHERE (retention_until IS NOT NULL AND retention_until < ?) OR created_at < ?", (now_iso, cutoff_epoch))
    purged["monitoring_events"] = cur.rowcount
    cur.execute("DELETE FROM interview_reports WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < ?", (now_iso,))
    purged["reports"] = cur.rowcount
    cur.execute("DELETE FROM candidate_dossiers WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < ?", (now_iso,))
    purged["dossiers"] = cur.rowcount
    cur.execute("DELETE FROM interviews WHERE deleted_at IS NOT NULL AND retention_until IS NOT NULL AND retention_until < ?", (now_iso,))
    purged["interviews"] = cur.rowcount
    conn.commit()
    conn.close()
    return purged


def save_audit_log_record(rec: Dict[str, Any]) -> None:
    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute("""
                INSERT INTO audit_logs (
                    id, actor_user_id, actor_role, action, resource_type, resource_id, outcome, ip_address, metadata_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, NOW())
            """, (
                rec["id"], rec["actor_user_id"], rec["actor_role"], rec["action"],
                rec["resource_type"], rec["resource_id"], rec["outcome"], rec["ip_address"],
                json.dumps(rec.get("metadata_json") or {}),
            ))
        return
    if (sb := _use_supabase_rest()):
        sb.upsert("audit_logs", rec, on_conflict="id")
        return
    conn = get_connection()
    conn.execute("""
        INSERT INTO audit_logs (
            id, actor_user_id, actor_role, action, resource_type, resource_id, outcome, ip_address, metadata_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        rec["id"], rec["actor_user_id"], rec["actor_role"], rec["action"],
        rec["resource_type"], rec["resource_id"], rec["outcome"], rec["ip_address"],
        json.dumps(rec.get("metadata_json") or {}), rec["created_at"],
    ))
    conn.commit()
    conn.close()


def get_audit_log_records(
    actor_user_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    safe_limit = max(1, min(500, int(limit)))
    if _use_postgres():
        with postgres_cursor(clerk_user_id=actor_user_id) as cur:
            where = []
            params: List[Any] = []
            if actor_user_id:
                where.append("actor_user_id = %s")
                params.append(actor_user_id)
            if action:
                where.append("action = %s")
                params.append(action)
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            params.append(safe_limit)
            cur.execute(f"SELECT {_AUDIT_COLS} FROM audit_logs {where_sql} ORDER BY created_at DESC LIMIT %s", tuple(params))
            rows = [dict(r) for r in cur.fetchall()]
    elif (sb := _use_supabase_rest()):
        filters: Dict[str, str] = {}
        if actor_user_id:
            filters["actor_user_id"] = f"eq.{actor_user_id}"
        if action:
            filters["action"] = f"eq.{action}"
        rows = sb.select("audit_logs", filters, order="created_at.desc", limit=safe_limit, columns=_AUDIT_COLS.replace(" ", ""))
    else:
        conn = get_connection()
        where = []
        params = []
        if actor_user_id:
            where.append("actor_user_id = ?")
            params.append(actor_user_id)
        if action:
            where.append("action = ?")
            params.append(action)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        params.append(safe_limit)
        rows = [dict(r) for r in conn.execute(f"SELECT {_AUDIT_COLS} FROM audit_logs {where_sql} ORDER BY created_at DESC LIMIT ?", tuple(params)).fetchall()]
        conn.close()

    for r in rows:
        if isinstance(r.get("metadata_json"), str):
            try:
                r["metadata"] = json.loads(r["metadata_json"])
            except Exception:
                r["metadata"] = {}
        else:
            r["metadata"] = r.get("metadata_json") or {}
    return rows


def save_backup_snapshot_record(rec: Dict[str, Any]) -> None:
    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute("""
                INSERT INTO backup_snapshots (
                    id, backup_reason, storage_backend, checksum_sha256, encrypted, record_counts_json, verified_at, created_by, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    verified_at = COALESCE(EXCLUDED.verified_at, backup_snapshots.verified_at)
            """, (
                rec["id"], rec["backup_reason"], rec["storage_backend"], rec["checksum_sha256"],
                bool(rec.get("encrypted", True)), json.dumps(rec.get("record_counts_json") or {}),
                rec.get("verified_at"), rec.get("created_by", "system"),
            ))
        return
    if (sb := _use_supabase_rest()):
        sb.upsert("backup_snapshots", rec, on_conflict="id")
        return
    conn = get_connection()
    conn.execute("""
        INSERT OR REPLACE INTO backup_snapshots (
            id, backup_reason, storage_backend, checksum_sha256, encrypted, record_counts_json, verified_at, created_by, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        rec["id"], rec["backup_reason"], rec["storage_backend"], rec["checksum_sha256"],
        1 if rec.get("encrypted", True) else 0, json.dumps(rec.get("record_counts_json") or {}),
        rec.get("verified_at"), rec.get("created_by", "system"), rec.get("created_at") or datetime.now(timezone.utc).isoformat(),
    ))
    conn.commit()
    conn.close()


def get_backup_snapshot_records(limit: int = 50) -> List[Dict[str, Any]]:
    safe_limit = max(1, min(200, int(limit)))
    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute(f"SELECT {_BACKUP_COLS} FROM backup_snapshots ORDER BY created_at DESC LIMIT %s", (safe_limit,))
            return [dict(r) for r in cur.fetchall()]
    if (sb := _use_supabase_rest()):
        return sb.select("backup_snapshots", {}, order="created_at.desc", limit=safe_limit, columns=_BACKUP_COLS.replace(" ", ""))
    conn = get_connection()
    rows = [dict(r) for r in conn.execute(f"SELECT {_BACKUP_COLS} FROM backup_snapshots ORDER BY created_at DESC LIMIT ?", (safe_limit,)).fetchall()]
    conn.close()
    return rows


# -----------------------------------------------------------------------------
# Server-Side Session Token Revocation & Private Media Registry
# -----------------------------------------------------------------------------
def revoke_session_token(jti: str, user_id: str = "", expires_at: Optional[float] = None) -> None:
    if not jti:
        return
    exp_ts = float(expires_at or (time.time() + 86400 * 7))
    now_iso = datetime.now(timezone.utc).isoformat()
    with _REVOCATION_LOCK:
        _REVOKED_JTI_CACHE[jti] = exp_ts

    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute(
                """
                INSERT INTO revoked_tokens (jti, user_id, revoked_at, expires_at)
                VALUES (%s, %s, NOW(), %s)
                ON CONFLICT (jti) DO NOTHING
                """,
                (jti, user_id or "", exp_ts),
            )
        return
    if (sb := _use_supabase_rest()):
        try:
            sb.upsert("revoked_tokens", {"jti": jti, "user_id": user_id or "", "revoked_at": now_iso, "expires_at": exp_ts}, on_conflict="jti")
        except Exception:
            pass
        return
    conn = get_connection()
    conn.execute(
        "INSERT OR IGNORE INTO revoked_tokens (jti, user_id, revoked_at, expires_at) VALUES (?, ?, ?, ?)",
        (jti, user_id or "", now_iso, exp_ts),
    )
    conn.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (time.time() - 3600,))
    conn.commit()
    conn.close()


def is_token_revoked(jti: Optional[str]) -> bool:
    if not jti:
        return False
    now_ts = time.time()
    with _REVOCATION_LOCK:
        cached_exp = _REVOKED_JTI_CACHE.get(jti)
        if cached_exp is not None:
            if cached_exp >= now_ts:
                return True
            _REVOKED_JTI_CACHE.pop(jti, None)

    if _use_postgres():
        with postgres_cursor() as cur:
            cur.execute("SELECT expires_at FROM revoked_tokens WHERE jti = %s LIMIT 1", (jti,))
            row = cur.fetchone()
            if row:
                with _REVOCATION_LOCK:
                    _REVOKED_JTI_CACHE[jti] = float(row["expires_at"])
                return True
            return False
    if (sb := _use_supabase_rest()):
        try:
            rows = sb.select("revoked_tokens", {"jti": f"eq.{jti}"}, limit=1, columns="jti,expires_at")
            if rows:
                with _REVOCATION_LOCK:
                    _REVOKED_JTI_CACHE[jti] = float(rows[0].get("expires_at") or now_ts + 3600)
                return True
        except Exception:
            pass
        return False
    conn = get_connection()
    row = conn.execute("SELECT expires_at FROM revoked_tokens WHERE jti = ?", (jti,)).fetchone()
    conn.close()
    if row:
        with _REVOCATION_LOCK:
            _REVOKED_JTI_CACHE[jti] = float(row[0])
        return True
    return False


def save_media_object_record(rec: Dict[str, Any]) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    if _use_postgres():
        with postgres_cursor(clerk_user_id=rec.get("owner_user_id")) as cur:
            cur.execute(
                """
                INSERT INTO media_objects (
                    id, owner_user_id, interview_id, object_key, media_kind, content_type,
                    size_bytes, sha256, storage_backend, deleted_at, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NOW())
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    rec["id"], rec["owner_user_id"], rec.get("interview_id", ""),
                    rec["object_key"], rec.get("media_kind", "artifact"),
                    rec.get("content_type", "application/octet-stream"),
                    int(rec.get("size_bytes", 0)), rec.get("sha256", ""),
                    rec.get("storage_backend", "private_encrypted_local"),
                ),
            )
        return
    if (sb := _use_supabase_rest()):
        sb.upsert("media_objects", {**rec, "created_at": now_iso}, on_conflict="id")
        return
    conn = get_connection()
    conn.execute(
        """
        INSERT OR REPLACE INTO media_objects (
            id, owner_user_id, interview_id, object_key, media_kind, content_type,
            size_bytes, sha256, storage_backend, deleted_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        """,
        (
            rec["id"], rec["owner_user_id"], rec.get("interview_id", ""),
            rec["object_key"], rec.get("media_kind", "artifact"),
            rec.get("content_type", "application/octet-stream"),
            int(rec.get("size_bytes", 0)), rec.get("sha256", ""),
            rec.get("storage_backend", "private_encrypted_local"), now_iso,
        ),
    )
    conn.commit()
    conn.close()


def get_media_object_record(media_id: str, owner_user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not media_id:
        return None
    if _use_postgres():
        with postgres_cursor(clerk_user_id=owner_user_id) as cur:
            if owner_user_id:
                cur.execute(
                    f"SELECT {_MEDIA_COLS} FROM media_objects WHERE id = %s AND owner_user_id = %s AND deleted_at IS NULL LIMIT 1",
                    (media_id, owner_user_id),
                )
            else:
                cur.execute(
                    f"SELECT {_MEDIA_COLS} FROM media_objects WHERE id = %s AND deleted_at IS NULL LIMIT 1",
                    (media_id,),
                )
            row = cur.fetchone()
            return dict(row) if row else None
    if (sb := _use_supabase_rest()):
        filters = {"id": f"eq.{media_id}", "deleted_at": "is.null"}
        if owner_user_id:
            filters["owner_user_id"] = f"eq.{owner_user_id}"
        rows = sb.select("media_objects", filters, limit=1, columns=_MEDIA_COLS.replace(" ", ""))
        return rows[0] if rows else None
    conn = get_connection()
    if owner_user_id:
        row = conn.execute(
            f"SELECT {_MEDIA_COLS} FROM media_objects WHERE id = ? AND owner_user_id = ? AND deleted_at IS NULL",
            (media_id, owner_user_id),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT {_MEDIA_COLS} FROM media_objects WHERE id = ? AND deleted_at IS NULL",
            (media_id,),
        ).fetchone()
    conn.close()
    return dict(row) if row else None
