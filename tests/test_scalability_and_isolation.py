"""Multi-user isolation, concurrency, error handling, and security tests for INFOJOY."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
from job_store import InMemoryJobStore
from user_store import UserStore


class TestScalabilityAndIsolation(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()

    def test_job_store_atomic_claim_and_release(self):
        store = InMemoryJobStore()
        first = store.claim_active_key("user_a", "movie::1::720p", "job_1")
        second = store.claim_active_key("user_a", "movie::1::720p", "job_2")
        other_user = store.claim_active_key("user_b", "movie::1::720p", "job_3")

        self.assertEqual(first, "job_1")
        self.assertEqual(second, "job_1")
        self.assertEqual(other_user, "job_3")

        # Releasing with wrong job_id must not release
        store.release_active_key("user_a", "movie::1::720p", "job_2")
        self.assertEqual(store.claim_active_key("user_a", "movie::1::720p", "job_4"), "job_1")

        # Releasing with matching job_id frees the slot
        store.release_active_key("user_a", "movie::1::720p", "job_1")
        self.assertEqual(store.claim_active_key("user_a", "movie::1::720p", "job_4"), "job_4")

    def test_user_store_wal_and_concurrent_reads_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "concurrent_users.db")
            store = UserStore(db_path)
            health = store.health()
            self.assertTrue(health["ok"])

            user, err = store.register("concur_user", "concur@example.com", "StrongPass123!")
            self.assertIsNone(err)
            self.assertIsNotNone(user)
            uid = user["id"]

            def _worker(idx: int):
                store.upsert_history(uid, {"id": f"m-{idx}", "title": f"Movie {idx}"})
                fetched = store.get_user(uid)
                hist = store.get_history(uid, limit=20)
                return fetched is not None and len(hist) >= 1

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(_worker, range(24)))
            self.assertTrue(all(results))

    def test_api_discover_pagination(self):
        r = self.client.get("/api/discover?page=1&per_page=5")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["per_page"], 5)
        self.assertLessEqual(len(data["items"]), 5)
        self.assertGreaterEqual(data["total"], len(data["items"]))

        r_bad = self.client.get("/api/discover?page=abc")
        self.assertEqual(r_bad.status_code, 400)
        self.assertFalse(r_bad.get_json()["success"])

    def test_health_includes_db_workers_and_metrics(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertIn("database", data["components"])
        self.assertTrue(data["components"]["database"]["ok"])
        self.assertIn("workers", data)
        self.assertIn("metrics", data)

    def test_cross_origin_mutation_blocked(self):
        r = self.client.post(
            "/cancel_download",
            json={"job_id": "0" * 32},
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertFalse(r.get_json()["success"])

    def test_structured_error_handlers(self):
        r404 = self.client.get("/api/does-not-exist")
        self.assertEqual(r404.status_code, 404)
        self.assertEqual(r404.get_json()["code"], 404)

    def test_classify_download_error_diagnostics(self):
        import requests
        from downloader import classify_download_error
        from download_engine.errors import DownloadErrorCode

        code_to, _ = classify_download_error(requests.exceptions.Timeout("read timed out"))
        self.assertEqual(code_to, DownloadErrorCode.NETWORK_TIMEOUT.value)

        code_dns, _ = classify_download_error(
            requests.exceptions.ConnectionError("NameResolutionError: Failed to resolve 'bad.example'")
        )
        self.assertEqual(code_dns, DownloadErrorCode.DNS_FAILURE.value)

        for status, expected in (
            (403, DownloadErrorCode.UPSTREAM_FORBIDDEN.value),
            (404, DownloadErrorCode.PAGE_NOT_FOUND.value),
            (429, DownloadErrorCode.RATE_LIMITED.value),
            (503, DownloadErrorCode.UPSTREAM_SERVER_ERROR.value),
        ):
            resp = requests.Response()
            resp.status_code = status
            code, _ = classify_download_error(requests.exceptions.HTTPError(response=resp))
            self.assertEqual(code, expected)

        code_inc, _ = classify_download_error(ValueError("Incomplete download: received 10 of 100 bytes."))
        self.assertEqual(code_inc, DownloadErrorCode.FILE_VERIFICATION_FAILED.value)

        code_st, _ = classify_download_error(PermissionError("Disk full"))
        self.assertEqual(code_st, DownloadErrorCode.STORAGE_ERROR.value)

    def test_multi_browser_session_isolation(self):
        """Simulate Edge, Opera, and Chrome clients accessing INFOJOY simultaneously."""
        edge = web.app.test_client()
        opera = web.app.test_client()
        chrome = web.app.test_client()

        id_edge = edge.get("/api/session/identity").get_json()["user_id"]
        id_opera = opera.get("/api/session/identity").get_json()["user_id"]
        id_chrome = chrome.get("/api/session/identity").get_json()["user_id"]

        self.assertNotEqual(id_edge, id_opera)
        self.assertNotEqual(id_opera, id_chrome)
        self.assertNotEqual(id_edge, id_chrome)

        # Cross-user job status access must return 404/403, never another user's job
        fake_jid = "a" * 32
        web._JOB_STORE.save_snapshot(fake_jid, id_edge, {"job_id": fake_jid, "_owner_id": id_edge, "status": "downloading"})
        r_opera = opera.get(f"/download_status?job_id={fake_jid}")
        self.assertEqual(r_opera.status_code, 403)


if __name__ == "__main__":
    unittest.main()
