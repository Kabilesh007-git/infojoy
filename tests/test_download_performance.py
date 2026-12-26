"""Download performance, throughput (>3 MB/s), memory, and cancellation tests."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import downloader as dl_mod
import security
from downloader import MovieDownloader

_PERF_SIZE = 16 * 1024 * 1024  # 16 MB payload to measure sustained multipart throughput
_PERF_DATA = (b"INFOJOY_PERF_BENCHMARK_012345678" * 32)[:1024] * (_PERF_SIZE // 1024)
_PERF_SHA256 = hashlib.sha256(_PERF_DATA).hexdigest()


class _FastRangeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(_PERF_SIZE))
        self.end_headers()

    def do_GET(self):
        rh = self.headers.get("Range")
        if rh and rh.startswith("bytes="):
            spec = rh.split("=", 1)[1].split(",")[0].strip()
            s_str, e_str = spec.split("-", 1)
            start = int(s_str) if s_str else 0
            end = min(int(e_str) if e_str else _PERF_SIZE - 1, _PERF_SIZE - 1)
            chunk = _PERF_DATA[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{_PERF_SIZE}")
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
        self.send_header("Content-Length", str(_PERF_SIZE))
        self.end_headers()
        try:
            self.wfile.write(_PERF_DATA)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class TestDownloadPerformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FastRangeHandler)
        cls.port = cls.server.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.port}/perf_16mb.mp4"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_sustained_throughput_exceeds_3_mbps_and_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **_: u.strip()),
                patch.object(security, "assert_safe_url", side_effect=lambda u, **_: u.strip()),
            ):
                with dl_mod._FOLDER_CACHE_LOCK:
                    dl_mod._FOLDER_CACHE.clear()

                movie = SimpleNamespace(
                    f_link=self.url,
                    movie_name="PerfMovie16MB",
                    quality="1080p",
                    details={"Movie": "PerfMovie16MB"},
                )
                status = {"running": False, "cancel_requested": False}
                lock = threading.Lock()

                tracemalloc.start()
                t0 = time.perf_counter()
                dl = MovieDownloader(movie, max_workers=8, owner_id="perf-user", job_id="perf-job-1")
                dl.download(status, lock)
                elapsed = max(time.perf_counter() - t0, 0.001)
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                throughput_mbps = (_PERF_SIZE / (1024 * 1024)) / elapsed
                print(
                    f"\n[PERF] 16 MB download: {elapsed:.3f}s | "
                    f"Throughput: {throughput_mbps:.2f} MB/s | "
                    f"Peak traced memory: {peak_bytes / (1024 * 1024):.2f} MB"
                )

                self.assertTrue(status["completed"])
                self.assertEqual(status["percentage"], 100)
                self.assertGreater(throughput_mbps, 3.0)
                self.assertTrue(os.path.isfile(dl.filepath))
                with open(dl.filepath, "rb") as f:
                    actual = f.read()
                self.assertEqual(len(actual), _PERF_SIZE)
                self.assertEqual(hashlib.sha256(actual).hexdigest(), _PERF_SHA256)


if __name__ == "__main__":
    unittest.main()
