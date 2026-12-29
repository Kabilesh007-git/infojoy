"""Unit tests for Stage 2 — Quality Page Reader."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_2 import QualityPageStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class _Stage2Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/quality":
            body = b'<html><head><title>Quality</title></head><body><a href="/dl-720">720p Download</a><a href="/dl-1080">1080p Download</a></body></html>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/empty":
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"<html></html>")
        else:
            self.send_response(404); self.end_headers()


class TestStage2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stage2Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_selects_preferred_quality(self):
        stage = QualityPageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run(f"{self.base}/quality", context={"preferred_quality": "1080p"})
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.next_resource, f"{self.base}/dl-1080")
        self.assertIn("1080p", res.metadata["qualities"])
        self.assertIn("720p", res.metadata["qualities"])

    def test_empty_quality_page_fails(self):
        stage = QualityPageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/empty")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.STAGE_2_FAILED)


if __name__ == "__main__":
    unittest.main()
