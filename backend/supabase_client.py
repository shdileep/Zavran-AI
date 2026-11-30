import json
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List
from contextlib import contextmanager

import httpx

from backend.config import settings, BASE_DIR

logger = logging.getLogger("ZavranAI.SupabaseClient")

MIGRATION_SQL_PATH = BASE_DIR / "supabase" / "migrations" / "001_zavran_persistence_rls.sql"
MIGRATION_SQL_PATHS = [
    BASE_DIR / "supabase" / "migrations" / "001_zavran_persistence_rls.sql",
    BASE_DIR / "supabase" / "migrations" / "002_security_rls_soft_delete_audit.sql",
    BASE_DIR / "supabase" / "migrations" / "003_zero_trust_hardening.sql",
]

_pg_pool = None
_pg_pool_checked = False
_pg_schema_applied = False
_last_supabase_error: Optional[str] = None


def _get_pg_pool():
    global _pg_pool, _pg_pool_checked, _last_supabase_error
    if _pg_pool is not None:
        return _pg_pool
    if _pg_pool_checked:
        return None
    _pg_pool_checked = True

    db_url = (settings.SUPABASE_DB_URL or "").strip()
    if not db_url:
        return None

    try:
        from psycopg2 import pool as pg_pool
        _pg_pool = pg_pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=10,
            dsn=db_url,
            connect_timeout=5,
        )
        _last_supabase_error = None
        logger.info("Connected to Supabase PostgreSQL via SUPABASE_DB_URL.")
        return _pg_pool
    except Exception as e:
        _last_supabase_error = f"PostgreSQL connection failed: {e}"
        logger.warning(_last_supabase_error)
        _pg_pool = None
        return None


def reset_supabase_connection_state():
    """Resets cached connection state (useful after updating .env or in tests)."""
    global _pg_pool, _pg_pool_checked, _pg_schema_applied, _last_supabase_error
    if _pg_pool is not None:
        try:
            _pg_pool.closeall()
        except Exception:
            pass
    _pg_pool = None
    _pg_pool_checked = False
    _pg_schema_applied = False
    _last_supabase_error = None


def ensure_postgres_schema():
    """Applies the Supabase schema & RLS SQL migration when direct PostgreSQL is connected."""
    global _pg_schema_applied, _last_supabase_error
    if _pg_schema_applied:
        return True
    pool = _get_pg_pool()
    if not pool:
        return False
    if not MIGRATION_SQL_PATH.exists():
        logger.warning(f"Migration SQL not found at {MIGRATION_SQL_PATH}")
        return False

    conn = None
    try:
        conn = pool.getconn()
        with conn.cursor() as cur:
            for m_path in MIGRATION_SQL_PATHS:
                if m_path.exists():
                    cur.execute(m_path.read_text(encoding="utf-8"))
        conn.commit()
        _pg_schema_applied = True
        logger.info("Supabase PostgreSQL schema and RLS policies verified/applied.")
        return True
    except Exception as e:
        if conn:
            conn.rollback()
        _last_supabase_error = f"Schema migration error: {e}"
        logger.error(_last_supabase_error)
        return False
    finally:
        if conn:
            pool.putconn(conn)


@contextmanager
def postgres_cursor(clerk_user_id: Optional[str] = None):
    """
    Yields a psycopg2 cursor inside a transaction.
    If clerk_user_id is provided, sets transaction-local `app.current_clerk_user_id`
    so PostgreSQL Row Level Security policies enforce user isolation.
    """
    pool = _get_pg_pool()
    if not pool:
        raise RuntimeError("PostgreSQL pool is not available")
    conn = pool.getconn()
    try:
        from psycopg2.extras import RealDictCursor
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if clerk_user_id:
                cur.execute("SELECT set_config('app.current_clerk_user_id', %s, true)", (clerk_user_id,))
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


