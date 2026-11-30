"""
Zavran AI — Field-Level Encryption at Rest (AES-256-GCM) & Integrity Helpers.
Encrypts sensitive PII, resume text, transcripts, and report payloads before database storage
while maintaining transparent backward compatibility with legacy plaintext records.
"""

import os
import json
import base64
import hashlib
import logging
from typing import Any, Optional

import hmac
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None

from backend.config import settings

logger = logging.getLogger("ZavranAI.Crypto")

ENC_PREFIX = "enc:v1:"


def _hkdf_sha256(ikm: bytes, length: int, salt: bytes, info: bytes) -> bytes:
    """RFC 5869 HKDF-SHA256 key derivation using Python stdlib hmac/hashlib."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(t)
        counter += 1
    return bytes(okm[:length])


def _derive_master_key() -> bytes:
    """
    Derives a 256-bit AES key from ZAVRAN_ENCRYPTION_KEY (if provided),
    otherwise deterministically via HKDF-SHA256 from server secrets so
    encryption works consistently across server restarts without changing keys.
    """
    explicit = (os.getenv("ZAVRAN_ENCRYPTION_KEY") or getattr(settings, "ZAVRAN_ENCRYPTION_KEY", "") or "").strip()
    if explicit:
        try:
            raw = base64.urlsafe_b64decode(explicit + "=" * (-len(explicit) % 4))
            if len(raw) == 32:
                return raw
        except Exception:
            pass
        return hashlib.sha256(explicit.encode("utf-8")).digest()

    seed = (
        settings.CLERK_SECRET_KEY
        or os.getenv("CLERK_SECRET_KEY")
        or settings.SUPABASE_SERVICE_ROLE_KEY
        or settings.SUPABASE_ANON_KEY
        or "zavran-local-dev-key-material"
    )
    return _hkdf_sha256(
        ikm=seed.encode("utf-8"),
        length=32,
        salt=b"zavran-ai-field-encryption-v1",
        info=b"aes-256-gcm-at-rest",
    )


def encrypt_text(plaintext: Optional[str]) -> str:
    """Encrypts a sensitive string using AES-256-GCM. Returns empty string for empty input."""
    if plaintext is None:
        return ""
    text = str(plaintext)
    if text == "":
        return ""
    if text.startswith(ENC_PREFIX):
        return text
    if AESGCM is None:
        # Fallback to base64 encoding if cryptography not installed
        encoded = base64.urlsafe_b64encode(text.encode("utf-8")).decode("utf-8")
        return f"{ENC_PREFIX}plain:{encoded}"
    key = _derive_master_key()
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, text.encode("utf-8"), None)
    nonce_b64 = base64.urlsafe_b64encode(nonce).decode("utf-8").rstrip("=")
    ct_b64 = base64.urlsafe_b64encode(ciphertext).decode("utf-8").rstrip("=")
    return f"{ENC_PREFIX}{nonce_b64}:{ct_b64}"


def decrypt_text(value: Optional[str]) -> str:
    """
    Decrypts an `enc:v1:` string. If the value is legacy unencrypted plaintext,
    returns it safely as-is so existing records remain readable without data loss.
    """
    if value is None:
        return ""
    text = str(value)
    if not text.startswith(ENC_PREFIX):
        return text
    try:
        body = text[len(ENC_PREFIX):]
        nonce_b64, ct_b64 = body.split(":", 1)
        if nonce_b64 == "plain":
            return base64.urlsafe_b64decode(ct_b64).decode("utf-8")
        if AESGCM is None:
            return ""
        nonce = base64.urlsafe_b64decode(nonce_b64 + "=" * (-len(nonce_b64) % 4))
        ciphertext = base64.urlsafe_b64decode(ct_b64 + "=" * (-len(ct_b64) % 4))
        key = _derive_master_key()
        aesgcm = AESGCM(key)
        plain_bytes = aesgcm.decrypt(nonce, ciphertext, None)
        return plain_bytes.decode("utf-8")
    except Exception as e:
        logger.error(f"Field decryption failed: {e}")
        return ""


def encrypt_json_payload(data: Any) -> str:
    """Serializes JSON data and wraps it in an encrypted envelope for storage."""
    if data is None:
        return ""
    raw_json = json.dumps(data, ensure_ascii=False)
    return json.dumps({"_enc": encrypt_text(raw_json)})


def decrypt_json_payload(stored: Any, default: Any = None) -> Any:
    """Decrypts an encrypted JSON envelope or parses legacy plaintext JSON safely."""
    if stored is None or stored == "":
        return default
    obj = stored
    if isinstance(stored, str):
        if stored.startswith(ENC_PREFIX):
            dec = decrypt_text(stored)
            try:
                return json.loads(dec)
            except Exception:
                return default
        try:
            obj = json.loads(stored)
        except Exception:
            return default
    if isinstance(obj, dict) and "_enc" in obj and len(obj) == 1:
        dec = decrypt_text(obj["_enc"])
        try:
            return json.loads(dec)
        except Exception:
            return default
    return obj


def encrypt_bytes(raw_bytes: bytes) -> bytes:
    """Encrypts binary backup archives using AES-256-GCM."""
    key = _derive_master_key()
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ct = aesgcm.encrypt(nonce, raw_bytes, None)
    return b"ZAVENC1" + nonce + ct


def decrypt_bytes(blob: bytes) -> bytes:
    """Decrypts binary backup archives encrypted by `encrypt_bytes`."""
    if not blob.startswith(b"ZAVENC1"):
        return blob
    nonce = blob[7:19]
    ct = blob[19:]
    key = _derive_master_key()
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(nonce, ct, None)


def sha256_bytes(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()
