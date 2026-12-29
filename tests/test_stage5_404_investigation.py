"""Local mock HTTP server tests for Stage 5 404 classification & URL preservation."""

from __future__ import annotations

import re
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

try:
    import bs4  # noqa: F401
except ImportError:
    class _FakeTag:
        def __init__(self, href: str) -> None:
            self._href = href

        def get(self, key: str, default=None):
            return self._href if key == "href" else default

    class _FakeSoup:
        def __init__(self, markup, *_args, **_kwargs) -> None:
            text = markup.decode("utf-8", errors="ignore") if isinstance(markup, bytes) else str(markup)
            self._text = text

        def select_one(self, selector: str):
            cls_name = "dlink" if "dlink" in selector else "download"
            m = re.search(
                rf'<div[^>]*class=["\'][^"\']*\b{cls_name}\b[^"\']*["\'][^>]*>.*?<a[^>]*href=["\']([^"\']+)["\']',
                self._text,
                re.IGNORECASE | re.DOTALL,
            )
            return _FakeTag(m.group(1)) if m else None

    fake_bs4 = types.ModuleType("bs4")
    fake_bs4.BeautifulSoup = _FakeSoup
    sys.modules["bs4"] = fake_bs4
    _CLEANUP_BS4 = True
else:
    _CLEANUP_BS4 = False

try:
    import aiohttp  # noqa: F401
except ImportError:
    fake_dow = types.ModuleType("dow_process")
    fake_dow.down = lambda *a, **kw: None
    sys.modules["dow_process"] = fake_dow
    _CLEANUP_DOW = True
else:
    _CLEANUP_DOW = False

import processing_unit as pu

if _CLEANUP_BS4:
    sys.modules.pop("bs4", None)
if _CLEANUP_DOW:
    sys.modules.pop("dow_process", None)


class _Stage5MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/open/page/104036":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
        elif self.path == "/open/page/410":
            self.send_response(410)
            self.end_headers()
            self.wfile.write(b"Gone")
        elif self.path == "/open/page/expired-body":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>This download link expired.</body></html>")
        elif self.path == "/open/page/missing-dom":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body><p>No download button here</p></body></html>")
        elif self.path == "/open/page/104037":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b'<html><body><div class="dlink"><a href="https://cdn.example.com/movie.mp4">Download</a></div></body></html>')
        else:
            self.send_response(404)
            self.end_headers()


class TestStage5ErrorClassification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stage5MockHandler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_upstream_404_preserves_url_and_reports_origin(self):
        rg = pu.request_generator("Test Movie", "1080p")
        target_url = f"{self.base}/open/page/104036"
        with patch.object(pu, "validate_safe_url", return_value=(True, None)):
            ok = rg.stage5(target_url)
        self.assertFalse(ok)
        self.assertIsNotNone(rg.last_error)
        self.assertEqual(rg.last_error["error_code"], "UPSTREAM_PAGE_NOT_FOUND")
        self.assertEqual(rg.last_error["origin"], "upstream")
        self.assertEqual(rg.last_error["status_code"], 404)
        self.assertEqual(rg.last_error["url"], target_url)

    def test_upstream_410_reports_expired(self):
        rg = pu.request_generator("Test Movie", "1080p")
        with patch.object(pu, "validate_safe_url", return_value=(True, None)):
            ok = rg.stage5(f"{self.base}/open/page/410")
        self.assertFalse(ok)
        self.assertEqual(rg.last_error["error_code"], "RESOURCE_EXPIRED")
        self.assertEqual(rg.last_error["origin"], "upstream")
        self.assertEqual(rg.last_error["status_code"], 410)

    def test_expired_html_body_reports_expired(self):
        rg = pu.request_generator("Test Movie", "1080p")
        with patch.object(pu, "validate_safe_url", return_value=(True, None)):
            ok = rg.stage5(f"{self.base}/open/page/expired-body")
        self.assertFalse(ok)
        self.assertEqual(rg.last_error["error_code"], "RESOURCE_EXPIRED")
        self.assertEqual(rg.last_error["origin"], "upstream")

    def test_missing_dom_selector_reports_application_error(self):
        rg = pu.request_generator("Test Movie", "1080p")
        with patch.object(pu, "validate_safe_url", return_value=(True, None)):
            ok = rg.stage5(f"{self.base}/open/page/missing-dom")
        self.assertFalse(ok)
        self.assertEqual(rg.last_error["error_code"], "MISSING_STAGE_ELEMENT")
        self.assertEqual(rg.last_error["origin"], "application")

    def test_ssrf_blocked_without_mock(self):
        rg = pu.request_generator("Test Movie", "1080p")
        ok = rg.stage5(f"{self.base}/open/page/104036")
        self.assertFalse(ok)
        self.assertEqual(rg.last_error["error_code"], "SSRF_BLOCKED")
        self.assertEqual(rg.last_error["origin"], "security")

    def test_valid_stage5_succeeds_and_clears_error(self):
        rg = pu.request_generator("Test Movie", "1080p")
        with patch.object(pu, "validate_safe_url", return_value=(True, None)):
            ok = rg.stage5(f"{self.base}/open/page/104037")
        self.assertTrue(ok)
        self.assertEqual(rg.f_link, "https://cdn.example.com/movie.mp4")
        self.assertIsNone(rg.last_error)


if __name__ == "__main__":
    unittest.main()