class SupabaseRestClient:
    """
    Lightweight httpx-based Supabase PostgREST client.
    Supports both Service Role key (server-side) and Anon key + Clerk JWT (RLS-enforced).
    """

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        bearer_jwt: Optional[str] = None,
    ):
        self.url = (url or settings.SUPABASE_URL or "").rstrip("/")
        self.api_key = api_key or settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_ANON_KEY or ""
        self.bearer_jwt = bearer_jwt

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.api_key)

    def _headers(self, prefer: Optional[str] = None, user_jwt: Optional[str] = None) -> Dict[str, str]:
        auth_token = user_jwt or self.bearer_jwt or self.api_key
        headers = {
            "apikey": self.api_key,
            "Authorization": f"Bearer {auth_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    def ping(self) -> bool:
        global _last_supabase_error
        if not self.is_configured:
            _last_supabase_error = "SUPABASE_URL or SUPABASE_ANON_KEY/SUPABASE_SERVICE_ROLE_KEY missing"
            return False
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.get(f"{self.url}/rest/v1/", headers=self._headers())
                if resp.status_code < 500:
                    _last_supabase_error = None
                    return True
                _last_supabase_error = f"Supabase REST returned HTTP {resp.status_code}"
                return False
        except Exception as e:
            _last_supabase_error = f"Supabase REST unreachable: {e}"
            return False

    def select(
        self,
        table: str,
        filters: Optional[Dict[str, str]] = None,
        order: Optional[str] = None,
        limit: Optional[int] = None,
        user_jwt: Optional[str] = None,
        columns: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, str] = {"select": columns or "id"}
        if filters:
            params.update(filters)
        if order:
            params["order"] = order
        if limit is not None:
            params["limit"] = str(limit)

        with httpx.Client(timeout=8.0) as client:
            resp = client.get(
                f"{self.url}/rest/v1/{table}",
                params=params,
                headers=self._headers(user_jwt=user_jwt),
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []

    def upsert(
        self,
        table: str,
        payload: Any,
        on_conflict: Optional[str] = None,
        user_jwt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, str] = {}
        if on_conflict:
            params["on_conflict"] = on_conflict
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(
                f"{self.url}/rest/v1/{table}",
                params=params,
                headers=self._headers(
                    prefer="resolution=merge-duplicates,return=representation",
                    user_jwt=user_jwt,
                ),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])

    def update(
        self,
        table: str,
        filters: Dict[str, str],
        payload: Dict[str, Any],
        user_jwt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with httpx.Client(timeout=8.0) as client:
            resp = client.patch(
                f"{self.url}/rest/v1/{table}",
                params=filters,
                headers=self._headers(prefer="return=representation", user_jwt=user_jwt),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []

    def delete(
        self,
        table: str,
        filters: Dict[str, str],
        user_jwt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with httpx.Client(timeout=8.0) as client:
            resp = client.delete(
                f"{self.url}/rest/v1/{table}",
                params=filters,
                headers=self._headers(prefer="return=representation", user_jwt=user_jwt),
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []


def get_supabase_rest_client(user_jwt: Optional[str] = None) -> Optional[SupabaseRestClient]:
    client = SupabaseRestClient(bearer_jwt=user_jwt)
    return client if client.is_configured else None


def get_supabase_client():
    """
    Backwards-compatible helper: returns official supabase-py Client if installed,
    otherwise returns SupabaseRestClient.
    """
    if not settings.SUPABASE_URL or not (settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_ANON_KEY):
        raise ValueError(
            "Supabase credentials missing. Please set SUPABASE_URL and SUPABASE_ANON_KEY / SUPABASE_SERVICE_ROLE_KEY in .env"
        )
    try:
        from supabase import create_client, Client
        key = settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_ANON_KEY
        client: Client = create_client(settings.SUPABASE_URL, key)
        return client
    except ImportError:
        return SupabaseRestClient()


def get_storage_status() -> Dict[str, Any]:
    """Reports active persistence backend and Supabase diagnostic details."""
    pg_available = _get_pg_pool() is not None
    rest_client = SupabaseRestClient()
    has_service_key = bool(settings.SUPABASE_SERVICE_ROLE_KEY)
    has_db_url = bool(settings.SUPABASE_DB_URL)

    if pg_available:
        return {
            "backend": "supabase_postgres",
            "supabase_configured": True,
            "supabase_reachable": True,
            "has_service_role_key": has_service_key,
            "has_db_url": has_db_url,
            "rls_enabled": True,
            "error": None,
        }

    if rest_client.is_configured and has_service_key and rest_client.ping():
        return {
            "backend": "supabase_rest",
            "supabase_configured": True,
            "supabase_reachable": True,
            "has_service_role_key": has_service_key,
            "has_db_url": has_db_url,
            "rls_enabled": True,
            "error": None,
        }

    reason = _last_supabase_error
    if not reason:
        if not settings.SUPABASE_URL:
            reason = "SUPABASE_URL not configured"
        elif not has_db_url and not has_service_key:
            reason = "Missing SUPABASE_DB_URL and SUPABASE_SERVICE_ROLE_KEY in .env"
        else:
            reason = "Supabase endpoint unreachable"

    return {
        "backend": "sqlite_fallback",
        "supabase_configured": bool(settings.SUPABASE_URL),
        "supabase_reachable": False,
        "has_service_role_key": has_service_key,
        "has_db_url": has_db_url,
        "rls_enabled": False,
        "error": reason,
    }
