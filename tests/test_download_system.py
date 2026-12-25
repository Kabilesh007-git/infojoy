"""Functional, route, storage, IDOR, and Vercel-compatibility tests for INFOJOY's download system."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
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


if __name__ == "__main__":
    unittest.main()
