"""Unit tests for Stage 1 — Source Page Reader."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_1 import SourcePageStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class _Stage1Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/source":
            body = b'<html><head><title>Sample Movie</title></head><body><a href="/quality" rel="next">Quality 1080p</a></body></html>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/malformed":
            body = b"<html><title>Broken<a href='/quality'>Next"
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/no-links":
            body = b"<html><head><title>Empty</title></head><body>No links</body></html>"
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/redirect-evil":
            self.send_response(302); self.send_header("Location", "http://evil.invalid/phish"); self.end_headers()
        else:
            self.send_response(404); self.end_headers()


class TestStage1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stage1Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_valid_source_page(self):
        stage = SourcePageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run(f"{self.base}/source")
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.page_title, "Sample Movie")
        self.assertEqual(res.next_resource, f"{self.base}/quality")

    def test_malformed_html_handled_gracefully(self):
        stage = SourcePageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run(f"{self.base}/malformed")
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.next_resource, f"{self.base}/quality")

    def test_missing_links_raises_stage1_failed(self):
        stage = SourcePageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/no-links")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.STAGE_1_FAILED)

    def test_redirect_to_untrusted_host_rejected(self):
        stage = SourcePageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/redirect-evil")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.REDIRECT_REJECTED)

    def test_404_raises_page_not_found(self):
        stage = SourcePageStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run(f"{self.base}/missing")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.PAGE_NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
