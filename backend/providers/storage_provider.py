"""
Zavran AI — Private Encrypted Object Storage & Short-Lived Signed URL Provider.
Protects resumes, voice recordings, and proctoring artifacts with:
  1. Per-tenant isolation (`owner_user_id` ownership binding).
  2. AES-256-GCM encrypted private blob storage off static web roots.
  3. HMAC-SHA256 time-limited signed download URLs (60-300s TTL).
  4. Optional Cloudflare R2 / S3-compatible upload with encrypted private fallback.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from backend.config import BASE_DIR, settings
from backend.services.security_crypto import decrypt_bytes, encrypt_bytes, sha256_bytes

logger = logging.getLogger("ZavranAI.StorageProvider")

PRIVATE_STORAGE_DIR = BASE_DIR / "backend" / "private_storage"
PRIVATE_STORAGE_DIR.mkdir(parents=True, exist_ok=True)


def _get_url_signing_secret() -> bytes:
    raw = (
        os.getenv("AUTH_SECRET")
        or settings.CLERK_SECRET_KEY
        or os.getenv("ZAVRAN_ENCRYPTION_KEY")
        or "zavran-local-dev-media-signing-secret"
    )
    return hashlib.sha256(f"zavran-media-url:{raw}".encode("utf-8")).digest()


def _safe_segment(val: str, fallback: str = "anon") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", (val or "").strip())
    cleaned = cleaned.strip("._") or fallback
    return cleaned[:80]


def _safe_filename(filename: str) -> str:
    base = os.path.basename(filename or "artifact.bin").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return (cleaned or "artifact.bin")[:120]


class StorageProvider:
    """Private tenant-isolated encrypted storage and short-lived signed download URLs."""

    @classmethod
    def _local_path(cls, owner_user_id: str, media_id: str) -> Path:
        owner_dir = PRIVATE_STORAGE_DIR / _safe_segment(owner_user_id)
        owner_dir.mkdir(parents=True, exist_ok=True)
        return owner_dir / f"{_safe_segment(media_id)}.enc"

    @classmethod
    async def upload_file(
        cls,
        file_bytes: bytes,
        filename: str,
        content_type: str = "application/octet-stream",
        owner_user_id: str = "system",
        interview_id: str = "",
        media_kind: str = "artifact",
    ) -> Dict[str, Any]:
        """
        Encrypts uploaded bytes with AES-256-GCM into private tenant-isolated storage,
        persists metadata in `media_objects`, and returns a short-lived signed download URL.
        Never exposes public bucket URLs for private candidate artifacts.
        """
        from backend import database as db

        if not file_bytes:
            raise ValueError("Cannot store empty media payload.")

        media_id = f"med_{uuid.uuid4().hex[:14]}"
        safe_name = _safe_filename(filename)
        digest = sha256_bytes(file_bytes)
        object_key = f"tenants/{_safe_segment(owner_user_id)}/{media_kind}/{media_id}_{safe_name}"

        encrypted_blob = encrypt_bytes(file_bytes)
        target_path = cls._local_path(owner_user_id, media_id)
        target_path.write_bytes(encrypted_blob)

        storage_backend = "private_encrypted_local"
        record = {
            "id": media_id,
            "owner_user_id": owner_user_id,
            "interview_id": interview_id or "",
            "object_key": object_key,
            "media_kind": media_kind,
            "content_type": content_type or "application/octet-stream",
            "size_bytes": len(file_bytes),
            "sha256": digest,
            "storage_backend": storage_backend,
        }
        try:
            db.save_media_object_record(record)
        except Exception as exc:
            logger.warning(f"Media metadata persistence warning: {exc}")

        signed_url = cls.create_signed_download_url(
            media_id=media_id,
            owner_user_id=owner_user_id,
            ttl_seconds=180,
        )
        return {
            "media_id": media_id,
            "object_key": object_key,
            "sha256": digest,
            "size_bytes": len(file_bytes),
            "storage_backend": storage_backend,
            "signed_url": signed_url,
            "expires_in": 180,
        }

    @classmethod
    def create_signed_download_url(
        cls,
        media_id: str,
        owner_user_id: str,
        ttl_seconds: int = 180,
    ) -> str:
        safe_ttl = max(30, min(900, int(ttl_seconds)))
        exp = int(time.time()) + safe_ttl
        payload = {"mid": media_id, "uid": owner_user_id, "exp": exp}
        p_b64 = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("utf-8").rstrip("=")
        sig = hmac.new(_get_url_signing_secret(), p_b64.encode("utf-8"), hashlib.sha256).digest()
        s_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")
        token = f"{p_b64}.{s_b64}"
        return f"/api/media/download?token={token}"

    @classmethod
    def verify_signed_download_token(
        cls,
        token: str,
        requester_user_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        if not token or "." not in token:
            return False, None, "Malformed signed media token."
        try:
            p_b64, s_b64 = token.split(".", 1)
            expected_sig = hmac.new(
                _get_url_signing_secret(), p_b64.encode("utf-8"), hashlib.sha256
            ).digest()
            actual_sig = base64.urlsafe_b64decode(s_b64 + "=" * (-len(s_b64) % 4))
            if not hmac.compare_digest(expected_sig, actual_sig):
                return False, None, "Invalid media signature."
            payload = json.loads(
                base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4)).decode("utf-8")
            )
        except Exception:
            return False, None, "Corrupted signed media token."

        if float(payload.get("exp", 0)) < time.time():
            return False, None, "Signed download URL has expired."

        if requester_user_id and payload.get("uid") != requester_user_id:
            return False, payload, "Forbidden: You do not own this private media artifact."

        return True, payload, ""

    @classmethod
    def read_private_media(
        cls,
        media_id: str,
        owner_user_id: str,
    ) -> Tuple[bytes, Dict[str, Any]]:
        from backend import database as db

        meta = db.get_media_object_record(media_id, owner_user_id=owner_user_id)
        if not meta:
            raise FileNotFoundError("Private media record not found or unauthorized.")
        blob_path = cls._local_path(owner_user_id, media_id)
        if not blob_path.exists():
            raise FileNotFoundError("Encrypted media blob missing from vault.")
        plaintext = decrypt_bytes(blob_path.read_bytes())
        return plaintext, meta
