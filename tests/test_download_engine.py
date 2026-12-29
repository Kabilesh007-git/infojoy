"""Comprehensive tests for the modular INFOJOY download_engine package."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.manager import DownloadManager
from download_engine.media_validator import MediaValidationEngine, MediaValidationResult
from download_engine.metadata_resolver import PageMetadataResolver
from download_engine.states import (
    DownloadState,
    DownloadStateMachine,
    InvalidStateTransitionError,
)


def _mock_response(
    *,
    status_code: int = 200,
    headers: dict | None = None,
    content: bytes = b"",
    url: str = "https://cdn.example.com/movie.mp4",
    chunks: list[bytes] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.url = url
    resp.is_redirect = 300 <= status_code < 400 and "Location" in resp.headers
    resp.is_permanent_redirect = status_code in (301, 308) and "Location" in resp.headers
    resp.content = content
    resp.raw = MagicMock()
    resp.raw.read.return_value = content
    if chunks is not None:
        resp.iter_content.return_value = iter(chunks)
    else:
        resp.iter_content.return_value = iter([content] if content else [])
    return resp


class TestStateMachine(unittest.TestCase):
    def test_valid_lifecycle_transitions(self):
        sm = DownloadStateMachine()
        self.assertEqual(sm.state, DownloadState.QUEUED)
        sm.transition(DownloadState.RESOLVING)
        sm.transition(DownloadState.VALIDATING)
        sm.transition(DownloadState.DOWNLOADING)
        sm.transition(DownloadState.COMPLETED)
        self.assertTrue(sm.is_terminal)

    def test_invalid_transition_raises(self):
        sm = DownloadStateMachine(DownloadState.COMPLETED)
        with self.assertRaises(InvalidStateTransitionError) as ctx:
            sm.transition(DownloadState.DOWNLOADING)
        self.assertEqual(ctx.exception.code, DownloadErrorCode.INVALID_STATE_TRANSITION)


class TestPageMetadataResolver(unittest.TestCase):
    @patch("download_engine.metadata_resolver.validate_safe_url", return_value=(False, "private IP"))
    def test_ssrf_blocked(self, _mock_safe):
        resolver = PageMetadataResolver(resolve_dns=False)
        with self.assertRaises(DownloadEngineError) as ctx:
            resolver.resolve("http://127.0.0.1/secret")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.SSRF_BLOCKED)

    @patch("download_engine.metadata_resolver.validate_safe_url", return_value=(True, ""))
    def test_expired_410_resource(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _mock_response(status_code=410)
        resolver = PageMetadataResolver(session=session, resolve_dns=False)
        with self.assertRaises(DownloadEngineError) as ctx:
            resolver.resolve("https://example.com/expired")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.RESOURCE_EXPIRED)

    @patch("download_engine.metadata_resolver.validate_safe_url", return_value=(True, ""))
    def test_page_not_found_404(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _mock_response(status_code=404)
        resolver = PageMetadataResolver(session=session, resolve_dns=False)
        with self.assertRaises(DownloadEngineError) as ctx:
            resolver.resolve("https://example.com/missing")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.PAGE_NOT_FOUND)

    @patch("download_engine.metadata_resolver.validate_safe_url", return_value=(True, ""))
    def test_direct_media_url(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "video/mp4", "Content-Length": "1048576"},
            url="https://cdn.example.com/video.mp4",
        )
        resolver = PageMetadataResolver(session=session, resolve_dns=False)
        meta = resolver.resolve("https://cdn.example.com/video.mp4")
        self.assertTrue(meta.is_direct_media)
        self.assertEqual(meta.content_type, "video/mp4")
        self.assertEqual(meta.content_length, 1048576)

    @patch("download_engine.metadata_resolver.validate_safe_url", return_value=(True, ""))
    def test_html_open_graph_and_json_ld(self, _mock_safe):
        html = b"""
        <html><head>
          <meta property="og:title" content="Sample Movie" />
          <meta property="og:video" content="https://cdn.example.com/sample.mp4" />
          <script type="application/ld+json">{"contentUrl": "https://cdn.example.com/ld.mp4"}</script>
        </head><body></body></html>
        """
        session = MagicMock(spec=requests.Session)
        session.get.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            content=html,
            url="https://example.com/movie",
        )
        resolver = PageMetadataResolver(session=session, resolve_dns=False)
        meta = resolver.resolve("https://example.com/movie")
        self.assertFalse(meta.is_direct_media)
        self.assertEqual(meta.title, "Sample Movie")
        self.assertIn("https://cdn.example.com/sample.mp4", meta.media_urls)


class TestMediaValidationEngine(unittest.TestCase):
    @patch("download_engine.media_validator.validate_safe_url", return_value=(True, ""))
    def test_rejects_html_error_page(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.head.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        validator = MediaValidationEngine(session=session, resolve_dns=False)
        with self.assertRaises(DownloadEngineError) as ctx:
            validator.validate("https://cdn.example.com/movie.mp4")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.INVALID_CONTENT_TYPE)

    @patch("download_engine.media_validator.validate_safe_url", return_value=(True, ""))
    def test_network_timeout(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.head.side_effect = requests.Timeout("timed out")
        validator = MediaValidationEngine(session=session, resolve_dns=False)
        with self.assertRaises(DownloadEngineError) as ctx:
            validator.validate("https://cdn.example.com/movie.mp4")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.NETWORK_TIMEOUT)

    @patch("download_engine.media_validator.validate_safe_url", return_value=(True, ""))
    def test_valid_media_with_range_support(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.head.return_value = _mock_response(
            status_code=200,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": "4096",
                "Accept-Ranges": "bytes",
            },
        )
        validator = MediaValidationEngine(session=session, resolve_dns=False)
        res = validator.validate("https://cdn.example.com/movie.mp4")
        self.assertTrue(res.supports_range)
        self.assertEqual(res.content_length, 4096)


class TestDownloadManager(unittest.TestCase):
    @patch("download_engine.media_validator.validate_safe_url", return_value=(True, ""))
    def test_successful_download_and_verification(self, _mock_safe):
        payload = b"0123456789" * 100
        session = MagicMock(spec=requests.Session)
        session.head.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(payload))},
        )
        session.get.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(payload))},
            chunks=[payload[:500], payload[500:]],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "movie.mp4")
            mgr = DownloadManager(session=session, validator=MediaValidationEngine(session=session, resolve_dns=False))
            job = mgr.start_job(
                owner_id="user1",
                url="https://cdn.example.com/movie.mp4",
                filepath=dest,
                content_key="movie:1",
                background=False,
            )
            snap = job.snapshot()
            self.assertEqual(snap["status"], DownloadState.COMPLETED.value)
            self.assertEqual(snap["percentage"], 100.0)
            self.assertEqual(snap["downloaded_bytes"], len(payload))
            self.assertTrue(os.path.exists(dest))
            self.assertEqual(os.path.getsize(dest), len(payload))

    @patch("download_engine.media_validator.validate_safe_url", return_value=(True, ""))
    def test_file_verification_fails_on_size_mismatch(self, _mock_safe):
        session = MagicMock(spec=requests.Session)
        session.head.return_value = _mock_response(
            status_code=200,
            headers={"Content-Type": "video/mp4", "Content-Length": "1000"},
        )
        session.get.return_value = _mock_response(
            status_code=200,
            chunks=[b"short"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "broken.mp4")
            mgr = DownloadManager(session=session, validator=MediaValidationEngine(session=session, resolve_dns=False))
            job = mgr.start_job(
                owner_id="user1",
                url="https://cdn.example.com/broken.mp4",
                filepath=dest,
                background=False,
            )
            snap = job.snapshot()
            self.assertEqual(snap["status"], DownloadState.FAILED.value)
            self.assertEqual(snap["error_code"], DownloadErrorCode.FILE_VERIFICATION_FAILED.value)
            self.assertFalse(os.path.exists(dest))


if __name__ == "__main__":
    unittest.main()
