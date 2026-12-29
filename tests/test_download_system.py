"""Functional, route, storage, IDOR, and Vercel-compatibility tests for INFOJOY's download system."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
import storage


class TestDownloadSystem(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()

    def test_downloads_page_and_api_routes(self):
        r_page = self.client.get("/downloads")
        self.assertEqual(r_page.status_code, 200)
        html = r_page.get_data(as_text=True)
        self.assertIn("dlSearchInput", html)
        self.assertIn("dl-filter-tab", html)
        self.assertIn("statActive", html)
        self.assertIn("Expired", html)

        r_api = self.client.get("/api/download_jobs")
        self.assertEqual(r_api.status_code, 200)
        data = r_api.get_json()
        self.assertTrue(data["success"])
        self.assertIn("jobs", data)
        self.assertIn("files", data)
        self.assertIn("storage", data)

    def test_expired_job_returns_structured_404(self):
        missing_id = "a" * 32
        r = self.client.get(f"/download_status?job_id={missing_id}")
        self.assertEqual(r.status_code, 404)
        data = r.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(data["status"], "expired")
        self.assertEqual(data["display_status"], "Expired")

    def test_job_store_fallback_and_idor_protection(self):
        jid = "b" * 32
        web._JOB_STORE.save_snapshot(
            jid,
            "other-owner-id",
            {"job_id": jid, "status": "completed", "display_status": "Completed", "_owner_id": "other-owner-id"},
            ttl=120,
        )
        r = self.client.get(f"/download_status?job_id={jid}")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(r.get_json()["success"])

    def test_missing_file_returns_clear_json_404(self):
        r = self.client.get("/download_file/does_not_exist_12345.mp4?format=json")
        self.assertEqual(r.status_code, 404)
        data = r.get_json()
        self.assertFalse(data["success"])
        self.assertFalse(data["file_available"])

    def test_storage_filename_safety(self):
        for bad in ("../secret.txt", "a/b.mp4", "a\\b.mp4", "movie.mp4.part", "movie.tmp", "x.meta.json", "", ".."):
            ok, _ = storage.is_safe_filename(bad)
            self.assertFalse(ok, f"Should reject unsafe filename: {bad!r}")
        ok, clean = storage.is_safe_filename("My Movie (1080p).mp4")
        self.assertTrue(ok)
        self.assertEqual(clean, "My Movie (1080p).mp4")

    def test_local_storage_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}):
                local = storage.LocalDiskStorage()
                target = os.path.join(tmp, "Sample (720p).mp4")
                with open(target, "wb") as f:
                    f.write(b"1234567890")
                self.assertTrue(local.exists("Sample (720p).mp4"))
                files = local.list_files()
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0]["name"], "Sample (720p).mp4")
                ok, code, _ = local.delete("Sample (720p).mp4")
                self.assertTrue(ok)
                self.assertEqual(code, 200)
                self.assertFalse(local.exists("Sample (720p).mp4"))

    def test_ephemeral_cloud_storage_is_honest(self):
        eph = storage.EphemeralCloudStorage()
        h = eph.health()
        self.assertFalse(h["persistent"])
        self.assertEqual(h["backend"], "ephemeral")
        ok, code, _ = eph.delete("movie.mp4")
        self.assertFalse(ok)
        self.assertEqual(code, 503)

    def test_job_lifecycle_create_status_cancel_retry(self):
        token = web._serialize_details(
            movie="Lifecycle Film",
            quality="720p",
            poster=None,
            bg_poster=None,
            details={"Movie": "Lifecycle Film"},
            final_link="https://example.com/fake-movie.mp4",
            qualities=["720p"],
        )
        block_ev = threading.Event()

        def _fake_download(self_dl, status_data, lock, cancel_event=None):
            with lock:
                status_data.update({"status": "downloading", "running": True, "percentage": 42.5, "movie_name": "Lifecycle Film"})
            block_ev.wait(timeout=3.0)
            with lock:
                if cancel_event and cancel_event.is_set():
                    status_data.update({"status": "cancelled", "running": False, "completed": False, "cancelled": True, "percentage": 0})
                else:
                    status_data.update({"status": "completed", "running": False, "completed": True, "percentage": 100})

        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(web.MediaValidationEngine, "validate", return_value=None),
            patch.object(web.MovieDownloader, "download", _fake_download),
        ):
            r_start = self.client.post("/start_download", json={"details_token": token})
            self.assertEqual(r_start.status_code, 200)
            jid = r_start.get_json()["job_id"]

            r_stat = self.client.get(f"/download_status?job_id={jid}")
            self.assertEqual(r_stat.status_code, 200)
            self.assertIn("display_status", r_stat.get_json())
            self.assertIn("started_at", r_stat.get_json())

            r_cancel = self.client.post("/cancel_download", json={"job_id": jid})
            self.assertEqual(r_cancel.status_code, 200)
            block_ev.set()

            # Wait briefly for worker thread cleanup
            for _ in range(30):
                st = self.client.get(f"/download_status?job_id={jid}").get_json()
                if not st.get("running"):
                    break
                threading.Event().wait(0.05)

            self.assertEqual(st["status"], "cancelled")
            self.assertFalse(st["completed"])

            r_retry = self.client.post("/retry_download", json={"job_id": jid})
            self.assertEqual(r_retry.status_code, 200)
            new_jid = r_retry.get_json()["job_id"]
            self.assertNotEqual(new_jid, jid)

    def test_api_health_components_and_status(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn(data["overall_status"], ("online", "degraded", "unavailable"))
        for comp in ("api", "search", "storage", "job_store"):
            self.assertIn(comp, data["components"])
            self.assertIn("status", data["components"][comp])
        self.assertIn("warnings", data)

    def test_api_suggestions_uses_real_cache_only(self):
        import time as _t
        import processing_unit

        with processing_unit._CACHE_LOCK:
            processing_unit._STAGE1_CACHE["cache-test-film"] = (
                _t.time() + 120,
                {
                    "year": 2025,
                    "link1": "/x/",
                    "poster": "https://image.tmdb.org/t/p/w500/example.jpg",
                    "bg_poster": None,
                    "fallback_poster": None,
                    "details": {"Movie": "Cache Test Film"},
                    "qualities": [{"t": "720p", "h": "/720/"}],
                },
            )
        try:
            r = self.client.get("/api/suggestions?q=Cache%20Test&live=0")
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            self.assertTrue(data["success"])
            titles = [item["title"] for item in data["suggestions"]]
            self.assertIn("Cache Test Film", titles)

            r_empty = self.client.get("/api/suggestions?q=zzzznonexistent9999&live=0")
            self.assertEqual(r_empty.status_code, 200)
            self.assertEqual(r_empty.get_json()["suggestions"], [])
        finally:
            with processing_unit._CACHE_LOCK:
                processing_unit._STAGE1_CACHE.pop("cache-test-film", None)

    def test_status_endpoint_job_store_fallback_and_403(self):
        jid = "c" * 32
        web._JOB_STORE.save_snapshot(
            jid,
            "different-user-id",
            {"job_id": jid, "status": "completed", "display_status": "Completed", "_owner_id": "different-user-id"},
            ttl=120,
        )
        r_403 = self.client.get(f"/status?job_id={jid}")
        self.assertEqual(r_403.status_code, 403)
        self.assertFalse(r_403.get_json()["success"])

        r_404 = self.client.get(f"/status?job_id={'d' * 32}")
        self.assertEqual(r_404.status_code, 404)
        self.assertEqual(r_404.get_json()["status"], "expired")

    def test_web_stream_chunk_structured_403_session_expired(self):
        r = self.client.get("/web_stream_chunk?t=invalid-token&probe=1")
        self.assertEqual(r.status_code, 403)
        data = r.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_code"], "session_expired")
        self.assertEqual(data["source"], "infojoy_auth")

    def test_duplicate_download_request_reuses_active_job(self):
        token = web._serialize_details(
            movie="Dedup Film",
            quality="1080p",
            poster=None,
            bg_poster=None,
            details={"Movie": "Dedup Film"},
            final_link="https://example.com/dedup-movie.mp4",
            qualities=["1080p"],
        )
        hold_ev = threading.Event()

        def _slow_dl(self_dl, status_data, lock, cancel_event=None):
            with lock:
                status_data.update({"status": "downloading", "running": True, "percentage": 10.0, "movie_name": "Dedup Film"})
            hold_ev.wait(timeout=2.0)
            with lock:
                status_data.update({"status": "cancelled", "running": False, "cancelled": True, "percentage": 0})

        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(web.MediaValidationEngine, "validate", return_value=None),
            patch.object(web.MovieDownloader, "download", _slow_dl),
        ):
            r1 = self.client.post("/start_download", json={"details_token": token})
            r2 = self.client.post("/start_download", json={"details_token": token})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r1.get_json()["job_id"], r2.get_json()["job_id"])
            hold_ev.set()

    def test_cancel_completed_returns_409_and_double_cancel_idempotent(self):
        token = web._serialize_details(
            movie="CancelEdge Film",
            quality="720p",
            poster=None,
            bg_poster=None,
            details={"Movie": "CancelEdge Film"},
            final_link="https://example.com/edge.mp4",
            qualities=["720p"],
        )
        done_ev = threading.Event()

        def _instant_complete(self_dl, status_data, lock, cancel_event=None):
            with lock:
                status_data.update({
                    "status": "completed",
                    "running": False,
                    "completed": True,
                    "cancelled": False,
                    "percentage": 100,
                    "file_basename": "CancelEdge Film (720p).mp4",
                })
            done_ev.set()

        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(web.MediaValidationEngine, "validate", return_value=None),
            patch.object(web.MovieDownloader, "download", _instant_complete),
        ):
            r_start = self.client.post("/start_download", json={"details_token": token})
            self.assertEqual(r_start.status_code, 200)
            jid = r_start.get_json()["job_id"]
            self.assertTrue(done_ev.wait(timeout=2.0))
            # Allow run_download wrapper to finish updating state
            for _ in range(20):
                if not self.client.get(f"/download_status?job_id={jid}").get_json().get("running"):
                    break
                threading.Event().wait(0.02)

            r_cancel_done = self.client.post("/cancel_download", json={"job_id": jid})
            self.assertEqual(r_cancel_done.status_code, 409)
            self.assertFalse(r_cancel_done.get_json()["success"])

        # Double-cancel on an already-cancelled in-memory job (within retention window) is idempotent (200)
        jid_c = "e" * 32
        now = time.time()
        with web._jobs_registry_lock:
            web._download_jobs[jid_c] = {
                "id": jid_c,
                "owner_id": "idem-owner",
                "lock": threading.Lock(),
                "status": {**web._default_download_status(jid_c), "status": "cancelled", "cancelled": True, "running": False},
                "cancel_event": threading.Event(),
                "downloader": None,
                "details_token": token,
                "movie_key": "canceledge::720p",
                "qualities": ["720p"],
                "created_at": now,
                "finished_at": now,
            }
        try:
            with self.client.session_transaction() as sess:
                sess["infojoy_uid"] = "idem-owner"
            r_double = self.client.post("/cancel_download", json={"job_id": jid_c})
            self.assertEqual(r_double.status_code, 200)
            self.assertTrue(r_double.get_json()["success"])
            self.assertTrue(r_double.get_json().get("already_cancelled"))
        finally:
            with web._jobs_registry_lock:
                web._download_jobs.pop(jid_c, None)

    def test_cancel_download_matrix_and_job_store_fallback(self):
        # Unknown job ID -> 404
        r_missing = self.client.post("/cancel_download", json={"job_id": "9" * 32})
        self.assertEqual(r_missing.status_code, 404)

        # Invalid job ID -> 400
        r_bad = self.client.post("/cancel_download", json={"job_id": "not-hex"})
        self.assertEqual(r_bad.status_code, 400)

        # In-memory finalizing job -> 409; cancelling job repeated cancel -> 200 already_cancelled; other owner -> 403
        now = time.time()
        jid_fin = "1" * 32
        jid_ing = "2" * 32
        with web._jobs_registry_lock:
            web._download_jobs[jid_fin] = {
                "id": jid_fin,
                "owner_id": "matrix-owner",
                "lock": threading.Lock(),
                "status": {**web._default_download_status(jid_fin), "status": "finalizing", "running": True},
                "cancel_event": threading.Event(),
                "downloader": None,
                "details_token": "",
                "movie_key": "fin::720p",
                "qualities": ["720p"],
                "created_at": now,
                "finished_at": None,
            }
            web._download_jobs[jid_ing] = {
                "id": jid_ing,
                "owner_id": "matrix-owner",
                "lock": threading.Lock(),
                "status": {**web._default_download_status(jid_ing), "status": "cancelling", "cancel_requested": True, "running": True},
                "cancel_event": threading.Event(),
                "downloader": None,
                "details_token": "",
                "movie_key": "ing::720p",
                "qualities": ["720p"],
                "created_at": now,
                "finished_at": None,
            }
        try:
            with self.client.session_transaction() as sess:
                sess["infojoy_uid"] = "matrix-owner"
            self.assertEqual(self.client.post("/cancel_download", json={"job_id": jid_fin}).status_code, 409)
            r_ing = self.client.post("/cancel_download", json={"job_id": jid_ing})
            self.assertEqual(r_ing.status_code, 200)
            self.assertTrue(r_ing.get_json().get("already_cancelled"))

            with self.client.session_transaction() as sess:
                sess["infojoy_uid"] = "other-matrix-user"
            self.assertEqual(self.client.post("/cancel_download", json={"job_id": jid_ing}).status_code, 403)
        finally:
            with web._jobs_registry_lock:
                web._download_jobs.pop(jid_fin, None)
                web._download_jobs.pop(jid_ing, None)

        # Shared JobStore fallback (only in _JOB_STORE, simulating Redis / multi-instance / post-eviction)
        jid_store_cancelled = "3" * 32
        jid_store_completed = "4" * 32
        jid_store_finalizing = "5" * 32
        jid_store_active = "6" * 32
        jid_store_other = "7" * 32
        web._JOB_STORE.save_snapshot(jid_store_cancelled, "store-owner", {"job_id": jid_store_cancelled, "status": "cancelled", "cancelled": True, "running": False, "_owner_id": "store-owner"}, ttl=120)
        web._JOB_STORE.save_snapshot(jid_store_completed, "store-owner", {"job_id": jid_store_completed, "status": "completed", "completed": True, "running": False, "_owner_id": "store-owner"}, ttl=120)
        web._JOB_STORE.save_snapshot(jid_store_finalizing, "store-owner", {"job_id": jid_store_finalizing, "status": "finalizing", "running": True, "_owner_id": "store-owner"}, ttl=120)
        web._JOB_STORE.save_snapshot(jid_store_active, "store-owner", {"job_id": jid_store_active, "status": "downloading", "running": True, "_owner_id": "store-owner"}, ttl=120)
        web._JOB_STORE.save_snapshot(jid_store_other, "someone-else", {"job_id": jid_store_other, "status": "downloading", "running": True, "_owner_id": "someone-else"}, ttl=120)

        with self.client.session_transaction() as sess:
            sess["infojoy_uid"] = "store-owner"

        r_sc = self.client.post("/cancel_download", json={"job_id": jid_store_cancelled})
        self.assertEqual(r_sc.status_code, 200)
        self.assertTrue(r_sc.get_json().get("already_cancelled"))

        self.assertEqual(self.client.post("/cancel_download", json={"job_id": jid_store_completed}).status_code, 409)
        self.assertEqual(self.client.post("/cancel_download", json={"job_id": jid_store_finalizing}).status_code, 409)

        r_sa = self.client.post("/cancel_download", json={"job_id": jid_store_active})
        self.assertEqual(r_sa.status_code, 200)
        self.assertTrue(web._JOB_STORE.is_cancel_requested(jid_store_active))

        self.assertEqual(self.client.post("/cancel_download", json={"job_id": jid_store_other}).status_code, 403)

    def test_delete_file_protects_other_owners_file(self):
        jid = "f" * 32
        fname = "ProtectedMovie (1080p).mp4"
        now = time.time()
        with web._jobs_registry_lock:
            web._download_jobs[jid] = {
                "id": jid,
                "owner_id": "real-owner-xyz",
                "lock": threading.Lock(),
                "status": {**web._default_download_status(jid), "status": "completed", "completed": True, "running": False, "file_basename": fname},
                "cancel_event": threading.Event(),
                "downloader": None,
                "details_token": "",
                "movie_key": "protected::1080p",
                "qualities": ["1080p"],
                "created_at": now,
                "finished_at": now,
            }
        try:
            with self.client.session_transaction() as sess:
                sess["infojoy_uid"] = "attacker-owner-abc"
            r = self.client.post("/delete_file", json={"filename": fname})
            self.assertEqual(r.status_code, 403)
            self.assertFalse(r.get_json()["success"])
        finally:
            with web._jobs_registry_lock:
                web._download_jobs.pop(jid, None)

    def test_proxy_chunk_cap_and_rate_limit_headroom(self):
        self.assertLessEqual(web.PROXY_MAX_CHUNK_BYTES, 4 * 1024 * 1024)
        self.assertGreaterEqual(web._RATE_LIMIT_PROXY, 480)
        token = web._serialize_details(
            movie="SSRF Film",
            quality="720p",
            poster=None,
            bg_poster=None,
            details={},
            final_link="http://127.0.0.1/internal.mp4",
            qualities=["720p"],
        )
        r_ssrf = self.client.get(f"/web_stream_chunk?t={token}&probe=1")
        self.assertEqual(r_ssrf.status_code, 403)
        self.assertEqual(r_ssrf.get_json()["error_code"], "ssrf_blocked")

        safe_token = web._serialize_details(
            movie="BadRange Film",
            quality="720p",
            poster=None,
            bg_poster=None,
            details={},
            final_link="https://example.com/movie.mp4",
            qualities=["720p"],
        )
        r_range = self.client.get(f"/web_stream_chunk?t={safe_token}")
        self.assertEqual(r_range.status_code, 400)


if __name__ == "__main__":
    unittest.main()
