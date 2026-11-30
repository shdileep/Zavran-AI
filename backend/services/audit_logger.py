"""
Zavran AI — Immutable Security Audit Logging Service
Records authentication, authorization denials, data mutations, administrative actions,
and retention purges while redacting all secrets, tokens, passwords, and sensitive candidate content.
"""

import json
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

logger = logging.getLogger("ZavranAI.AuditLog")

SENSITIVE_KEYS = {
    "password",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "resume_text",
    "extracted_text",
    "answer_text",
    "candidate_answer",
    "speech_text",
    "image_base64",
    "report_json",
    "phone",
    "clerk_secret_key",
    "supabase_service_role_key",
    "supabase_db_url",
}


def sanitize_audit_metadata(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Strips or masks sensitive values so audit logs never leak secrets or candidate answers."""
    if not meta or not isinstance(meta, dict):
        return {}
    cleaned: Dict[str, Any] = {}
    for k, v in meta.items():
        key_l = str(k).lower()
        if any(s in key_l for s in SENSITIVE_KEYS):
            cleaned[k] = "[REDACTED]"
        elif isinstance(v, dict):
            cleaned[k] = sanitize_audit_metadata(v)
        elif isinstance(v, str) and len(v) > 300:
            cleaned[k] = v[:300] + "...[truncated]"
        else:
            cleaned[k] = v
    return cleaned


def log_audit_event(
    action: str,
    actor_user_id: str = "anonymous",
    actor_role: str = "anonymous",
    resource_type: str = "",
    resource_id: str = "",
    outcome: str = "success",
    ip_address: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persists an immutable audit entry to Postgres/Supabase/SQLite."""
    from backend import database as db

    entry_id = f"aud_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    safe_meta = sanitize_audit_metadata(metadata)
    rec = {
        "id": entry_id,
        "actor_user_id": actor_user_id or "anonymous",
        "actor_role": actor_role or "anonymous",
        "action": action,
        "resource_type": resource_type,
        "resource_id": str(resource_id or ""),
        "outcome": outcome,
        "ip_address": ip_address or "",
        "metadata_json": safe_meta,
        "created_at": now,
    }

    try:
        db.save_audit_log_record(rec)
    except Exception as e:
        logger.warning(f"Audit log DB persistence warning: {e}")

    return rec


def query_audit_logs(
    actor_user_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    from backend import database as db
    return db.get_audit_log_records(actor_user_id=actor_user_id, action=action, limit=limit)
