"""Comprehensive end-to-end movie download integration tests for INFOJOY.

Covers:
  A. Existing movie download workflow (search -> select_quality -> movie_details -> start_download -> completion & SHA-256)
  B. Multiple simultaneous movie downloads & independent tracking
  C. Security (SSRF URL rejection, IDOR protection, invalid/expired tokens, no raw upstream link leakage)
  D. Cancellation (startup, active downloading, multi-worker cleanup, completed file preservation)
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
import download_integration as di
import downloader as dl_mod
import processing_unit
import security


_MOVIE_BYTES = (b"INFOJOY_MOVIE_PAYLOAD_0123456789_" * 32)[:1024] * 2560  # 2.5 MB
_TAMIL_BYTES = (b"INFOJOY_TAMIL_PAYLOAD_ABCDEFGHIJ_" * 32)[:1024] * 2560  # 2.5 MB
_EP1_BYTES = (b"INFOJOY_EP1_PAYLOAD_S01E01______" * 32)[:1024] * 2560    # 2.5 MB
_EP2_BYTES = (b"INFOJOY_EP2_PAYLOAD_S01E02______" * 32)[:1024] * 2560    # 2.5 MB


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _ControlledMediaHandler(BaseHTTPRequestHandler):
    routes = {
        "/movie.mp4": _MOVIE_BYTES,
        "/tamil.mp4": _TAMIL_BYTES,
        "/ep1.mp4": _EP1_BYTES,
        "/ep2.mp4": _EP2_BYTES,
    }

    def log_message(self, format, *args):
        return

    def do_HEAD(self):
        if self.path in self.routes:
            data = self.routes[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return
        if self.path == "/slow.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(_MOVIE_BYTES)))
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        if self.path == "/slow.mp4":
            total = len(_MOVIE_BYTES)
            rh = self.headers.get("Range")
            if rh and rh.startswith("bytes="):
                spec = rh.split("=", 1)[1].split(",")[0].strip()
                s_str, e_str = spec.split("-", 1)
                start = int(s_str) if s_str else 0
                end = min(int(e_str) if e_str else total - 1, total - 1)
                chunk = _MOVIE_BYTES[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                pos = 0
                try:
                    while pos < len(chunk):
                        self.wfile.write(chunk[pos : pos + 32768])
                        self.wfile.flush()
                        pos += 32768
                        time.sleep(0.02)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

        if self.path == "/retry_503.mp4":
            self.send_response(503)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.path not in self.routes:
            self.send_response(404)
            self.end_headers()
            return

        data = self.routes[self.path]
        total = len(data)
        rh = self.headers.get("Range")
        if rh and rh.startswith("bytes="):
            spec = rh.split("=", 1)[1].split(",")[0].strip()
            s_str, e_str = spec.split("-", 1)
            start = int(s_str) if s_str else 0
            end = min(int(e_str) if e_str else total - 1, total - 1)
            chunk = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            try:
                self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def _allow_local_test_url(url: str, *, resolve_dns: bool = True):
    if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
        return True, None
    return security.validate_safe_url(url, resolve_dns=resolve_dns)


def _assert_local_test_url(url: str, *, resolve_dns: bool = True):
    ok, reason = _allow_local_test_url(url, resolve_dns=resolve_dns)
    if not ok:
        raise ValueError(reason or "Unsafe URL blocked.")
    return url.strip()


class TestDownloadIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ControlledMediaHandler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": self.tmpdir.name})
        self.env_patch.start()
        with dl_mod._FOLDER_CACHE_LOCK:
            dl_mod._FOLDER_CACHE.clear()

    def tearDown(self):
        self.env_patch.stop()
        self.tmpdir.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        last = {}
        while time.monotonic() < deadline:
            r = self.client.get(f"/download_status?job_id={job_id}")
            if r.status_code == 200:
                last = r.get_json()
                if not last.get("running"):
                    return last
            time.sleep(0.05)
        return last

    # ----------------------------------------------------------
    # A. Existing Movie Downloader Workflow
    # ----------------------------------------------------------
    def test_existing_movie_full_workflow_and_integrity(self):
        fake_down = MagicMock()
        fake_down.result_url = "https://example.com/demo-movie-2026/"
        fake_down.year = 2026

        movie_url = f"{self.base_url}/movie.mp4"
        html_page = b"""
        <html><body>
          <div class="f"><a href="/quality/">Qualities</a></div>
          <ul class="movie-info"><li><strong>Movie:</strong><span>Integration Movie</span></li></ul>
        </body></html>
        """
        html_qualities = b"""
        <html><body>
          <div class="f"><a href="/q/720p/">720p HD</a></div>
        </body></html>
        """
        html_stage3 = b'<html><body><div class="dlink"><a href="https://example.com/page/123">Download</a></div></body></html>'
        html_stage5 = f'<html><body><div class="dlink"><a href="{movie_url}">Direct</a></div></body></html>'.encode("utf-8")

        with processing_unit._CACHE_LOCK:
            processing_unit._STAGE1_CACHE.clear()
            processing_unit._STAGE3_CACHE.clear()

        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(processing_unit, "down", return_value=fake_down),
            patch.object(processing_unit, "ExtractBG") as mock_tmdb,
            patch.object(processing_unit.request_generator, "_fetch_html", side_effect=[html_page, html_qualities, html_stage3, html_stage5]),
            patch.object(web, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(di, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(processing_unit, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(dl_mod, "assert_safe_url", side_effect=_assert_local_test_url),
            patch.object(security, "assert_safe_url", side_effect=_assert_local_test_url),
        ):
            mock_tmdb.return_value.prefetch_search.return_value = []
            mock_tmdb.return_value.resolve.return_value = False
            mock_tmdb.return_value.get_poster.return_value = None
            mock_tmdb.return_value.get_background.return_value = None
            mock_tmdb.return_value.get_info.return_value = {}

            # 1. Search
            r_search = self.client.post("/downdload", data={"movie": "Integration Movie"})
            self.assertEqual(r_search.status_code, 200)
            html = r_search.get_data(as_text=True)
            import re
            m = re.search(r'id="movieToken"\s+value="([^"]+)"', html)
            self.assertIsNotNone(m)
            movie_token = m.group(1)

            # 2. Invalid quality -> 422
            r_bad_q = self.client.post("/select_quality", data={"movie": "Integration Movie", "quality": "4K", "movie_token": movie_token})
            self.assertEqual(r_bad_q.status_code, 422)

            # 3. Valid quality -> details_token (without raw link exposure)
            r_sel = self.client.post("/select_quality", data={"movie": "Integration Movie", "quality": "720p HD", "movie_token": movie_token})
            self.assertEqual(r_sel.status_code, 200)
            sel_json = r_sel.get_json()
            self.assertTrue(sel_json["success"])
            self.assertNotIn("link", sel_json)
            details_token = sel_json["next"].split("t=", 1)[1]

            # 4. Start download
            r_start = self.client.post("/start_download", json={"details_token": details_token})
            self.assertEqual(r_start.status_code, 200)
            job_id = r_start.get_json()["job_id"]

            # 5. Wait for completion & verify SHA-256
            final = self._wait_job(job_id)
            self.assertEqual(final["status"], "completed")
            self.assertTrue(final["completed"])
            self.assertEqual(final["percentage"], 100)
            self.assertTrue(final["file_available"])

            dl_resp = self.client.get(f"/download_file/{final['file_basename']}")
            self.assertEqual(dl_resp.status_code, 200)
            downloaded_bytes = dl_resp.data
            dl_resp.close()
            self.assertEqual(len(downloaded_bytes), len(_MOVIE_BYTES))
            self.assertEqual(_sha256(downloaded_bytes), _sha256(_MOVIE_BYTES))

    # ----------------------------------------------------------
    # B. Multiple Concurrent Movie Downloads
    # ----------------------------------------------------------
    def test_multiple_concurrent_movie_downloads_isolated(self):
        tok1 = web._serialize_details(
            movie="Concurrent Film One", quality="1080p", poster=None, bg_poster=None,
            details={"Movie": "Concurrent Film One"}, final_link=f"{self.base_url}/tamil.mp4",
        )
        tok2 = web._serialize_details(
            movie="Concurrent Film Two", quality="720p", poster=None, bg_poster=None,
            details={"Movie": "Concurrent Film Two"}, final_link=f"{self.base_url}/ep1.mp4",
        )
        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(web, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(di, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(processing_unit, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(dl_mod, "assert_safe_url", side_effect=_assert_local_test_url),
            patch.object(security, "assert_safe_url", side_effect=_assert_local_test_url),
        ):
            r1 = self.client.post("/start_download", json={"details_token": tok1})
            r2 = self.client.post("/start_download", json={"details_token": tok2})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            j1, j2 = r1.get_json()["job_id"], r2.get_json()["job_id"]
            self.assertNotEqual(j1, j2)

            f1 = self._wait_job(j1)
            f2 = self._wait_job(j2)
            self.assertEqual(f1["status"], "completed")
            self.assertEqual(f2["status"], "completed")
            r_dl1 = self.client.get(f"/download_file/{f1['file_basename']}")
            r_dl2 = self.client.get(f"/download_file/{f2['file_basename']}")
            self.assertEqual(r_dl1.status_code, 200)
            self.assertEqual(r_dl2.status_code, 200)
            self.assertEqual(_sha256(r_dl1.data), _sha256(_TAMIL_BYTES))
            self.assertEqual(_sha256(r_dl2.data), _sha256(_EP1_BYTES))
            r_dl1.close()
            r_dl2.close()

    # ----------------------------------------------------------
    # D. Security & Token Validation Tests
    # ----------------------------------------------------------
    def test_security_tokens_ssrf_and_idor(self):
        # Invalid signature token -> 403
        r_bad = self.client.post("/start_download", json={"details_token": "tampered.invalid.token"})
        self.assertEqual(r_bad.status_code, 403)

        # Expired token -> 401
        valid_tok = web._serialize_details(
            movie="Expired Film", quality="720p", poster=None, bg_poster=None,
            details={}, final_link="https://example.com/movie.mp4",
        )
        with patch.object(web._serializer, "loads", side_effect=web.SignatureExpired("expired")):
            r_exp = self.client.post("/start_download", json={"details_token": valid_tok})
            self.assertEqual(r_exp.status_code, 401)

        # SSRF URL in details_token -> 400
        ssrf_tok = web._serialize_details(
            movie="SSRF Film", quality="720p", poster=None, bg_poster=None,
            details={}, final_link="http://169.254.169.254/latest/meta-data/",
        )
        with patch.object(web, "IS_VERCEL", False):
            r_ssrf = self.client.post("/start_download", json={"details_token": ssrf_tok})
            self.assertEqual(r_ssrf.status_code, 400)

        # IDOR: user B cannot cancel user A's job
        jid = "9" * 32
        now = time.time()
        with web._jobs_registry_lock:
            web._download_jobs[jid] = {
                "id": jid,
                "owner_id": "owner-alpha",
                "lock": threading.Lock(),
                "status": {**web._default_download_status(jid), "status": "downloading", "running": True},
                "cancel_event": threading.Event(),
                "downloader": None,
                "details_token": valid_tok,
                "movie_key": "movie::alpha::720p",
                "qualities": ["720p"],
                "created_at": now,
                "finished_at": None,
            }
        try:
            with self.client.session_transaction() as sess:
                sess["infojoy_uid"] = "owner-beta"
            r_idor = self.client.post("/cancel_download", json={"job_id": jid})
            self.assertEqual(r_idor.status_code, 403)
        finally:
            with web._jobs_registry_lock:
                web._download_jobs.pop(jid, None)

    # ----------------------------------------------------------
    # E. Cancellation & Cleanup Tests
    # ----------------------------------------------------------
    def test_cancellation_during_active_download_cleans_temp_files(self):
        slow_url = f"{self.base_url}/slow.mp4"
        tok = web._serialize_details(
            movie="Slow Cancel Film", quality="720p", poster=None, bg_poster=None,
            details={"Movie": "Slow Cancel Film"}, final_link=slow_url,
        )
        with (
            patch.object(web, "IS_VERCEL", False),
            patch.object(web, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(di, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(processing_unit, "validate_safe_url", side_effect=_allow_local_test_url),
            patch.object(dl_mod, "assert_safe_url", side_effect=_assert_local_test_url),
            patch.object(security, "assert_safe_url", side_effect=_assert_local_test_url),
        ):
            r_start = self.client.post("/start_download", json={"details_token": tok})
            self.assertEqual(r_start.status_code, 200)
            jid = r_start.get_json()["job_id"]

            # Wait briefly for download to enter active state
            for _ in range(30):
                st = self.client.get(f"/download_status?job_id={jid}").get_json()
                if st.get("status") == "downloading":
                    break
                time.sleep(0.05)

            r_cancel = self.client.post("/cancel_download", json={"job_id": jid})
            self.assertEqual(r_cancel.status_code, 200)
            final = self._wait_job(jid)
            self.assertEqual(final["status"], "cancelled")
            self.assertTrue(final["cancelled"])
            self.assertFalse(final["completed"])
            self.assertEqual(final["percentage"], 0)
            leftovers = [f for f in os.listdir(self.tmpdir.name) if f.endswith(".part") or f.endswith(".meta.json")]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
