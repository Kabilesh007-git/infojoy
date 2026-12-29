"""Unit tests for Stage 5 — Authorized Media Validation."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_5 import MediaValidationStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class _Stage5Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        if self.path == "/media.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "2048")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        elif self.path == "/fake-video.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
        else:
            self.send_response(404); self.end_headers()


class TestStage5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stage5Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_valid_mp4_passes(self):
        stage = MediaValidationStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run(f"{self.base}/media.mp4")
        self.assertEqual(res.status, "completed")
        self.assertTrue(res.metadata["supports_range"])
        self.assertEqual(res.metadata["content_length"], 2048)

    def test_html_disguised_as_video_rejected(self):
        stage = MediaValidationStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/fake-video.mp4")
        self.assertIn(
            ctx.exception.code,
            (DownloadErrorCode.UNSUPPORTED_CONTENT_TYPE, DownloadErrorCode.INVALID_CONTENT_TYPE),
        )


if __name__ == "__main__":
    unittest.main()
