"""Download engine & parallel job isolation tests using a local mock HTTP server."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import downloader as dl_mod
from downloader import MovieDownloader


_PAYLOAD_SIZE = 3 * 1024 * 1024  # 3 MB (triggers multipart range download)
_PAYLOAD = (b"INFOJOY_TEST_BLOCK_" * 64)[:1024] * (_PAYLOAD_SIZE // 1024)


class _MockMediaHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_bytes(self, data: bytes, range_header: str | None, content_type: str = "video/mp4", content_length_override=None):
        total = len(data)
        if range_header and range_header.startswith("bytes="):
            spec = range_header.split("=", 1)[1].split(",")[0].strip()
            start_s, end_s = spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            end = min(end, total - 1)
            chunk = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(chunk) if content_length_override is None else content_length_override))
            self.end_headers()
            try:
                self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total if content_length_override is None else content_length_override))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        if self.path == "/missing":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(_PAYLOAD)))
        self.end_headers()

    def do_GET(self):
        if self.path == "/missing":
            self.send_response(404)
            self.end_headers()
            return
        if self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            self.end_headers()
            pos = 0
            try:
                while pos < len(_PAYLOAD):
                    self.wfile.write(_PAYLOAD[pos : pos + 32768])
                    self.wfile.flush()
                    pos += 32768
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return
        if self.path == "/bad_length":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            self.end_headers()
            try:
                self.wfile.write(_PAYLOAD[:1024])
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path == "/retry_503":
            self.send_response(503)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/slow_range":
            rh = self.headers.get("Range")
            total = len(_PAYLOAD)
            if rh and rh.startswith("bytes="):
                spec = rh.split("=", 1)[1].split(",")[0].strip()
                s, e = spec.split("-", 1)
                start = int(s) if s else 0
                end = min(int(e) if e else total - 1, total - 1)
                chunk = _PAYLOAD[start : end + 1]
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
                        time.sleep(0.04)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return
        if self.path == "/ignore_range":
            # Lies about Range on HEAD, then returns 200 OK on Range GETs
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            self.end_headers()
            try:
                self.wfile.write(_PAYLOAD)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        self._send_bytes(_PAYLOAD, self.headers.get("Range"))


def _make_movie_data(name: str, quality: str, url: str):
    return SimpleNamespace(
        movie_name=name,
        quality=quality,
        f_link=url,
        details={"Movie": name},
    )


def _direct_session_request(sess, method, u, headers_factory=None, cancel_check=None, **kw):
    sess.trust_env = False
    return sess.request(
        method,
        u,
        headers=(headers_factory(u) if headers_factory else None),
        **kw,
    )


class TestDownloader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockMediaHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _run_dl(self, tmp_dir: str, name: str, quality: str, path: str, owner: str = "u1"):
        url = f"http://127.0.0.1:{self.port}{path}"
        status = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
        lock = threading.Lock()
        cancel_event = threading.Event()
        with (
            patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp_dir}),
            patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
            patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
        ):
            dl = MovieDownloader(_make_movie_data(name, quality, url), max_workers=4, owner_id=owner, job_id=f"job-{name}")
            dl.download(status, lock, cancel_event=cancel_event)
        return dl, status

    def test_successful_multipart_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl, status = self._run_dl(tmp, "Good Movie", "1080p", "/video.mp4")
            self.assertEqual(status["status"], "completed")
            self.assertTrue(status["completed"])
            self.assertEqual(status["percentage"], 100)
            self.assertTrue(os.path.isfile(dl.filepath))
            self.assertEqual(os.path.getsize(dl.filepath), len(_PAYLOAD))
            self.assertFalse(os.path.exists(dl.temp_filepath))

    def test_invalid_ssrf_url_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}):
                dl = MovieDownloader(_make_movie_data("Bad", "720p", "http://127.0.0.1/secret"), owner_id="u1")
                status = {"cancel_requested": False}
                lock = threading.Lock()
                with self.assertRaises(ValueError):
                    dl.download(status, lock)
                self.assertEqual(status["status"], "error")
                self.assertFalse(status["completed"])

    def test_failed_404_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(Exception):
                self._run_dl(tmp, "Missing", "720p", "/missing")
            part_files = [f for f in os.listdir(tmp) if f.endswith(".part")]
            self.assertEqual(part_files, [])

    def test_incomplete_content_length_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(Exception):
                self._run_dl(tmp, "Short", "720p", "/bad_length")
            part_files = [f for f in os.listdir(tmp) if f.endswith(".part")]
            self.assertEqual(part_files, [])

    def test_cancellation_never_reports_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = f"http://127.0.0.1:{self.port}/slow"
            status = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
            lock = threading.Lock()
            cancel_event = threading.Event()
            done = threading.Event()

            def _worker():
                with (
                    patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                    patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
                    patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
                ):
                    dl = MovieDownloader(_make_movie_data("Slow Movie", "720p", url), max_workers=2, owner_id="u1")
                    dl.download(status, lock, cancel_event=cancel_event)
                done.set()

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            time.sleep(0.15)
            cancel_event.set()
            with lock:
                status["cancel_requested"] = True
            done.wait(timeout=5.0)

            self.assertEqual(status["status"], "cancelled")
            self.assertTrue(status["cancelled"])
            self.assertFalse(status["completed"])
            self.assertNotEqual(status["percentage"], 100)

    def _run_parallel_jobs(self, count: int):
        with tempfile.TemporaryDirectory() as tmp:
            url = f"http://127.0.0.1:{self.port}/video.mp4"
            statuses = {}
            filepaths = {}
            errors = []

            def _job(idx: int):
                st = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
                lock = threading.Lock()
                ev = threading.Event()
                try:
                    dl = MovieDownloader(_make_movie_data("Same Title", "720p", url), max_workers=2, owner_id=f"user-{idx}", job_id=f"job-{idx}")
                    dl.download(st, lock, cancel_event=ev)
                    statuses[idx] = st
                    filepaths[idx] = dl.filepath
                except Exception as exc:
                    errors.append(exc)

            with (
                patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
                patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
            ):
                threads = [threading.Thread(target=_job, args=(i,), daemon=True) for i in range(count)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20.0)

            self.assertEqual(errors, [], f"Parallel errors: {errors}")
            self.assertEqual(len(statuses), count)
            for st in statuses.values():
                self.assertEqual(st["status"], "completed")
                self.assertEqual(st["percentage"], 100)
            # Every concurrent job must produce its own distinct non-overwritten file
            self.assertEqual(len(set(filepaths.values())), count)

    def test_parallel_2_jobs(self):
        self._run_parallel_jobs(2)

    def test_parallel_5_jobs(self):
        self._run_parallel_jobs(5)

    def test_parallel_10_jobs(self):
        self._run_parallel_jobs(10)

    def test_parallel_20_jobs(self):
        self._run_parallel_jobs(20)

    def test_multipart_cancellation_cleans_temp_and_meta_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = f"http://127.0.0.1:{self.port}/slow_range"
            status = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
            lock = threading.Lock()
            cancel_event = threading.Event()
            done = threading.Event()
            holder = {}

            def _worker():
                with (
                    patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                    patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
                    patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
                ):
                    dl = MovieDownloader(_make_movie_data("MultiCancel", "1080p", url), max_workers=4, owner_id="mc-u1")
                    holder["dl"] = dl
                    dl.download(status, lock, cancel_event=cancel_event)
                done.set()

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            for _ in range(50):
                with lock:
                    if status.get("status") == "downloading":
                        break
                time.sleep(0.02)
            cancel_event.set()
            with lock:
                status["cancel_requested"] = True
            if "dl" in holder:
                holder["dl"].cancel()
            self.assertTrue(done.wait(timeout=5.0))
            self.assertEqual(status["status"], "cancelled")
            self.assertFalse(status["completed"])
            self.assertEqual(status["percentage"], 0)
            self.assertEqual(status["speed"], 0)
            leftovers = [f for f in os.listdir(tmp) if f.endswith((".part", ".meta.json", ".tmp"))]
            self.assertEqual(leftovers, [])
            mp4s = [f for f in os.listdir(tmp) if f.endswith(".mp4")]
            self.assertEqual(mp4s, [])

    def test_cancel_during_retry_backoff_is_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = f"http://127.0.0.1:{self.port}/retry_503"
            status = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
            lock = threading.Lock()
            cancel_event = threading.Event()
            done = threading.Event()

            def _worker():
                with (
                    patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                    patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
                    patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
                ):
                    dl = MovieDownloader(_make_movie_data("RetryCancel", "720p", url), max_workers=2, owner_id="rc-u1")
                    try:
                        dl.download(status, lock, cancel_event=cancel_event)
                    except Exception:
                        pass
                done.set()

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            time.sleep(0.15)
            t0 = time.perf_counter()
            cancel_event.set()
            with lock:
                status["cancel_requested"] = True
            self.assertTrue(done.wait(timeout=2.0))
            self.assertLess(time.perf_counter() - t0, 1.5)
            self.assertEqual(status["status"], "cancelled")

    def test_cancel_does_not_delete_completed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl_a, status_a = self._run_dl(tmp, "Keep Completed", "1080p", "/video.mp4", owner="owner-a")
            self.assertEqual(status_a["status"], "completed")
            self.assertTrue(os.path.isfile(dl_a.filepath))

            url = f"http://127.0.0.1:{self.port}/slow_range"
            status_b = {"status": "idle", "running": False, "completed": False, "cancelled": False, "cancel_requested": False}
            lock_b = threading.Lock()
            ev_b = threading.Event()
            done_b = threading.Event()
            holder = {}

            def _worker_b():
                with (
                    patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                    patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u),
                    patch.object(dl_mod, "safe_session_request", side_effect=_direct_session_request),
                ):
                    dl_b = MovieDownloader(_make_movie_data("Keep Completed", "1080p", url), max_workers=2, owner_id="owner-b")
                    holder["dl"] = dl_b
                    dl_b.download(status_b, lock_b, cancel_event=ev_b)
                done_b.set()

            t = threading.Thread(target=_worker_b, daemon=True)
            t.start()
            time.sleep(0.15)
            ev_b.set()
            with lock_b:
                status_b["cancel_requested"] = True
            if "dl" in holder:
                holder["dl"].cancel()
            self.assertTrue(done_b.wait(timeout=5.0))
            self.assertEqual(status_b["status"], "cancelled")
            # Owner A's completed file MUST remain intact with exact size
            self.assertTrue(os.path.isfile(dl_a.filepath))
            self.assertEqual(os.path.getsize(dl_a.filepath), len(_PAYLOAD))


if __name__ == "__main__":
    unittest.main()
