"""Tests for the decoupled Stage 4 -> Stage 5 provider handoff."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline import (
    MovieMetadata,
    PipelineManager,
    ProviderAdapter,
    format_pipeline_status_block,
    redact_sensitive,
)
from download_engine.pipeline.stage_4 import ResourceReferenceStage
from download_engine.pipeline.stage_5 import MediaValidationStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class _Stage4RefServer(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        routes = {
            "/stage1": (
                b'<html><head><title>Ref Movie</title>'
                b'<meta name="infojoy:year" content="2026" />'
                b'<meta name="infojoy:language" content="Tamil" />'
                b'<meta name="infojoy:genre" content="Action, Drama" />'
                b'</head><body><a href="/stage2" rel="next">Q</a></body></html>',
                "text/html",
            ),
            "/stage2": (b'<html><title>Q</title><a href="/stage3">1080p</a></html>', "text/html"),
            "/stage3": (b'<html><title>D</title><meta property="infojoy:resource" content="/open/file/AUTH_104773" /></html>', "text/html"),
        }
        if self.path in routes:
            body, ctype = routes[self.path]
            self.send_response(200); self.send_header("Content-Type", ctype); self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()


class _Stage5ProviderServer(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        if self.path == "/media/AUTH_104773.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "4096")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        elif self.path == "/media/FORBIDDEN.mp4":
            self.send_response(403); self.end_headers()
        elif self.path == "/media/HTML_FAKE.mp4":
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        else:
            self.send_response(404); self.end_headers()

    def do_GET(self):
        if self.path == "/intermediate/AUTH_104773":
            body = b'<html><meta property="og:video" content="/media/AUTH_104773.mp4" /></html>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        elif self.path == "/download/page/AUTH_104773":
            body = b'<html><body><a rel="download" href="/media/AUTH_104773.mp4">Download MP4</a></body></html>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()


class TestStage4Stage5Handoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv4 = ThreadingHTTPServer(("127.0.0.1", 0), _Stage4RefServer)
        cls.base4 = f"http://127.0.0.1:{cls.srv4.server_address[1]}"
        threading.Thread(target=cls.srv4.serve_forever, daemon=True).start()

        cls.srv5 = ThreadingHTTPServer(("localhost", 0), _Stage5ProviderServer)
        cls.base5 = f"http://localhost:{cls.srv5.server_address[1]}"
        threading.Thread(target=cls.srv5.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv4.shutdown()
        cls.srv5.shutdown()

    def test_stage4_extracts_reference_id_without_modifying_path(self):
        stage4 = ResourceReferenceStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        ctx = {}
        res = stage4.run(f"{self.base4}/open/file/AUTH_104773", context=ctx)
        self.assertTrue(res.metadata["success"])
        self.assertEqual(res.metadata["reference_id"], "AUTH_104773")
        self.assertEqual(res.metadata["stage"], 4)
        self.assertEqual(res.next_resource, "AUTH_104773")
        self.assertEqual(ctx["reference_id"], "AUTH_104773")
        self.assertNotIn("/page/", res.next_resource)

    def test_stage4_rejects_malformed_reference_id(self):
        stage4 = ResourceReferenceStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage4.run(f"{self.base4}/open/file/bad$id!", context={})
        self.assertEqual(ctx.exception.code, DownloadErrorCode.INVALID_REFERENCE)

    def test_different_stage4_and_stage5_hosts_with_provider_adapter(self):
        adapter = ProviderAdapter(
            name="mock_provider",
            stage5_url_template=f"{self.base5}/media/{{reference_id}}.mp4",
            allowed_hosts={"localhost"},
        )
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
            require_provider_adapter=True,
        )
        result = pm.run(f"{self.base4}/stage1")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.resolved_media_url, f"{self.base5}/media/AUTH_104773.mp4")
        self.assertEqual(result.media_metadata["reference_id"], "AUTH_104773")
        self.assertEqual(result.media_metadata["provider"], "mock_provider")

    def test_stage5_html_page_extracts_final_media_url(self):
        adapter = ProviderAdapter(
            name="mock_page_provider",
            stage5_url_template=f"{self.base5}/download/page/{{reference_id}}",
            stage5_is_page=True,
            intermediate_enabled=False,
            allowed_hosts={"localhost"},
        )
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
            require_provider_adapter=True,
            cache_ttl_seconds=0,
        )
        result = pm.run(f"{self.base4}/stage1")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.reference_id, "AUTH_104773")
        self.assertEqual(result.resolved_media_url, f"{self.base5}/media/AUTH_104773.mp4")

    def test_optional_intermediate_provider_step(self):
        adapter = ProviderAdapter(
            name="mock_intermediate",
            stage5_url_template=f"{self.base5}/media/{{reference_id}}.mp4",
            intermediate_enabled=True,
            intermediate_url_template=f"{self.base5}/intermediate/{{reference_id}}",
            allowed_hosts={"localhost"},
        )
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
            require_provider_adapter=True,
            cache_ttl_seconds=0,
        )
        result = pm.run(f"{self.base4}/stage1")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.resolved_media_url, f"{self.base5}/media/AUTH_104773.mp4")

    def test_intermediate_disabled_skips_intermediate_step(self):
        adapter = ProviderAdapter(
            name="mock_direct",
            stage5_url_template=f"{self.base5}/media/{{reference_id}}.mp4",
            intermediate_enabled=False,
            intermediate_url_template="http://should-not-be-called.invalid/{reference_id}",
            allowed_hosts={"localhost"},
        )
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
            require_provider_adapter=True,
            cache_ttl_seconds=0,
        )
        result = pm.run(f"{self.base4}/stage1")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.resolved_media_url, f"{self.base5}/media/AUTH_104773.mp4")

    def test_movie_metadata_preserved_and_console_redacted(self):
        adapter = ProviderAdapter(
            name="mock_meta",
            stage5_url_template=f"{self.base5}/media/{{reference_id}}.mp4",
            allowed_hosts={"localhost"},
        )
        pm = PipelineManager(
            allowed_hosts={"127.0.0.1"},
            resolve_dns=False,
            url_validator=_ALLOW,
            provider_adapter=adapter,
            require_provider_adapter=True,
            cache_ttl_seconds=0,
        )
        result = pm.run(f"{self.base4}/stage1", preferred_quality="1080p")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.reference_id, "AUTH_104773")
        mm = result.movie_metadata
        self.assertEqual(mm["name"], "Ref Movie")
        self.assertEqual(mm["year"], 2026)
        self.assertEqual(mm["language"], "Tamil")
        self.assertEqual(mm["genre"], ["Action", "Drama"])
        self.assertEqual(mm["quality"], "1080p")
        self.assertEqual(mm["file_format"], "MP4")
        self.assertEqual(mm["file_size"], 4096)

        block = format_pipeline_status_block(MovieMetadata(**mm), result.stages, reference_id=result.reference_id)
        self.assertIn("Movie Name       : Ref Movie", block)
        self.assertIn("Release Year     : 2026", block)
        self.assertIn("Reference ID      : AUTH_104773", block)
        self.assertIn("Rating           : Unknown", block)
        self.assertEqual(
            redact_sensitive("https://example.com/watch?token=SECRET123&cookie=ABC"),
            "https://example.com/watch?token=[REDACTED]&cookie=[REDACTED]",
        )

    def test_provider_not_configured_error(self):
        stage5 = MediaValidationStage(allowed_hosts={"localhost"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage5.run("http://localhost/any", context={"require_provider_adapter": True, "reference_id": "X"})
        self.assertEqual(ctx.exception.code, DownloadErrorCode.PROVIDER_NOT_CONFIGURED)

    def test_stage5_404_and_403_and_html(self):
        adapter = ProviderAdapter(
            name="mock_err",
            stage5_url_template=f"{self.base5}/media/{{reference_id}}.mp4",
            allowed_hosts={"localhost"},
        )
        stage5 = MediaValidationStage(allowed_hosts={"localhost"}, resolve_dns=False, url_validator=_ALLOW, provider_adapter=adapter)

        with self.assertRaises(DownloadEngineError) as c404:
            stage5.run("http://127.0.0.1/unused", context={"reference_id": "MISSING"})
        self.assertEqual(c404.exception.code, DownloadErrorCode.PROVIDER_NOT_FOUND)

        with self.assertRaises(DownloadEngineError) as c403:
            stage5.run("http://127.0.0.1/unused", context={"reference_id": "FORBIDDEN"})
        self.assertEqual(c403.exception.code, DownloadErrorCode.UPSTREAM_FORBIDDEN)

        with self.assertRaises(DownloadEngineError) as c_html:
            stage5.run("http://127.0.0.1/unused", context={"reference_id": "HTML_FAKE"})
        self.assertEqual(c_html.exception.code, DownloadErrorCode.UNSUPPORTED_CONTENT_TYPE)


if __name__ == "__main__":
    unittest.main()
