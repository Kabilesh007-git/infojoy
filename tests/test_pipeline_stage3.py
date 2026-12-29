"""Unit tests for Stage 3 — Download Information Page Reader."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_3 import DownloadPageStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class _Stage3Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/download-info":
            body = b'<html><head><title>Download Info</title><meta property="og:video" content="/ref/file/101" /></head></html>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/gone":
            self.send_response(410); self.end_headers()
        elif self.path == "/empty":
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"<html></html>")
        else:
            self.send_response(404); self.end_headers()


class TestStage3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stage3Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_extracts_og_video_reference(self):
        stage = DownloadPageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run(f"{self.base}/download-info")
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.next_resource, f"{self.base}/ref/file/101")

    def test_410_expired_resource(self):
        stage = DownloadPageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/gone")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.RESOURCE_EXPIRED)

    def test_missing_reference_raises_stage3_failed(self):
        stage = DownloadPageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/empty")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.STAGE_3_FAILED)


if __name__ == "__main__":
    unittest.main()
