"""Application, SEO, security, movie processing, and watermark module tests for INFOJOY."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
import processing_unit
import security
import video_watermark_tools as wm


class TestApplicationAndSEO(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()

    def test_homepage_metadata_and_json_ld(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("<title>INFOJOY", html)
        self.assertIn('rel="canonical" href="https://infojoy.vercel.app/"', html)
        self.assertIn('property="og:image"', html)
        self.assertIn("og-preview.png", html)
        self.assertIn('name="twitter:card" content="summary_large_image"', html)
        self.assertIn('"@type": "Organization"', html)
        self.assertIn('"@type": "SoftwareApplication"', html)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(resp.headers.get("Cross-Origin-Opener-Policy"), "same-origin")

    def test_features_and_about_pages(self):
        for path, canonical in (
            ("/features", "https://infojoy.vercel.app/features"),
            ("/about", "https://infojoy.vercel.app/about"),
        ):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn(f'rel="canonical" href="{canonical}"', html)
            self.assertIn('name="description"', html)
            self.assertIn("og-preview.png", html)

    def test_robots_txt(self):
        resp = self.client.get("/robots.txt")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Allow: /", body)
        self.assertIn("Allow: /features", body)
        self.assertIn("Allow: /about", body)
        self.assertIn("Allow: /google270a3b9c6e96d6b4.html", body)
        self.assertIn("Disallow: /movie_details", body)
        self.assertIn("Sitemap: https://infojoy.vercel.app/sitemap.xml", body)

    def test_sitemap_xml_valid(self):
        resp = self.client.get("/sitemap.xml")
        self.assertEqual(resp.status_code, 200)
        root = ET.fromstring(resp.get_data(as_text=True))
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = [el.text for el in root.findall("sm:url/sm:loc", ns)]
        self.assertEqual(
            locs,
            [
                "https://infojoy.vercel.app/",
                "https://infojoy.vercel.app/movies",
                "https://infojoy.vercel.app/series",
                "https://infojoy.vercel.app/discover",
                "https://infojoy.vercel.app/search",
                "https://infojoy.vercel.app/features",
                "https://infojoy.vercel.app/about",
            ],
        )

    def test_google_verification_file(self):
        resp = self.client.get("/google270a3b9c6e96d6b4.html")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("google-site-verification", resp.get_data(as_text=True))

    def test_health_endpoint(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertIn("cache", data)
        self.assertIn("hit_rate_pct", data["cache"])
        self.assertIn("job_store", data)
        self.assertTrue(data["job_store"]["ok"])

    def test_invalid_route_404(self):
        resp = self.client.get("/this-route-does-not-exist-xyz")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("noindex", resp.get_data(as_text=True))

    def test_missing_parameters_api(self):
        resp = self.client.post("/select_quality", data={})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["success"])

        resp = self.client.get("/download_status?job_id=bad-id")
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post("/start_download", json={})
        self.assertEqual(resp.status_code, 404)

    def test_security_ssrf_and_traversal(self):
        for unsafe in (
            "http://127.0.0.1/secret",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "file:///etc/passwd",
            "ftp://example.com/file.mp4",
            "http://user:pass@example.com/file.mp4",
        ):
            ok, _ = security.validate_safe_url(unsafe, resolve_dns=False)
            self.assertFalse(ok, f"Should block unsafe URL: {unsafe}")

        ok, _ = security.validate_safe_url("https://example.com/video.mp4", resolve_dns=False)
        self.assertTrue(ok)

        self.assertEqual(self.client.get("/download_file/..%2F..%2Fapi%2Findex.py").status_code, 400)
        resp = self.client.post("/delete_file", json={"filename": "../api/index.py"})
        self.assertEqual(resp.status_code, 400)

    def test_search_missing_movie_redirects(self):
        resp = self.client.post("/downdload", data={"movie": "   "}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)


class TestMovieProcessingAndCaching(unittest.TestCase):
    def setUp(self):
        with processing_unit._CACHE_LOCK:
            processing_unit._STAGE1_CACHE.clear()
            processing_unit._STAGE3_CACHE.clear()
            for k in processing_unit._CACHE_STATS:
                processing_unit._CACHE_STATS[k] = 0

    def test_valid_search_and_cache_reuse(self):
        fake_down = MagicMock()
        fake_down.result_url = "https://example.com/movie-2025/"
        fake_down.year = 2025

        html_page = b"""
        <html><body>
          <div class="f"><a href="/quality/">Qualities</a></div>
          <ul class="movie-info"><li><strong>Movie:</strong><span>Test Film</span></li></ul>
        </body></html>
        """
        html_qualities = b"""
        <html><body>
          <div class="f"><a href="/q/1080p/">1080p HD</a></div>
          <div class="f"><a href="/q/720p/">720p HD</a></div>
        </body></html>
        """

        with (
            patch.object(processing_unit, "down", return_value=fake_down),
            patch.object(processing_unit, "ExtractBG") as mock_tmdb,
            patch.object(processing_unit.request_generator, "_fetch_html", side_effect=[html_page, html_qualities]) as mock_fetch,
        ):
            mock_tmdb.return_value.prefetch_search.return_value = []
            mock_tmdb.return_value.resolve.return_value = False
            mock_tmdb.return_value.get_poster.return_value = None
            mock_tmdb.return_value.get_background.return_value = None
            mock_tmdb.return_value.get_info.return_value = {}

            rg1 = processing_unit.rg("Test Film", "720p")
            self.assertTrue(rg1.stage1())
            self.assertEqual(len(rg1.count), 2)
            self.assertEqual(mock_fetch.call_count, 2)

            # Second identical lookup must hit cache with zero additional upstream fetches
            rg2 = processing_unit.rg("Test Film", "720p")
            self.assertTrue(rg2.stage1())
            self.assertEqual(mock_fetch.call_count, 2)

        stats = processing_unit.get_cache_stats()
        self.assertEqual(stats["stage1_misses"], 1)
        self.assertEqual(stats["stage1_hits"], 1)

    def test_missing_movie_negative_cache(self):
        fake_down = MagicMock()
        fake_down.result_url = None

        with (
            patch.object(processing_unit, "down", return_value=fake_down) as mock_down,
            patch.object(processing_unit, "ExtractBG") as mock_tmdb,
        ):
            mock_tmdb.return_value.prefetch_search.return_value = []
            rg1 = processing_unit.rg("Nonexistent Title XYZ", "720p")
            self.assertFalse(rg1.stage1())
            rg2 = processing_unit.rg("Nonexistent Title XYZ", "720p")
            self.assertFalse(rg2.stage1())
            self.assertEqual(mock_down.call_count, 1)

    def test_no_retry_on_404(self):
        import requests

        resp_404 = requests.Response()
        resp_404.status_code = 404
        resp_404.url = "https://example.com/missing"

        gen = processing_unit.rg("Test", "720p")
        with patch.object(gen.session, "get", return_value=resp_404) as mock_get:
            with self.assertRaises(requests.HTTPError):
                gen._fetch_html("https://example.com/missing")
            self.assertEqual(mock_get.call_count, 1)


class TestWatermarkTools(unittest.TestCase):
    def test_authorization_required_for_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.mp4")
            dst = os.path.join(tmp, "out.mp4")
            with open(src, "wb") as f:
                f.write(b"fake")
            with self.assertRaises(wm.AuthorizationRequiredError):
                wm.remove_authorized_watermark(src, dst, x=10, y=10, width=100, height=40, authorized=False)

    def test_unsupported_extension_and_same_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "file.txt")
            mp4 = os.path.join(tmp, "video.mp4")
            with open(txt, "wb") as f:
                f.write(b"not a video")
            with open(mp4, "wb") as f:
                f.write(b"video")

            with self.assertRaises(wm.UnsupportedFormatError):
                wm._validate_paths(txt, os.path.join(tmp, "out.mp4"))

            with self.assertRaises(ValueError):
                wm._validate_paths(mp4, mp4)

    def test_missing_ffmpeg_reported_cleanly(self):
        if wm.is_ffmpeg_available():
            self.skipTest("ffmpeg is installed in this environment")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.mp4")
            dst = os.path.join(tmp, "out.mp4")
            with open(src, "wb") as f:
                f.write(b"fake")
            with self.assertRaises(wm.FFmpegUnavailableError):
                wm.add_infojoy_watermark(src, dst)


class TestJobStore(unittest.TestCase):
    def test_in_memory_job_store_lifecycle(self):
        import job_store

        store = job_store.InMemoryJobStore(max_entries=64)
        store.save_snapshot("job1", "owner-a", {"status": "downloading", "_updated_at": 1.0})
        store.save_snapshot("job2", "owner-b", {"status": "completed", "_updated_at": 2.0})
        self.assertEqual(store.get_snapshot("job1")["status"], "downloading")
        self.assertEqual(len(store.list_owner_snapshots("owner-a")), 1)
        self.assertFalse(store.is_cancel_requested("job1"))
        store.request_cancel("job1")
        self.assertTrue(store.is_cancel_requested("job1"))
        self.assertTrue(store.health()["ok"])

    def test_create_job_store_defaults_to_memory(self):
        import job_store

        store = job_store.create_job_store(redis_url="")
        self.assertEqual(store.backend_name, "memory")


if __name__ == "__main__":
    unittest.main()
