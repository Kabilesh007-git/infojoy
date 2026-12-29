"""End-to-end integration tests for the five-stage pipeline + MovieDownloader."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import downloader as dl_mod
import security
from download_engine.errors import DownloadErrorCode
from download_engine.pipeline import PipelineManager
from download_engine.verification import verify_downloaded_file

_ALLOW = lambda url, resolve_dns=False: (True, None)
_VIDEO_BYTES = b"V" * 8192


class _PipelineServer(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        if self.path == "/media/video.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_VIDEO_BYTES)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        else:
            self.send_response(404); self.end_headers()

    def do_GET(self):
        routes = {
            "/stage1": (b'<html><title>Test Movie</title><a href="/stage2" rel="next">Quality</a></html>', "text/html"),
            "/stage2": (b'<html><title>Qualities</title><a href="/stage3">1080p Download</a></html>', "text/html"),
            "/stage3": (b'<html><title>Download</title><meta property="og:video" content="/media/video.mp4" /></html>', "text/html"),
            "/media/video.mp4": (_VIDEO_BYTES, "video/mp4"),
        }
        if self.path in routes:
            body, ctype = routes[self.path]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if ctype == "video/mp4":
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()


class TestPipelineIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _PipelineServer)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_full_five_stage_pipeline_and_movie_downloader(self):
        pm = PipelineManager(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        result = pm.run(f"{self.base}/stage1", preferred_quality="1080p")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.resolved_media_url, f"{self.base}/media/video.mp4")
        self.assertEqual(len(result.stages), 5)
        self.assertTrue(all(s["status"] == "completed" for s in result.stages))

        # Verify cache hit on repeat run
        cached = pm.run(f"{self.base}/stage1", preferred_quality="1080p")
        self.assertTrue(cached.from_cache)

        # Hand validated URL to real MovieDownloader and verify output file
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(dl_mod, "get_download_folder", return_value=tmp),
                patch.object(security, "validate_safe_url", return_value=(True, None)),
            ):
                target = SimpleNamespace(
                    details={"Movie": "PipelineMovie"},
                    movie_name="PipelineMovie",
                    quality="1080p",
                    f_link=result.resolved_media_url,
                )
                status = {}
                md = dl_mod.MovieDownloader(target, max_workers=2, owner_id="u1", job_id="p1")
                md.download(status, threading.Lock(), cancel_event=threading.Event())
                self.assertEqual(status.get("status"), "completed")
                vr = verify_downloaded_file(md.filepath, expected_size=len(_VIDEO_BYTES))
                self.assertTrue(vr.verified)

    def test_cancellation_stops_pipeline(self):
        ev = threading.Event()
        ev.set()
        pm = PipelineManager(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW, cache_ttl_seconds=0)
        result = pm.run(f"{self.base}/stage1", cancel_event=ev)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.error_code, DownloadErrorCode.DOWNLOAD_CANCELLED.value)


if __name__ == "__main__":
    unittest.main()
