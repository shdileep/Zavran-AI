"""
Zavran AI — Automated Encrypted Database Backups, Verification & Disaster Recovery
Supports exporting snapshots from either Supabase PostgreSQL or SQLite,
AES-256-GCM encrypting backup archives, verifying SHA-256 integrity checksums,
and restoring into staging/verification or primary databases.
"""

import os
import json
import time
import uuid
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from backend.config import BASE_DIR
from backend.services.security_crypto import encrypt_bytes, decrypt_bytes, sha256_bytes
from backend.services.audit_logger import log_audit_event

logger = logging.getLogger("ZavranAI.BackupRecovery")

BACKUP_DIR = BASE_DIR / "backend" / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

BACKUP_TABLES = [
    "users",
    "candidate_dossiers",
    "resume_facts",
    "interviews",
    "interview_plans",
    "interview_qa_pairs",
    "interview_reports",
    "monitoring_events",
    "monitoring_consents",
    "email_delivery_logs",
    "privacy_requests",
]


def _export_all_tables() -> Dict[str, List[Dict[str, Any]]]:
    from backend import database as db
    from backend.supabase_client import _get_pg_pool, postgres_cursor

    exported: Dict[str, List[Dict[str, Any]]] = {}
    if _get_pg_pool() is not None and db._use_postgres():
        with postgres_cursor() as cur:
            for tbl in BACKUP_TABLES:
                cur.execute(f"SELECT * FROM {tbl}")
                rows = [dict(r) for r in cur.fetchall()]
                for r in rows:
                    for k, v in list(r.items()):
                        if hasattr(v, "isoformat"):
                            r[k] = v.isoformat()
                exported[tbl] = rows
        return exported

    conn = db.get_connection()
    for tbl in BACKUP_TABLES:
        try:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {tbl}").fetchall()]
            exported[tbl] = rows
        except Exception:
            exported[tbl] = []
    conn.close()
    return exported


def create_backup(reason: str = "manual", created_by: str = "system") -> Dict[str, Any]:
    """
    Creates a SHA-256 checksummed, AES-256-GCM encrypted backup archive of all user/interview tables.
    """
    from backend import database as db
    from backend.supabase_client import get_storage_status

    backup_id = f"bkp_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    tables_data = _export_all_tables()
    counts = {tbl: len(rows) for tbl, rows in tables_data.items()}
    storage_info = get_storage_status()

    bundle = {
        "backup_id": backup_id,
        "version": "1.0",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "created_by": created_by,
        "storage_backend": storage_info.get("backend", "sqlite_fallback"),
        "record_counts": counts,
        "tables": tables_data,
    }
    plain_bytes = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    checksum = sha256_bytes(plain_bytes)
    encrypted_blob = encrypt_bytes(plain_bytes)

    archive_path = BACKUP_DIR / f"{backup_id}.zavbak"
    archive_path.write_bytes(encrypted_blob)

    meta_path = BACKUP_DIR / f"{backup_id}.meta.json"
    meta_record = {
        "id": backup_id,
        "backup_reason": reason,
        "storage_backend": storage_info.get("backend", "sqlite_fallback"),
        "checksum_sha256": checksum,
        "encrypted": True,
        "record_counts_json": counts,
        "verified_at": None,
        "created_by": created_by,
        "created_at": bundle["created_at"],
        "file_path": str(archive_path),
        "size_bytes": len(encrypted_blob),
    }
    meta_path.write_text(json.dumps(meta_record, indent=2), encoding="utf-8")

    try:
        db.save_backup_snapshot_record(meta_record)
    except Exception as e:
        logger.warning(f"Backup metadata DB save warning: {e}")

    log_audit_event(
        action="ADMIN_BACKUP_CREATED",
        actor_user_id=created_by,
        actor_role="admin" if created_by != "system" else "system",
        resource_type="backup",
        resource_id=backup_id,
        outcome="success",
        metadata={"reason": reason, "record_counts": counts, "checksum_sha256": checksum},
    )
    return meta_record


def verify_backup(backup_id_or_path: str) -> Dict[str, Any]:
    """
    Decrypts a backup archive, validates JSON schema, and checks SHA-256 integrity
    against the recorded checksum without mutating any live records.
    """
    from backend import database as db

    archive_path = Path(backup_id_or_path)
    if not archive_path.exists():
        archive_path = BACKUP_DIR / f"{backup_id_or_path}.zavbak"
    if not archive_path.exists():
        raise FileNotFoundError(f"Backup archive not found: {backup_id_or_path}")

    meta_path = archive_path.with_suffix(".meta.json")
    expected_checksum = None
    if meta_path.exists():
        try:
            expected_checksum = json.loads(meta_path.read_text(encoding="utf-8")).get("checksum_sha256")
        except Exception:
            pass

    encrypted_blob = archive_path.read_bytes()
    plain_bytes = decrypt_bytes(encrypted_blob)
    actual_checksum = sha256_bytes(plain_bytes)

    if expected_checksum and actual_checksum != expected_checksum:
        raise ValueError(f"Backup checksum mismatch! Expected {expected_checksum}, got {actual_checksum}")

    bundle = json.loads(plain_bytes.decode("utf-8"))
    if "tables" not in bundle or not isinstance(bundle["tables"], dict):
        raise ValueError("Invalid backup bundle structure: missing tables map")

    verified_at = datetime.now(timezone.utc).isoformat()
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["verified_at"] = verified_at
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            db.save_backup_snapshot_record(meta)
        except Exception:
            pass

    return {
        "valid": True,
        "backup_id": bundle.get("backup_id"),
        "checksum_sha256": actual_checksum,
        "verified_at": verified_at,
        "record_counts": {k: len(v) for k, v in bundle["tables"].items()},
    }


