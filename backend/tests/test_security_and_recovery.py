import os
import sys
import time
import uuid
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Isolate test database before importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="zavran_sec_test_")
os.environ["TESTING"] = "true"
os.environ["ZAVRAN_DB_PATH"] = os.path.join(_TEST_TMP_DIR, "zavran_security_test.db")
os.environ.setdefault("AUTH_SECRET", "zavran-test-auth-secret-32bytes-minimum-ok")
os.environ.setdefault("DATA_ENCRYPTION_KEY", "zavran-test-data-encryption-key-32bytes!!")

from fastapi.testclient import TestClient

from backend.main import app
from backend import database as db
from backend.clerk_auth import ClerkAuth
from backend.services.security_crypto import encrypt_text, decrypt_text
from backend.services.security_middleware import rate_limiter
from backend.services.audit_logger import log_audit_event
from backend.services.backup_recovery import create_backup, verify_backup, restore_backup, BACKUP_DIR


def _make_auth_token(user_id: str, email: str, name: str, role: str = "candidate") -> str:
    db.create_or_update_user(
        email=email,
        name=name,
        clerk_user_id=user_id,
        role=role,
    )
    db.set_user_app_role(user_id, role)
    return ClerkAuth.create_signed_session_token(
        user_id=user_id,
        email=email,
        name=name,
    )


class TestSecurityAndDisasterRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        cls.client = TestClient(app)

    def setUp(self):
        rate_limiter.reset()
        self.suffix = uuid.uuid4().hex[:8]
        self.alice_id = f"user_sec_alice_{self.suffix}"
        self.bob_id = f"user_sec_bob_{self.suffix}"
        self.interviewer_id = f"user_sec_int_{self.suffix}"
        self.admin_id = f"user_sec_admin_{self.suffix}"

        self.alice_token = _make_auth_token(
            self.alice_id, f"alice.{self.suffix}@example.com", "Alice Candidate", "candidate"
        )
        self.bob_token = _make_auth_token(
            self.bob_id, f"bob.{self.suffix}@example.com", "Bob Candidate", "candidate"
        )
        self.interviewer_token = _make_auth_token(
            self.interviewer_id, f"int.{self.suffix}@example.com", "Ivan Interviewer", "interviewer"
        )
        self.admin_token = _make_auth_token(
            self.admin_id, f"admin.{self.suffix}@example.com", "Ada Admin", "admin"
        )

        self.alice_headers = {"Authorization": f"Bearer {self.alice_token}"}
        self.bob_headers = {"Authorization": f"Bearer {self.bob_token}"}
        self.interviewer_headers = {"Authorization": f"Bearer {self.interviewer_token}"}
        self.admin_headers = {"Authorization": f"Bearer {self.admin_token}"}

    def tearDown(self):
        rate_limiter.set_limits("auth", int(os.getenv("RATE_LIMIT_AUTH_PER_MIN", "30")), 60)
        rate_limiter.reset()

    def test_01_static_secret_paths_and_security_headers(self):
        for sensitive_path in [
            "/.env",
            "/backend/data/users.db",
            "/backend/config/settings.py",
            "/supabase/migrations/001_zavran_persistence_rls.sql",
            "/scripts/backup_and_recover.py",
            "/backend/backups/test.zavbak",
        ]:
            res = self.client.get(sensitive_path)
            self.assertEqual(res.status_code, 404, f"Sensitive path should be blocked: {sensitive_path}")

        api_res = self.client.get("/api/health")
        self.assertEqual(api_res.status_code, 200)
        self.assertEqual(api_res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(api_res.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("max-age=", api_res.headers.get("Strict-Transport-Security", ""))
        self.assertIn("no-store", api_res.headers.get("Cache-Control", ""))

    def test_02_unauthenticated_and_invalid_token_rejected(self):
        bad_headers = {"Authorization": "Bearer invalid.jwt.token"}
        protected = [
            ("GET", "/api/user/interviews"),
            ("GET", "/api/user/profile"),
            ("GET", "/api/admin/audit-logs"),
            ("POST", "/api/admin/backups/create"),
            ("POST", "/api/rag/reindex"),
            ("GET", "/api/interview/monitoring/evidence/frame_abc"),
        ]
        for method, url in protected:
            r_no = self.client.request(method, url)
            self.assertEqual(r_no.status_code, 401, f"{method} {url} should require auth")
            r_bad = self.client.request(method, url, headers=bad_headers)
            self.assertEqual(r_bad.status_code, 401, f"{method} {url} should reject invalid token")

    def test_03_rbac_prevents_privilege_escalation(self):
        admin_only = [
            ("POST", "/api/admin/questions", {"role": "SRE", "category": "system", "skill": "Security", "question": "Q", "ideal_answer": "Zero trust"}),
            ("DELETE", "/api/admin/questions/nonexistent_q_id", None),
            ("GET", "/api/admin/audit-logs", None),
            ("GET", "/api/admin/backups", None),
            ("POST", "/api/admin/backups/create", None),
            ("POST", "/api/admin/retention/purge", None),
            ("POST", "/api/rag/reindex", None),
            ("POST", "/api/admin/dataset/sync", None),
        ]
        for method, url, payload in admin_only:
            res_cand = self.client.request(method, url, headers=self.alice_headers, json=payload)
            self.assertEqual(res_cand.status_code, 403, f"Candidate must get 403 on {method} {url}")

            res_int = self.client.request(method, url, headers=self.interviewer_headers, json=payload)
            self.assertEqual(res_int.status_code, 403, f"Interviewer must get 403 on {method} {url}")

        # Interviewer IS allowed to read question bank & dataset status, whereas Candidate is blocked (403)
        for url in [
            "/api/admin/questions",
            "/api/admin/question-bank/stats",
            "/api/admin/dataset/status",
        ]:
            self.assertEqual(self.client.get(url, headers=self.alice_headers).status_code, 403)
            self.assertEqual(self.client.get(url, headers=self.interviewer_headers).status_code, 200)

        # Candidate cannot promote themselves via admin role endpoint
        esc = self.client.post(
            f"/api/admin/users/{self.alice_id}/role",
            headers=self.alice_headers,
            json={"role": "admin"},
        )
        self.assertEqual(esc.status_code, 403)
        self.assertEqual(db.get_user_app_role(self.alice_id), "candidate")

        # Admin can inspect audit logs & manage roles cleanly
        adm_logs = self.client.get("/api/admin/audit-logs", headers=self.admin_headers)
        self.assertEqual(adm_logs.status_code, 200)

        promote = self.client.post(
            f"/api/admin/users/{self.bob_id}/role",
            headers=self.admin_headers,
            json={"role": "interviewer"},
        )
        self.assertEqual(promote.status_code, 200)
        self.assertEqual(db.get_user_app_role(self.bob_id), "interviewer")

    def test_04_cross_user_isolation_and_spoof_prevention(self):
        room_code = f"room_{self.suffix}"
        db.save_interview(
            room_code=room_code,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice Candidate",
            role="Backend Engineer",
            status="scheduled",
        )
        db.save_qa_pair(
            interview_id=room_code,
            question_id=f"q_{self.suffix}",
            question_text="Explain zero trust.",
            answer_text="Alice confidential answer",
            score=9.0,
            feedback="Great",
            question_index=1,
            user_id=self.alice_id,
        )
        db.save_interview_report(
            interview_id=room_code,
            candidate_id=self.alice_id,
            report={"overall_score": 90.0, "summary": "Alice private report"},
            overall_score=90.0,
            available_at=time.time() - 5,
        )

        # Bob cannot hijack Alice's interview session via /api/interview/prepare
        hijack_prep = self.client.post(
            "/api/interview/prepare",
            headers=self.bob_headers,
            json={
                "interview_id": room_code,
                "candidate_name": "Attacker",
                "target_role": "Backend Engineer",
            },
        )
        self.assertEqual(hijack_prep.status_code, 403)

        # Bob cannot spoof Alice's clerk_user_id in /api/auth/sync
        spoof_sync = self.client.post(
            "/api/auth/sync",
            headers=self.bob_headers,
            json={
                "clerk_user_id": self.alice_id,
                "email": f"bob.{self.suffix}@example.com",
            },
        )
        self.assertEqual(spoof_sync.status_code, 403)

        # Bob cannot read Alice's interview, QA, or report
        self.assertEqual(
            self.client.get(f"/api/user/interviews/{room_code}", headers=self.bob_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/api/user/interviews/{room_code}/qa", headers=self.bob_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/api/interview-report/{room_code}", headers=self.bob_headers).status_code,
            403,
        )

    def test_05_encryption_at_rest_for_pii_answers_and_reports(self):
        secret_phone = "+1-555-867-5309"
        secret_resume = "Confidential Alice Resume: Patent Pending Quantum Cache"
        secret_answer = "Confidential Alice Answer: Designed zero-trust microservice architecture"
        room_code = f"enc_{self.suffix}"

        # Save user profile with PII
        res_prof = self.client.post(
            "/api/user/profile",
            headers=self.alice_headers,
            json={
                "name": "Alice Encrypted",
                "phone": secret_phone,
                "resume_text": secret_resume,
            },
        )
        self.assertEqual(res_prof.status_code, 200)

        # Save dossier + interview + QA + report
        dossier_id = f"dos_{self.suffix}"
        db.save_user_dossier(
            user_id=self.alice_id,
            dossier=[
                {
                    "id": dossier_id,
                    "fileName": "alice_cv.pdf",
                    "extractedText": secret_resume,
                    "skills": ["Python", "PostgreSQL"],
                    "note": "TOP_SECRET_NOTE",
                    "isPrimary": True,
                }
            ],
        )
        db.save_interview(
            room_code=room_code,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice Encrypted",
            role="Staff Engineer",
            status="Completed",
            score=91.5,
        )
        db.save_qa_pair(
            interview_id=room_code,
            question_id=f"q1_{self.suffix}",
            question_text="Describe your security design.",
            answer_text=secret_answer,
            score=9.2,
            feedback="Strong zero-trust posture",
            question_index=1,
            user_id=self.alice_id,
        )
        db.save_interview_report(
            interview_id=room_code,
            candidate_id=self.alice_id,
            report={
                "candidate_name": "Alice Encrypted",
                "overall_score": 91.5,
                "strengths": ["Clear threat modeling: CONFIDENTIAL_REPORT_MARKER"],
            },
            overall_score=91.5,
            completed_at=time.time() - 700,
            available_at=time.time() - 100,
        )

        # Raw SQLite file MUST store enc:v1: ciphertext, NOT plaintext
        raw_conn = sqlite3.connect(db.DB_PATH)
        raw_conn.row_factory = sqlite3.Row
        u_row = raw_conn.execute(
            "SELECT phone, resume_text FROM users WHERE clerk_user_id = ?", (self.alice_id,)
        ).fetchone()
        self.assertTrue(str(u_row["phone"]).startswith("enc:v1:"))
        self.assertTrue(str(u_row["resume_text"]).startswith("enc:v1:"))
        self.assertNotIn(secret_phone, str(u_row["phone"]))
        self.assertNotIn("Quantum Cache", str(u_row["resume_text"]))

        d_row = raw_conn.execute(
            "SELECT extracted_text, metadata_json FROM candidate_dossiers WHERE id = ?", (dossier_id,)
        ).fetchone()
        self.assertTrue(str(d_row["extracted_text"]).startswith("enc:v1:"))
        self.assertNotIn("Quantum Cache", str(d_row["extracted_text"]))

        qa_row = raw_conn.execute(
            "SELECT candidate_answer FROM interview_qa_pairs WHERE interview_id = ?", (room_code,)
        ).fetchone()
        self.assertTrue(str(qa_row["candidate_answer"]).startswith("enc:v1:"))
        self.assertNotIn("zero-trust", str(qa_row["candidate_answer"]))

        rep_row = raw_conn.execute(
            "SELECT report_json FROM interview_reports WHERE interview_id = ?", (room_code,)
        ).fetchone()
        rep_envelope = json.loads(str(rep_row["report_json"]))
        self.assertTrue(str(rep_envelope.get("_enc", "")).startswith("enc:v1:"))
        self.assertNotIn("CONFIDENTIAL_REPORT_MARKER", str(rep_row["report_json"]))
        raw_conn.close()

        # API endpoints transparently decrypt for authorized owner
        prof_get = self.client.get("/api/user/profile", headers=self.alice_headers).json()
        self.assertEqual(prof_get["profile"]["phone"], secret_phone)
        self.assertEqual(prof_get["profile"]["resume_text"], secret_resume)

        qa_get = self.client.get(f"/api/user/interviews/{room_code}/qa", headers=self.alice_headers).json()
        self.assertEqual(qa_get["qa_pairs"][0]["candidate_answer"], secret_answer)

        rep_get = self.client.get(f"/api/interview-report/{room_code}", headers=self.alice_headers).json()
        self.assertIn("CONFIDENTIAL_REPORT_MARKER", json.dumps(rep_get))

    def test_06_soft_delete_and_controlled_recovery(self):
        room_code = f"soft_{self.suffix}"
        dossier_id = f"dos_soft_{self.suffix}"
        db.save_interview(
            room_code=room_code,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice",
            role="Security Engineer",
            status="Completed",
            score=84.0,
        )
        db.save_user_dossier(
            user_id=self.alice_id,
            dossier=[
                {
                    "id": dossier_id,
                    "fileName": "soft_cv.txt",
                    "extractedText": "Soft delete recovery test dossier",
                }
            ],
        )

        # Bob cannot soft-delete Alice's interview or dossier (anti-enumeration 404/403)
        self.assertIn(
            self.client.delete(f"/api/user/interviews/{room_code}", headers=self.bob_headers).status_code,
            (403, 404),
        )
        self.assertIn(
            self.client.delete(f"/api/user/dossier/{dossier_id}", headers=self.bob_headers).status_code,
            (403, 404),
        )

        # Alice soft-deletes both
        self.assertEqual(
            self.client.delete(f"/api/user/interviews/{room_code}", headers=self.alice_headers).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(f"/api/user/dossier/{dossier_id}", headers=self.alice_headers).status_code,
            200,
        )

        # Both hidden from active endpoints
        active_ints = self.client.get("/api/user/interviews", headers=self.alice_headers).json()["interviews"]
        self.assertFalse(any(i["room_code"] == room_code for i in active_ints))
        active_dos = self.client.get("/api/user/dossier", headers=self.alice_headers).json()["dossier"]
        self.assertFalse(any(d["id"] == dossier_id for d in active_dos))

        # Both appear in recoverable /api/user/deleted-records
        deleted = self.client.get("/api/user/deleted-records", headers=self.alice_headers).json()
        self.assertTrue(any(i["room_code"] == room_code for i in deleted["interviews"]))
        self.assertTrue(any(d["id"] == dossier_id for d in deleted["dossiers"]))

        # Bob cannot restore Alice's records
        self.assertIn(
            self.client.post(f"/api/user/interviews/{room_code}/restore", headers=self.bob_headers).status_code,
            (403, 404),
        )

        # Alice restores both
        self.assertEqual(
            self.client.post(f"/api/user/interviews/{room_code}/restore", headers=self.alice_headers).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/user/dossier/{dossier_id}/restore", headers=self.alice_headers).status_code,
            200,
        )

        restored_ints = self.client.get("/api/user/interviews", headers=self.alice_headers).json()["interviews"]
        self.assertTrue(any(i["room_code"] == room_code for i in restored_ints))
        restored_dos = self.client.get("/api/user/dossier", headers=self.alice_headers).json()["dossier"]
        self.assertTrue(any(d["id"] == dossier_id for d in restored_dos))

    def test_07_audit_logging_redacts_secrets_and_isolates_user_queries(self):
        entry = log_audit_event(
            action="TEST_AUDIT_REDACTION",
            actor_user_id=self.alice_id,
            actor_role="candidate",
            resource_type="interview",
            resource_id="room_x",
            metadata={
                "password": "SuperSecretPassword123",
                "api_key": "sk-live-secret-999",
                "resume_text": "Private CV body",
                "candidate_answer": "Private answer text",
                "safe_field": "visible_value",
            },
        )
        meta = entry["metadata_json"]
        self.assertEqual(meta["password"], "[REDACTED]")
        self.assertEqual(meta["api_key"], "[REDACTED]")
        self.assertEqual(meta["resume_text"], "[REDACTED]")
        self.assertEqual(meta["candidate_answer"], "[REDACTED]")
        self.assertEqual(meta["safe_field"], "visible_value")

        # User audit endpoint only shows caller's own events
        bob_logs = self.client.get("/api/user/audit-logs", headers=self.bob_headers).json()["audit_logs"]
        self.assertFalse(any(l["actor_user_id"] == self.alice_id for l in bob_logs))

        alice_logs = self.client.get("/api/user/audit-logs", headers=self.alice_headers).json()["audit_logs"]
        self.assertTrue(any(l["action"] == "TEST_AUDIT_REDACTION" for l in alice_logs))

    def test_08_rate_limiting_and_input_validation(self):
        # Input validation: invalid room code & disallowed upload extension
        bad_room = self.client.post(
            "/api/interview/prepare",
            headers=self.alice_headers,
            json={"interview_id": "../etc/passwd", "candidate_name": "A", "target_role": "SRE"},
        )
        self.assertEqual(bad_room.status_code, 400)

        bad_upload = self.client.post(
            "/api/rag/upload-resume",
            headers=self.alice_headers,
            files={"file": ("malware.exe", b"MZ-binary", "application/octet-stream")},
        )
        self.assertEqual(bad_upload.status_code, 400)

        # Rate limiting on auth tier
        rate_limiter.reset()
        rate_limiter.set_limits("auth", 3, 60)
        statuses = []
        for _ in range(4):
            r = self.client.post(
                "/api/auth/sync",
                headers=self.alice_headers,
                json={"clerk_user_id": self.alice_id, "email": f"alice.{self.suffix}@example.com"},
            )
            statuses.append(r.status_code)
            if r.status_code == 429:
                self.assertIn("Retry-After", r.headers)
        self.assertEqual(statuses, [200, 200, 200, 429])

    def test_09_encrypted_backup_verify_tamper_detection_and_staging_restore(self):
        room_code = f"bkp_{self.suffix}"
        db.save_interview(
            room_code=room_code,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice Backup",
            role="Site Reliability Engineer",
            status="Completed",
            score=95.0,
        )

        # Create backup via admin API
        create_res = self.client.post(
            "/api/admin/backups/create?reason=unit_test", headers=self.admin_headers
        )
        self.assertEqual(create_res.status_code, 200)
        backup_id = create_res.json()["backup"]["id"]

        # Verify checksum + encryption
        verify_res = self.client.post(
            f"/api/admin/backups/{backup_id}/verify", headers=self.admin_headers
        )
        self.assertEqual(verify_res.status_code, 200)
        self.assertTrue(verify_res.json()["valid"])

        # Staging restore into an isolated SQLite DB (non-destructive)
        staging_db = os.path.join(_TEST_TMP_DIR, f"staging_restore_{self.suffix}.db")
        restore_res = restore_backup(
            backup_id,
            target_sqlite_path=staging_db,
            dry_run=False,
            actor_user_id=self.admin_id,
        )
        self.assertTrue(restore_res["restored"])
        self.assertGreaterEqual(restore_res["restored_counts"]["interviews"], 1)

        sconn = sqlite3.connect(staging_db)
        sconn.row_factory = sqlite3.Row
        restored_row = sconn.execute(
            "SELECT id, clerk_user_id, role FROM interviews WHERE id = ?", (room_code,)
        ).fetchone()
        sconn.close()
        self.assertIsNotNone(restored_row)
        self.assertEqual(restored_row["clerk_user_id"], self.alice_id)

        # Tamper detection: corrupt 1 byte in archive -> verify_backup MUST fail
        archive_path = BACKUP_DIR / f"{backup_id}.zavbak"
        tampered = bytearray(archive_path.read_bytes())
        tampered[-10] ^= 0xFF
        archive_path.write_bytes(bytes(tampered))
        with self.assertRaises(Exception):
            verify_backup(backup_id)

        # Clean up test backup files from backend/backups
        for suffix in (".zavbak", ".meta.json"):
            p = BACKUP_DIR / f"{backup_id}{suffix}"
            if p.exists():
                p.unlink()

    def test_10_retention_settings_and_expired_purge(self):
        # Alice sets custom retention window via /api/user/privacy-settings
        set_ret = self.client.post(
            "/api/user/privacy-settings",
            headers=self.alice_headers,
            json={"retention_days": 30},
        )
        self.assertEqual(set_ret.status_code, 200)
        self.assertEqual(set_ret.json()["retention_days"], 30)

        expired_room = f"exp_{self.suffix}"
        fresh_room = f"fresh_{self.suffix}"
        db.save_interview(
            room_code=expired_room,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice",
            role="Expired Role",
            status="Completed",
        )
        db.save_interview(
            room_code=fresh_room,
            user_id=self.alice_id,
            clerk_user_id=self.alice_id,
            candidate_name="Alice",
            role="Active Role",
            status="Completed",
        )

        # Soft-delete expired_room and force its retention_until into the past
        self.client.delete(f"/api/user/interviews/{expired_room}", headers=self.alice_headers)
        past_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        conn = db.get_connection()
        conn.execute("UPDATE interviews SET retention_until = ? WHERE id = ?", (past_ts, expired_room))
        conn.commit()
        conn.close()

        purge_res = self.client.post("/api/admin/retention/purge", headers=self.admin_headers)
        self.assertEqual(purge_res.status_code, 200)
        self.assertGreaterEqual(purge_res.json()["purged"]["interviews"], 1)

        # Expired soft-deleted interview purged; active interview intact
        conn = db.get_connection()
        exp_row = conn.execute("SELECT id FROM interviews WHERE id = ?", (expired_room,)).fetchone()
        act_row = conn.execute("SELECT id FROM interviews WHERE id = ?", (fresh_room,)).fetchone()
        conn.close()
        self.assertIsNone(exp_row)
        self.assertIsNotNone(act_row)

    def test_11_migration_002_rls_and_no_hardcoded_keys(self):
        sql_path = Path(__file__).resolve().parents[2] / "supabase" / "migrations" / "002_security_rls_soft_delete_audit.sql"
        sql_text = sql_path.read_text(encoding="utf-8")
        for expected in [
            "ENABLE ROW LEVEL SECURITY",
            "AS RESTRICTIVE",
            "audit_logs",
            "backup_snapshots",
            "requesting_app_role",
            "deleted_at IS NULL",
        ]:
            self.assertIn(expected, sql_text)

        js_client = Path(__file__).resolve().parents[2] / "backend" / "supabaseClient.js"
        js_text = js_client.read_text(encoding="utf-8")
        self.assertNotIn("eyJhbGci", js_text, "supabaseClient.js must not contain hardcoded JWT keys")


if __name__ == "__main__":
    unittest.main()
