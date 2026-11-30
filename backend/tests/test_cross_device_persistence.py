import time
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from backend.main import app
from backend.clerk_auth import ClerkAuth
from backend.interview_engine import interview_engine
from backend.database import (
    delete_user_account_data,
    get_interview_by_room_code,
    get_qa_pairs,
    get_interview_report,
    save_interview_report,
)
from backend.providers.email_provider import EmailService, MockConsoleEmailProvider


class TestCrossDevicePersistence(unittest.TestCase):
    def setUp(self):
        self.client_a = TestClient(app)
        self.client_b = TestClient(app)
        EmailService.set_provider(MockConsoleEmailProvider())
        interview_engine.sessions.clear()
        interview_engine.user_interviews.clear()
        interview_engine.user_profiles.clear()
        interview_engine.user_dossiers.clear()

        self.uid_a = f"user_cross_a_{uuid.uuid4().hex[:8]}"
        self.email_a = f"alice_{uuid.uuid4().hex[:6]}@example.com"
        self.uid_b = f"user_cross_b_{uuid.uuid4().hex[:8]}"
        self.email_b = f"bob_{uuid.uuid4().hex[:6]}@example.com"

        self.token_a = ClerkAuth.create_signed_session_token(self.uid_a, self.email_a, "Alice Cross")
        self.token_b = ClerkAuth.create_signed_session_token(self.uid_b, self.email_b, "Bob Cross")
        self.headers_a = {"Authorization": f"Bearer {self.token_a}"}
        self.headers_b = {"Authorization": f"Bearer {self.token_b}"}

    def tearDown(self):
        delete_user_account_data(self.uid_a, self.email_a)
        delete_user_account_data(self.uid_b, self.email_b)

    def test_chrome_a_to_chrome_b_full_persistence_and_isolation(self):
        # 1. Chrome A: Sync Clerk user, save profile & dossier
        sync_res = self.client_a.post(
            "/api/auth/sync",
            headers=self.headers_a,
            json={
                "email": self.email_a,
                "name": "Alice Cross",
                "auth_provider": "clerk",
                "clerk_user_id": self.uid_a,
            },
        )
        self.assertEqual(sync_res.status_code, 200)
        self.assertEqual(sync_res.json()["user"]["clerk_user_id"], self.uid_a)

        prof_res = self.client_a.post(
            "/api/user/profile",
            headers=self.headers_a,
            json={
                "name": "Alice Cross",
                "email": self.email_a,
                "role": "Staff Distributed Systems Engineer",
                "location": "Bengaluru",
                "resumeFileName": "alice_cv.pdf",
                "isUploaded": True,
            },
        )
        self.assertEqual(prof_res.status_code, 200)

        dos_res = self.client_a.post(
            "/api/user/dossier",
            headers=self.headers_a,
            json=[
                {
                    "id": "dos_alice_1",
                    "fileName": "alice_cv.pdf",
                    "fileSize": "142 KB",
                    "extractedText": "Distributed consensus, Kafka, PostgreSQL, Kubernetes",
                    "skills": ["Kafka", "PostgreSQL", "Kubernetes"],
                    "isPrimary": True,
                }
            ],
        )
        self.assertEqual(dos_res.status_code, 200)

        # 2. Chrome A: Schedule, start, answer a question, and complete an interview
        room_code = f"ZAV-CROSS-{uuid.uuid4().hex[:6].upper()}"
        sched_res = self.client_a.post(
            "/api/user/interviews/schedule",
            headers=self.headers_a,
            json={
                "room_code": room_code,
                "role": "Staff Distributed Systems Engineer",
                "company": "Stripe",
                "interviewer": "Zaroon",
                "date": "2026-11-28",
                "time": "12:00 PM",
                "candidate_name": "Alice Cross",
                "scheduled_epoch": time.time() - 60,
            },
        )
        self.assertEqual(sched_res.status_code, 200)

        start_res = self.client_a.post(f"/api/interview/{room_code}/start", headers=self.headers_a)
        self.assertEqual(start_res.status_code, 200)
        self.assertEqual(start_res.json()["session"]["status"], "in_progress")

        ans_res = self.client_a.post(
            f"/api/interview/{room_code}/process-response",
            headers=self.headers_a,
            json={
                "question_index": 0,
                "speech_text": "We decouple ingestion with Kafka partitions, apply backpressure, and use Redis semantic caching for sub-100ms retrieval.",
            },
        )
        self.assertEqual(ans_res.status_code, 200)

        # Persist completed report (backdated > 600s to test report retrieval on Chrome B)
        save_interview_report(
            interview_id=room_code,
            candidate_id=self.uid_a,
            overall_score=91.5,
            status="Strong Hire",
            completed_at=time.time() - 700,
            available_at=time.time() - 100,
            summary="Strong distributed architecture depth and clear trade-off articulation.",
        )

        # 3. Simulate switching to Chrome B / new device & server restart (wipe all RAM caches)
        interview_engine.sessions.clear()
        interview_engine.user_interviews.clear()
        interview_engine.user_profiles.clear()
        interview_engine.user_dossiers.clear()

        # Chrome B logs in with the same Clerk account
        me_b = self.client_b.get("/api/auth/me", headers=self.headers_a)
        self.assertEqual(me_b.status_code, 200)
        self.assertEqual(me_b.json()["user"]["clerk_user_id"], self.uid_a)
        self.assertEqual(me_b.json()["profile"]["role"], "Staff Distributed Systems Engineer")

        dos_b = self.client_b.get("/api/user/dossier", headers=self.headers_a)
        self.assertEqual(dos_b.status_code, 200)
        self.assertEqual(len(dos_b.json()["dossier"]), 1)
        self.assertEqual(dos_b.json()["dossier"][0]["fileName"], "alice_cv.pdf")

        hist_b = self.client_b.get("/api/user/interviews", headers=self.headers_a)
        self.assertEqual(hist_b.status_code, 200)
        interviews_a = hist_b.json()["interviews"]
        self.assertEqual(len(interviews_a), 1)
        self.assertEqual(interviews_a[0]["roomCode"], room_code)
        self.assertEqual(interviews_a[0]["status"], "completed")
        self.assertEqual(interviews_a[0]["score"], 91.5)

        qa_b = self.client_b.get(f"/api/user/interviews/{room_code}/qa", headers=self.headers_a)
        self.assertEqual(qa_b.status_code, 200)
        self.assertEqual(len(qa_b.json()["qa_pairs"]), 1)
        self.assertIn("Kafka partitions", qa_b.json()["qa_pairs"][0]["answer_text"])

        rep_b = self.client_b.get(f"/api/interview/{room_code}/report", headers=self.headers_a)
        self.assertEqual(rep_b.status_code, 200)
        self.assertEqual(rep_b.json()["status"], "ready")
        self.assertEqual(rep_b.json()["report"]["overall_score"], 91.5)

        # 4. Different account (User B) MUST NOT access User A's records
        self.assertEqual(len(self.client_b.get("/api/user/interviews", headers=self.headers_b).json()["interviews"]), 0)
        self.assertEqual(self.client_b.get(f"/api/user/interviews/{room_code}", headers=self.headers_b).status_code, 403)
        self.assertEqual(self.client_b.get(f"/api/user/interviews/{room_code}/qa", headers=self.headers_b).status_code, 403)
        self.assertEqual(self.client_b.get(f"/api/interview/{room_code}/report", headers=self.headers_b).status_code, 403)
        self.assertEqual(self.client_b.delete(f"/api/user/interviews/{room_code}", headers=self.headers_b).status_code, 404)

    def test_legacy_migration_and_duplicate_prevention(self):
        legacy_room = f"ZAV-LEG-{uuid.uuid4().hex[:6].upper()}"
        payload = {
            "profile": {
                "name": "Alice Legacy",
                "email": self.email_a,
                "role": "ML Engineer",
                "location": "Hyderabad",
                "resumeFileName": "legacy_resume.pdf",
                "isUploaded": True,
            },
            "dossier": [
                {"id": "leg_1", "fileName": "legacy_resume.pdf", "fileSize": "99 KB", "extractedText": "PyTorch"}
            ],
            "interviews": [
                {
                    "roomCode": legacy_room,
                    "role": "ML Engineer",
                    "company": "Zavran Partner",
                    "interviewer": "Zaroon",
                    "date": "2026-10-01",
                    "time": "10:00 AM",
                    "status": "completed",
                    "score": 84,
                }
            ],
            "reports": {
                legacy_room: {
                    "overall_score": 84,
                    "status": "Qualified",
                    "summary": "Migrated report summary",
                    "completed_at": time.time() - 1000,
                    "available_at": time.time() - 400,
                }
            },
        }

        res1 = self.client_a.post("/api/user/migrate-legacy", headers=self.headers_a, json=payload)
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.json()["migrated"]["interviews"], 1)
        self.assertEqual(res1.json()["migrated"]["reports"], 1)

        # Second call must be idempotent (0 duplicates)
        res2 = self.client_a.post("/api/user/migrate-legacy", headers=self.headers_a, json=payload)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["migrated"]["interviews"], 0)
        self.assertEqual(res2.json()["migrated"]["reports"], 0)

        interviews = self.client_a.get("/api/user/interviews", headers=self.headers_a).json()["interviews"]
        self.assertEqual(len(interviews), 1)
        self.assertIsNotNone(get_interview_report(legacy_room, user_id=self.uid_a))

    def test_signed_token_tamper_and_prod_auth_enforcement(self):
        # Tampered signed token is rejected
        bad_sig = self.token_a[:-4] + "XXXX"
        self.assertIsNone(ClerkAuth.verify_signed_session_token(bad_sig))

        # In non-test mode, unverified raw user_... string must be rejected
        with patch("backend.clerk_auth._is_test_runtime", return_value=False):
            self.assertIsNone(ClerkAuth.authenticate_request("Bearer user_unverified_impersonation"))
            # Signed zav1 token still succeeds
            verified = ClerkAuth.authenticate_request(f"Bearer {self.token_a}")
            self.assertIsNotNone(verified)
            self.assertEqual(verified["user_id"], self.uid_a)

    def test_supabase_rls_migration_sql_completeness(self):
        sql_path = Path(__file__).resolve().parents[2] / "supabase" / "migrations" / "001_zavran_persistence_rls.sql"
        self.assertTrue(sql_path.exists(), "Supabase migration SQL file must exist")
        sql_text = sql_path.read_text(encoding="utf-8")

        required_tables = [
            "public.users",
            "public.candidate_dossiers",
            "public.resume_facts",
            "public.interviews",
            "public.interview_plans",
            "public.interview_qa_pairs",
            "public.interview_reports",
            "public.monitoring_events",
            "public.monitoring_consents",
            "public.email_delivery_logs",
            "public.privacy_requests",
        ]
        for tbl in required_tables:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {tbl}", sql_text)
            self.assertIn(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY", sql_text)
        self.assertIn("CREATE OR REPLACE FUNCTION public.requesting_clerk_user_id()", sql_text)


if __name__ == "__main__":
    unittest.main()
