"""Tests for modular movie providers, metadata normalization, and unified movie search."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
from providers.base_provider import BaseContentProvider, ProviderCache
from providers.metadata_normalizer import deduplicate_media_items, normalize_movie
from providers.provider_registry import ProviderRegistry


class TestMovieProvidersAndNormalizer(unittest.TestCase):
    def test_deduplicate_movies_keeps_richer_entry_and_merges_categories(self):
        sparse = normalize_movie({
            "title": "Demo Film",
            "year": 2026,
            "categories": ["popular"],
            "language": "English",
        })
        rich = normalize_movie({
            "title": "Demo Film",
            "year": 2026,
            "poster": "https://example.com/poster.jpg",
            "description": "Full description",
            "rating": 8.4,
            "categories": ["recently-added"],
            "qualities": [
                {
                    "label": "1080p",
                    "authorized_download": True,
                    "download_url": "https://example.com/demo.mp4",
                }
            ],
        })
        merged = deduplicate_media_items([sparse, rich])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["poster"], "https://example.com/poster.jpg")
        self.assertIn("popular", merged[0]["categories"])
        self.assertIn("recently-added", merged[0]["categories"])

    def test_unsafe_download_urls_stripped_by_normalizer(self):
        m = normalize_movie({
            "title": "Unsafe Link Film",
            "year": 2026,
            "qualities": [
                {
                    "label": "1080p",
                    "authorized_download": True,
                    "download_url": "http://127.0.0.1/internal.mp4",
                }
            ],
        })
        self.assertFalse(m["download_available"])
        self.assertFalse(m["qualities"][0]["authorized_download"])
        self.assertIsNone(m["qualities"][0]["download_url"])

    def test_provider_cache_hit_and_ttl(self):
        cache = ProviderCache(max_entries=16, default_ttl=60)
        calls = 0

        def _load():
            nonlocal calls
            calls += 1
            return {"ok": True}

        v1 = cache.get_or_load("k1", _load)
        v2 = cache.get_or_load("k1", _load)
        self.assertEqual(v1, v2)
        self.assertEqual(calls, 1)
        self.assertEqual(cache.stats()["hits"], 1)

    def test_registry_isolates_failing_provider_and_rejects_unauthorized(self):
        reg = ProviderRegistry()

        class BadAuthProvider(BaseContentProvider):
            authorized = False

        with self.assertRaises(ValueError):
            reg.register_movie_provider(BadAuthProvider())

        failing = MagicMock(spec=BaseContentProvider)
        failing.provider_id = "failing"
        failing.authorized = True
        failing.list_movies.side_effect = RuntimeError("upstream timeout")
        reg.register_movie_provider(failing)

        ok_prov = MagicMock(spec=BaseContentProvider)
        ok_prov.provider_id = "ok"
        ok_prov.authorized = True
        ok_prov.list_movies.return_value = [normalize_movie({"title": "Safe Film", "year": 2026})]
        reg.register_movie_provider(ok_prov)

        movies = reg._all_movies()
        self.assertEqual(len(movies), 1)
        self.assertEqual(movies[0]["title"], "Safe Film")


class TestMovieSearchAPI(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()

    def test_removed_tamil_routes_return_404(self):
        # /series is now the real Web Series catalog page (transformation);
        # the removed Tamil/API routes must still 404.
        self.assertEqual(self.client.get("/series").status_code, 200)
        for path in ("/tamil-dubbed", "/api/movies", "/api/series"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 404, f"Removed route should 404: {path}")

    def test_api_search_movie_only(self):
        r = self.client.get("/api/search?q=Interstellar")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["type"], "movie")


if __name__ == "__main__":
    unittest.main()