def _restore_to_sqlite_file(tables: Dict[str, List[Dict[str, Any]]], target_path: Path) -> Dict[str, int]:
    """Restores backup rows into a specified SQLite database file (for staging/DR drills or recovery)."""
    from backend import database as db

    target_path.parent.mkdir(parents=True, exist_ok=True)
    orig_db_path = db.DB_PATH
    try:
        db.DB_PATH = str(target_path)
        conn = sqlite3.connect(str(target_path))
        conn.row_factory = sqlite3.Row
        conn.close()
        # Temporarily force SQLite schema creation on target_path
        db_conn = sqlite3.connect(str(target_path))
        db_conn.row_factory = sqlite3.Row
        orig_use_pg = db._use_postgres
        db._use_postgres = lambda: False
        try:
            db.init_db()
        finally:
            db._use_postgres = orig_use_pg
        db_conn.close()

        restored_counts: Dict[str, int] = {}
        conn = sqlite3.connect(str(target_path))
        for tbl in BACKUP_TABLES:
            rows = tables.get(tbl, [])
            if not rows:
                restored_counts[tbl] = 0
                continue
            existing_cols = {col[1] for col in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            count = 0
            for row in rows:
                cols = [c for c in row.keys() if c in existing_cols]
                if not cols:
                    continue
                vals = [
                    json.dumps(row[c]) if isinstance(row[c], (dict, list)) else row[c]
                    for c in cols
                ]
                placeholders = ", ".join(["?"] * len(cols))
                col_sql = ", ".join(cols)
                conn.execute(f"INSERT OR REPLACE INTO {tbl} ({col_sql}) VALUES ({placeholders})", tuple(vals))
                count += 1
            restored_counts[tbl] = count
        conn.commit()
        conn.close()
        return restored_counts
    finally:
        db.DB_PATH = orig_db_path


def restore_backup(
    backup_id_or_path: str,
    target_sqlite_path: Optional[str] = None,
    dry_run: bool = False,
    actor_user_id: str = "system",
) -> Dict[str, Any]:
    """
    Verifies checksum & decrypts backup, then restores records either:
      - `dry_run=True`: validates & counts records without writing
      - `target_sqlite_path` set: restores into a staging/verification SQLite DB file
      - `target_sqlite_path` None: restores into the active database
    """
    verification = verify_backup(backup_id_or_path)
    archive_path = Path(backup_id_or_path)
    if not archive_path.exists():
        archive_path = BACKUP_DIR / f"{backup_id_or_path}.zavbak"
    bundle = json.loads(decrypt_bytes(archive_path.read_bytes()).decode("utf-8"))
    tables = bundle["tables"]

    if dry_run:
        return {"restored": False, "dry_run": True, **verification}

    from backend import database as db
    from backend.supabase_client import _get_pg_pool, postgres_cursor

    if target_sqlite_path:
        restored_counts = _restore_to_sqlite_file(tables, Path(target_sqlite_path))
    elif _get_pg_pool() is not None and db._use_postgres():
        restored_counts = {}
        with postgres_cursor() as cur:
            for tbl in BACKUP_TABLES:
                rows = tables.get(tbl, [])
                if not rows:
                    restored_counts[tbl] = 0
                    continue
                count = 0
                for row in rows:
                    cols = list(row.keys())
                    vals = [
                        json.dumps(row[c]) if isinstance(row[c], (dict, list)) else row[c]
                        for c in cols
                    ]
                    placeholders = ", ".join(["%s"] * len(cols))
                    col_sql = ", ".join(cols)
                    update_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != "id")
                    conflict_clause = f"ON CONFLICT (id) DO UPDATE SET {update_sql}" if update_sql else "ON CONFLICT (id) DO NOTHING"
                    cur.execute(
                        f"INSERT INTO {tbl} ({col_sql}) VALUES ({placeholders}) {conflict_clause}",
                        tuple(vals),
                    )
                    count += 1
                restored_counts[tbl] = count
    else:
        restored_counts = _restore_to_sqlite_file(tables, Path(db.DB_PATH))

    log_audit_event(
        action="ADMIN_BACKUP_RESTORED",
        actor_user_id=actor_user_id,
        actor_role="admin" if actor_user_id != "system" else "system",
        resource_type="backup",
        resource_id=bundle.get("backup_id") or str(archive_path.name),
        outcome="success",
        metadata={"restored_counts": restored_counts, "target": target_sqlite_path or "primary"},
    )
    return {
        "restored": True,
        "backup_id": bundle.get("backup_id"),
        "checksum_sha256": verification["checksum_sha256"],
        "restored_counts": restored_counts,
        "target": target_sqlite_path or "primary",
    }


def list_backups() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for meta_file in sorted(BACKUP_DIR.glob("*.meta.json"), reverse=True):
        try:
            items.append(json.loads(meta_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    return items
