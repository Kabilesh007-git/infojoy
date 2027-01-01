"""Comprehensive tests for the INFOJOY debugging and console logging system."""

from __future__ import annotations

import io
import logging
import os
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import requests

from download_engine.errors import DownloadEngineError
from download_engine.manager import DownloadManager
from download_engine.media_validator import MediaValidationEngine
from download_engine.pipeline.pipeline_manager import PipelineManager
from download_engine.pipeline.stage_5 import ProviderAdapter
from download_engine.states import DownloadState
from logging_utils import (
    InfojoyFormatter,
    configure_logging,
    log_error,
    log_function,
    redact_dict,
    redact_sensitive,
    sanitize_url_for_log,
)
from security import safe_session_request

_ALLOW = lambda url, resolve_dns=False: (True, None)

_FORMAT_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \[[A-Z]+\] \[[A-Z0-9_]+\] \[[A-Z0-9_ ]+\] .+")


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class _LoggingTestHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        path = self.path.split("?", 1)[0]
        if path == "/media/movie.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "1024")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/stage1":
            body = b'<html><head><title>LogTestMovie</title></head><body><a href="/stage2" rel="next">Quality</a></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/stage2":
            body = b'<html><head><title>Qualities</title></head><body><a href="/redirect-s3" rel="download">1080p</a></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/redirect-s3":
            self.send_response(302)
            self.send_header("Location", "/stage3")
            self.end_headers()
        elif path == "/stage3":
            body = b'<html><head><title>Download Info</title></head><body><a href="/open/file/ref999" rel="resource">Ref</a></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/media/movie.mp4":
            payload = b"M" * 1024
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()


class TestLoggingSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoggingTestHandler)
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _attach_capture(self) -> _CaptureHandler:
        root = configure_logging(force=True)
        root.setLevel(logging.DEBUG)
        cap = _CaptureHandler()
        cap.setFormatter(InfojoyFormatter())
        cap.setLevel(logging.DEBUG)
        root.addHandler(cap)
        return cap

    def test_format_and_redaction(self):
        raw = "https://user:secretpass@cdn.example.com/v.mp4?token=abc123&sig=xyz&q=720p"
        red = redact_sensitive(raw)
        self.assertNotIn("secretpass", red)
        self.assertNotIn("abc123", red)
        self.assertNotIn("xyz", red)
        self.assertIn("q=720p", red)

        d = redact_dict({"password": "p1", "token": "t1", "movie": "Inception"})
        self.assertEqual(d["password"], "[REDACTED]")
        self.assertEqual(d["token"], "[REDACTED]")
        self.assertEqual(d["movie"], "Inception")

        with patch.dict(os.environ, {"INFOJOY_ENV": "production"}):
            prod_url = sanitize_url_for_log("https://cdn.private.example/secret/path/file.mp4?sig=123", is_private_download=True)
            self.assertEqual(prod_url, "https://cdn.private.example/[REDACTED_PRIVATE_URL]")

    def test_env_configuration(self):
        with patch.dict(os.environ, {"INFOJOY_LOG_LEVEL": "ERROR", "INFOJOY_LOG_ENABLED": "true"}):
            root = configure_logging(force=True)
            self.assertEqual(root.level, logging.ERROR)

        with patch.dict(os.environ, {"INFOJOY_LOG_ENABLED": "false"}):
            root = configure_logging(force=True)
            self.assertGreater(root.level, logging.CRITICAL)

    def test_pipeline_stages_http_and_redirects_logged(self):
        cap = self._attach_capture()
        adapter = ProviderAdapter(
            name="test_cdn",
            stage5_url_template=f"{self.base}/media/movie.mp4?ref={{reference_id}}",
            allowed_hosts={"127.0.0.1"},
        )
        # Note: stage5 template omits {reference_id} in path to hit /media/movie.mp4; query param is fine
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
        )
        res = pm.run(f"{self.base}/stage1", preferred_quality="1080p", use_cache=False)
        self.assertEqual(res.status, "completed")

        joined = "\n".join(cap.lines)
        for line in cap.lines:
            first_line = line.splitlines()[0]
            if "\n" in line and first_line.rstrip().endswith("]"):
                # Multiline status block where message starts with '\n'
                self.assertRegex(first_line + " status", _FORMAT_RE)
            else:
                self.assertRegex(first_line, _FORMAT_RE)

        for expected in (
            "[PIPELINE] [MANAGER]",
            "[PIPELINE] [STAGE 1]",
            "[PIPELINE] [STAGE 2]",
            "[PIPELINE] [STAGE 3]",
            "[PIPELINE] [STAGE 4]",
            "[PIPELINE] [STAGE 5]",
            "[HTTP] [REQUEST] GET",
            "[HTTP] [RESPONSE] Status: 200",
            "[HTTP] [REDIRECT] Redirect",
        ):
            self.assertIn(expected, joined)

    def test_error_logging_includes_file_line_stage_and_traceback(self):
        cap = self._attach_capture()
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
        )
        res = pm.run(f"{self.base}/missing-404", use_cache=False)
        self.assertEqual(res.status, "failed")

        # Also test direct log_error with raised exception
        try:
            raise RuntimeError("boom-test-error")
        except RuntimeError as exc:
            with patch.dict(os.environ, {"INFOJOY_LOG_TRACEBACK": "true"}):
                log_error(logging.getLogger("infojoy.pipeline"), "PIPELINE", "STAGE 3", exc, url=f"{self.base}/stage3")

        joined = "\n".join(cap.lines)
        self.assertIn("[STAGE 3]", joined)
        self.assertIn("RuntimeError at test_logging_system.py:", joined)
        self.assertIn("boom-test-error", joined)
        self.assertIn("Traceback (most recent call last):", joined)

    def test_function_decorator_logging(self):
        cap = self._attach_capture()

        @log_function("PIPELINE", "STAGE 1", redact_args=("token",))
        def sample_fn(movie: str, token: str = "secret"):
            return {"status": "completed", "movie": movie}

        out = sample_fn("Leo", token="supersecret")
        self.assertEqual(out["status"], "completed")
        joined = "\n".join(cap.lines)
        self.assertIn("START", joined)
        self.assertIn("token=[REDACTED]", joined)
        self.assertNotIn("supersecret", joined)
        self.assertIn("DONE", joined)
        self.assertIn("status=completed", joined)

    def test_download_logging_does_not_interrupt_download(self):
        cap = self._attach_capture()
        validator = MediaValidationEngine(resolve_dns=False, url_validator=_ALLOW)
        dm = DownloadManager(validator=validator)
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "movie.mp4")
            job = dm.start_job(
                owner_id="u1",
                url=f"{self.base}/media/movie.mp4",
                filepath=dest,
                title="LogTestMovie",
                quality="1080p",
                background=False,
            )
            self.assertEqual(job.state_machine.state, DownloadState.COMPLETED)
            self.assertTrue(os.path.exists(dest))
            self.assertEqual(os.path.getsize(dest), 1024)

        joined = "\n".join(cap.lines)
        self.assertIn("[DOWNLOADER] [MANAGER]", joined)
        self.assertIn("movie=LogTestMovie", joined)
        self.assertIn("quality=1080p", joined)
        self.assertIn("[DOWNLOADER] [COMPLETED]", joined)

    def test_safe_session_request_logs_redirect_and_status(self):
        cap = self._attach_capture()
        with patch("security.assert_safe_url", side_effect=lambda u, resolve_dns=True: u):
            resp = safe_session_request(requests.Session(), "GET", f"{self.base}/redirect-s3")
            resp.close()
        joined = "\n".join(cap.lines)
        self.assertIn("[HTTP] [REQUEST] GET", joined)
        self.assertIn("[HTTP] [REDIRECT] Redirect", joined)
        self.assertIn("[HTTP] [RESPONSE] Status: 200", joined)


if __name__ == "__main__":
    unittest.main()
