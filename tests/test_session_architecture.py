"""Comprehensive tests for INFOJOY's independent download session architecture."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("INFOJOY_DB_PATH", "/tmp/infojoy_sess_test.db")

from api import index as web
from download_engine.sessions import (
    SessionStorageLayout,
    can_transition_session,
    generate_download_id,
    is_valid_download_id,
    validate_session_transition,
)
import downloader as dl_mod
import security


class _RangeTestHandler(BaseHTTPRequestHandler):
    PAYLOAD = b"INFOJOY_SESSION_TEST_DATA_" * 4096

    def log_message(self, *args):
        return

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(self.PAYLOAD)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(self.PAYLOAD) * 10))
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(self.PAYLOAD[:4096])
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                return
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(self.PAYLOAD)))
        self.end_headers()
        self.wfile.write(self.PAYLOAD)


class TestSessionLifecycleAndSecurity(unittest.TestCase):
    def test_download_id_format_and_entropy(self):
        ids = {generate_download_id() for _ in range(100)}
        self.assertEqual(len(ids), 100)
        for did in ids:
            self.assertTrue(is_valid_download_id(did))
        self.assertFalse(is_valid_download_id("../etc/passwd"))
        self.assertFalse(is_valid_download_id("short"))

    def test_state_transition_guards(self):
        self.assertTrue(can_transition_session("created", "queued"))
        self.assertTrue(can_transition_session("running", "completed"))
        self.assertFalse(can_transition_session("completed", "running"))
        self.assertFalse(can_transition_session("cancelled", "completed"))
        self.assertFalse(can_transition_session("failed", "running"))
        with self.assertRaises(ValueError):
            validate_session_transition("completed", "running")

    def test_storage_layout_traversal_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = SessionStorageLayout(tmp)
            did = generate_download_id()
            sdir = layout.session_dir(did)
            self.assertTrue(os.path.isdir(sdir))
            self.assertTrue(sdir.startswith(os.path.realpath(tmp)))
            with self.assertRaises(ValueError):
                layout.session_dir("../escape")
            with self.assertRaises(ValueError):
                layout.session_file_path(did, "../../secret.txt")

    def test_unknown_session_returns_404(self):
        client = web.app.test_client()
        self.assertEqual(client.get("/0123456789abcdef").status_code, 404)
        self.assertEqual(client.get("/api/download/0123456789abcdef/status").status_code, 404)
        self.assertEqual(client.get("/not-a-session-id").status_code, 404)


class TestIndependentMultiUserSessions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeTestHandler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _token(self, path: str, title: str, quality: str = "1080p") -> str:
        return web._serialize_details(
            movie=title,
            quality=quality,
            poster=None,
            bg_poster=None,
            details={"Movie": title},
            final_link=f"{self.base_url}{path}",
        )

    def test_two_users_same_filename_isolated_sessions_and_ownership(self):
        user_a = web.app.test_client()
        user_b = web.app.test_client()
        tok_a = self._token("/movie_a.mp4", "Same Movie Title")
        tok_b = self._token("/movie_b.mp4", "Same Movie Title")

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(web, "validate_safe_url", return_value=(True, "")), \
             patch("download_integration.validate_safe_url", return_value=(True, "")), \
             patch("download_engine.media_validator.validate_safe_url", return_value=(True, "")), \
             patch("processing_unit.validate_safe_url", return_value=(True, "")), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):

            ra = user_a.post("/api/download/create", json={"details_token": tok_a})
            rb = user_b.post("/api/download/create", json={"details_token": tok_b})
            self.assertEqual(ra.status_code, 200)
            self.assertEqual(rb.status_code, 200)

            did_a = ra.get_json()["download_id"]
            did_b = rb.get_json()["download_id"]
            self.assertTrue(is_valid_download_id(did_a))
            self.assertTrue(is_valid_download_id(did_b))
            self.assertNotEqual(did_a, did_b)

            # Wait for both to complete
            for client, did in ((user_a, did_a), (user_b, did_b)):
                for _ in range(80):
                    st = client.get(f"/api/download/{did}/status").get_json()["session"]
                    if st["status"] == "completed":
                        break
                    time.sleep(0.03)
                self.assertEqual(st["status"], "completed")

            # Cross-user authorization checks (User A cannot access User B's session)
            self.assertEqual(user_a.get(f"/{did_b}").status_code, 403)
            self.assertEqual(user_a.get(f"/api/download/{did_b}/status").status_code, 403)
            self.assertEqual(user_a.get(f"/api/download/{did_b}/metadata").status_code, 403)
            self.assertEqual(user_a.get(f"/api/download/{did_b}/file").status_code, 403)
            self.assertEqual(user_a.post(f"/api/download/{did_b}/cancel", json={}).status_code, 403)

            # Owner can open session URL (simulating browser refresh), metadata, file, and history
            page_a = user_a.get(f"/{did_a}")
            self.assertEqual(page_a.status_code, 200)
            self.assertIn(did_a.encode(), page_a.data)

            meta_a = user_a.get(f"/api/download/{did_a}/metadata").get_json()["metadata"]
            self.assertEqual(meta_a["movie_name"], "Same Movie Title")
            self.assertNotIn("f_link", meta_a)
            self.assertNotIn(self.base_url, str(meta_a))

            file_a = user_a.get(f"/api/download/{did_a}/file")
            self.assertEqual(file_a.status_code, 200)
            self.assertEqual(file_a.data, _RangeTestHandler.PAYLOAD)
            file_a.close()

            hist_a = user_a.get("/api/download/history").get_json()["sessions"]
            hist_b = user_b.get("/api/download/history").get_json()["sessions"]
            self.assertTrue(any(s["download_id"] == did_a for s in hist_a))
            self.assertFalse(any(s["download_id"] == did_b for s in hist_a))
            self.assertTrue(any(s["download_id"] == did_b for s in hist_b))

            # Independent session directory files exist
            sdir_a = os.path.join(tmpdir, "sessions", did_a)
            self.assertTrue(os.path.isfile(os.path.join(sdir_a, "session.json")))
            self.assertTrue(os.path.isfile(os.path.join(sdir_a, "metadata.json")))
            self.assertTrue(os.path.isfile(os.path.join(sdir_a, "progress.json")))

    def test_session_independent_cancellation(self):
        client = web.app.test_client()
        tok = self._token("/slow_stream.mp4", "Slow Session")

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(web, "validate_safe_url", return_value=(True, "")), \
             patch("download_integration.validate_safe_url", return_value=(True, "")), \
             patch("download_engine.media_validator.validate_safe_url", return_value=(True, "")), \
             patch("processing_unit.validate_safe_url", return_value=(True, "")), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):

            r = client.post("/api/download/create", json={"details_token": tok})
            did = r.get_json()["download_id"]

            for _ in range(40):
                st = client.get(f"/api/download/{did}/status").get_json()["session"]
                if st["status"] in ("preparing", "running"):
                    break
                time.sleep(0.02)

            rc = client.post(f"/api/download/{did}/cancel", json={})
            self.assertEqual(rc.status_code, 200)

            final_st = None
            for _ in range(60):
                final_st = client.get(f"/api/download/{did}/status").get_json()["session"]
                if final_st["status"] == "cancelled":
                    break
                time.sleep(0.02)
            self.assertEqual(final_st["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
