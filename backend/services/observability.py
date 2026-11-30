"""
Zavran AI — Lightweight Production Observability, Log Redaction & Security Alerting.
Tracks request latencies, HTTP error rates, auth/authz spikes, AI token usage/errors,
file upload failures, and redacts PII/secrets from Python application logs.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, List

_LOG_SECRET_PATTERNS = [
    (re.compile(r"Bearer\s+[A-Za-z0-9._\-]{10,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{12,}|pk_(?:live|test)_[A-Za-z0-9_\-]{10,}|sk_(?:live|test)_[A-Za-z0-9_\-]{10,}|gsk_[A-Za-z0-9_\-]{12,}|re_[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{16,})"), "[API_KEY_REDACTED]"),
    (re.compile(r"enc:v1:[A-Za-z0-9_\-=:]+"), "[CIPHERTEXT_REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[EMAIL_REDACTED]"),
]


class PIISecretRedactingFilter(logging.Filter):
    """Logging filter that redacts credentials, tokens, ciphertexts, and emails from log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = msg
            for pat, repl in _LOG_SECRET_PATTERNS:
                redacted = pat.sub(repl, redacted)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def install_log_redaction_filter() -> None:
    root_logger = logging.getLogger()
    if not any(isinstance(f, PIISecretRedactingFilter) for f in root_logger.filters):
        root_logger.addFilter(PIISecretRedactingFilter())


class ObservabilityTracker:
    """Thread-safe in-memory metrics and security-spike alerting tracker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.total_requests = 0
        self.status_counts: Dict[str, int] = defaultdict(int)
        self.latencies_ms: Deque[float] = deque(maxlen=500)
        self.ai_calls = 0
        self.ai_errors = 0
        self.ai_tokens_estimated = 0
        self.upload_success = 0
        self.upload_failures = 0
        self.backup_failures = 0
        self._auth_failures_by_actor: Dict[str, Deque[float]] = defaultdict(deque)
        self.alerts: Deque[Dict[str, Any]] = deque(maxlen=100)

    def record_request(self, path: str, status_code: int, duration_ms: float, client_ip: str = "") -> None:
        with self._lock:
            self.total_requests += 1
            bucket = f"{status_code // 100}xx"
            self.status_counts[bucket] += 1
            self.latencies_ms.append(round(duration_ms, 2))

            if status_code in (401, 403, 429):
                key = f"{client_ip or 'unknown'}:{status_code}"
                now = time.monotonic()
                dq = self._auth_failures_by_actor[key]
                cutoff = now - 60.0
                while dq and dq[0] < cutoff:
                    dq.popleft()
                dq.append(now)
                if len(dq) in (5, 15, 50):
                    alert = {
                        "severity": "high" if status_code == 403 else "medium",
                        "type": f"HTTP_{status_code}_BURST",
                        "client_ip": client_ip or "unknown",
                        "path": path,
                        "count_60s": len(dq),
                        "timestamp": time.time(),
                    }
                    self.alerts.append(alert)

    def record_ai_usage(self, provider: str, operation: str, tokens_est: int = 0, ok: bool = True) -> None:
        with self._lock:
            self.ai_calls += 1
            self.ai_tokens_estimated += max(0, int(tokens_est))
            if not ok:
                self.ai_errors += 1

    def record_upload(self, ok: bool = True) -> None:
        with self._lock:
            if ok:
                self.upload_success += 1
            else:
                self.upload_failures += 1

    def record_backup_failure(self, reason: str) -> None:
        with self._lock:
            self.backup_failures += 1
            self.alerts.append({
                "severity": "critical",
                "type": "BACKUP_FAILURE",
                "detail": reason[:200],
                "timestamp": time.time(),
            })

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            lats = sorted(self.latencies_ms)
            avg_ms = round(sum(lats) / len(lats), 2) if lats else 0.0
            p95_ms = lats[int(0.95 * (len(lats) - 1))] if lats else 0.0
            err_5xx = self.status_counts.get("5xx", 0)
            return {
                "uptime_seconds": round(time.time() - self.started_at, 1),
                "total_requests": self.total_requests,
                "status_buckets": dict(self.status_counts),
                "error_rate_5xx": round(err_5xx / self.total_requests, 4) if self.total_requests else 0.0,
                "latency_avg_ms": avg_ms,
                "latency_p95_ms": p95_ms,
                "ai_calls": self.ai_calls,
                "ai_errors": self.ai_errors,
                "ai_tokens_estimated": self.ai_tokens_estimated,
                "uploads": {"success": self.upload_success, "failures": self.upload_failures},
                "backup_failures": self.backup_failures,
                "recent_alerts": list(self.alerts)[-20:],
            }


observability = ObservabilityTracker()
install_log_redaction_filter()
