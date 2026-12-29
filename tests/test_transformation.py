"""Tests for the INFOJOY transformation: new pages, CSRF, security
headers, auth isolation, search and the official-trailer watch page.

Uses a temporary user store (never the real database), mirroring
tests/test_user_accounts_and_discovery.py.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
from user_store import UserStore


class TransformationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db_path = os.path.join(self._tmp.name, "test_users.db")
        self._orig_store = web._USER_STORE
        web._USER_STORE = UserStore(db_path)
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()
        self.csrf_token = self._fetch_csrf(self.client)

    def tearDown(self):
        web._USER_STORE = self._orig_store
        self._tmp.cleanup()

    @staticmethod
    def _fetch_csrf(client):
        resp = client.get("/api/csrf-token")
        assert resp.status_code == 200
        return resp.get_json()["csrf_token"]

    def post(self, path, client=None, token="__current__", **kwargs):
        client = client or self.client
        headers = dict(kwargs.pop("headers", {}) or {})
        if token == "__current__":
            token = self.csrf_token
        if token:
            headers["X-CSRF-Token"] = token
        resp = client.post(path, headers=headers, **kwargs)
        data = resp.get_json(silent=True) or {}
        if client is self.client and data.get("csrf_token"):
            self.csrf_token = data["csrf_token"]
        return resp

    def register(self, client=None, token="__current__", username="alice",
                 email="alice@example.com", password="StrongPassword123"):
        return self.post("/api/auth/register", client=client, token=token, json={
            "username": username, "email": email, "password": password,
        })


class TestNewPages(TransformationBase):
    def test_movies_page_lists_movies_only(self):
        resp = self.client.get("/movies")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Hollywood Movies", body)
        self.assertIn("Dune: Part Two", body)
        self.assertNotIn("/title/breaking-bad", body)

    def test_series_page_lists_series_only(self):
        resp = self.client.get("/series")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Web Series", body)
        self.assertIn("Breaking Bad", body)
        self.assertNotIn("/title/dune-part-two", body)

    def test_catalog_filters_genre_year_rating(self):
        body = self.client.get("/movies?genre=sci-fi&rating=8.5").get_data(as_text=True)
        self.assertIn("Interstellar", body)
        self.assertNotIn("/title/gladiator-ii", body)
        body = self.client.get("/series?year=2024").get_data(as_text=True)
        self.assertIn("Fallout", body)
        self.assertNotIn("/title/breaking-bad", body)

    def test_catalog_rejects_invalid_filters(self):
        for path in ("/movies?genre=not-a-genre", "/movies?year=abc",
                     "/movies?rating=99", "/movies?rating=high",
                     "/search?type=book", "/search?sort=random"):
            self.assertEqual(self.client.get(path).status_code, 400, path)

    def test_search_page_results_and_empty_state(self):
        body = self.client.get("/search?q=nolan").get_data(as_text=True)
        self.assertIn("Interstellar", body)
        resp = self.client.get("/search?q=zzzz-no-such-title")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("No titles match", resp.get_data(as_text=True))

    def test_search_api_empty_and_results(self):
        data = self.client.get("/api/search?q=dune").get_json()
        self.assertTrue(data["success"])
        data = self.client.get("/api/suggestions?q=zzzz-no-such-title&live=0").get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["suggestions"], [])

    def test_watchlist_and_profile_login_prompt_when_signed_out(self):
        for path, needle in (("/watchlist", "Sign in to see your watchlist"),
                             ("/profile", "Sign in to view your profile")):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(needle, resp.get_data(as_text=True))
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    def test_watch_page_official_trailer_and_recommended(self):
        resp = self.client.get("/watch/dune-part-two")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Official Trailer", body)
        self.assertIn("youtube-nocookie.com/embed/Way9Dexny3w", body)
        self.assertIn("More like this", body)
        self.assertIn("infojoy-intro.webm", body)

    def test_watch_page_unknown_and_invalid_slug_404(self):
        self.assertEqual(self.client.get("/watch/no-such-title-xyz").status_code, 404)
        self.assertEqual(self.client.get("/watch/..%2F..%2Fetc").status_code, 404)
        self.assertEqual(self.client.get("/title/UPPER_CASE!").status_code, 404)

    def test_sitemap_includes_new_public_pages(self):
        body = self.client.get("/sitemap.xml").get_data(as_text=True)
        for path in ("/movies", "/series", "/discover", "/search", "/features", "/about"):
            self.assertIn(path, body)
        self.assertNotIn("/watchlist", body)
        self.assertNotIn("/profile", body)

    def test_homepage_sections_present(self):
        body = self.client.get("/").get_data(as_text=True)
        for heading in ("Trending Now", "Popular Hollywood Movies", "Latest Movies",
                        "Top Rated Movies", "Popular Web Series", "Recommended For You",
                        "Continue Watching"):
            self.assertIn(heading, body)


class TestSecurityHeadersAndCaching(TransformationBase):
    def test_security_headers_present(self):
        resp = self.client.get("/movies")
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("youtube-nocookie.com", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertIn("strict-origin", resp.headers.get("Referrer-Policy", ""))
        self.assertIn("camera=()", resp.headers.get("Permissions-Policy", ""))

    def test_public_catalog_cacheable_auth_not(self):
        self.assertIn("public", self.client.get("/api/discover").headers.get("Cache-Control", ""))
        self.assertIn("public", self.client.get("/movies").headers.get("Cache-Control", ""))
        self.assertEqual(self.client.get("/api/auth/me").headers.get("Cache-Control"), "no-store")
        self.assertEqual(self.client.get("/api/csrf-token").headers.get("Cache-Control"), "no-store")


class TestCsrfAndAuth(TransformationBase):
    def test_csrf_rejection_without_or_with_wrong_token(self):
        payload = {"username": "mallory", "email": "m@example.com",
                   "password": "StrongPassword123"}
        self.assertEqual(self.post("/api/auth/register", token=None, json=payload).status_code, 403)
        self.assertEqual(self.post("/api/auth/register", token="wrong-token", json=payload).status_code, 403)
        self.assertEqual(self.post("/api/user/watchlist", token=None, json={}).status_code, 403)

    def test_register_duplicate_invalid_login_logout(self):
        self.assertEqual(self.register().status_code, 201)
        # Duplicate username/email rejected (fresh client = fresh session).
        other = web.app.test_client()
        dup = self.register(client=other, token=self._fetch_csrf(other))
        self.assertEqual(dup.status_code, 400)
        # Invalid login rejected.
        third = web.app.test_client()
        bad = self.post("/api/auth/login", client=third, token=self._fetch_csrf(third),
                        json={"identifier": "alice@example.com", "password": "WrongPassword123"})
        self.assertEqual(bad.status_code, 401)
        # Logout, then protected API is unauthorized.
        self.assertEqual(self.post("/api/auth/logout").status_code, 200)
        self.assertFalse(self.client.get("/api/auth/me").get_json()["authenticated"])
        self.assertEqual(self.client.get("/api/user/watchlist").status_code, 401)

    def test_unauthorized_watchlist_api(self):
        self.assertEqual(self.client.get("/api/user/watchlist").status_code, 401)
        self.assertEqual(self.client.get("/api/user/history").status_code, 401)
        self.assertEqual(self.post("/api/user/watchlist", json={"id": "dune-part-two"}).status_code, 401)

    def test_watchlist_history_profile_isolation_between_users(self):
        # Alice registers and saves a title + history.
        self.assertEqual(self.register().status_code, 201)
        wl = self.post("/api/user/watchlist", json={
            "id": "dune-part-two", "title": "Dune: Part Two",
            "year": "2024", "media_type": "movie",
        })
        self.assertTrue(wl.get_json()["saved"])
        self.post("/api/user/history", json={
            "id": "dune-part-two", "title": "Dune: Part Two",
            "progress_sec": 60, "duration_sec": 120,
        })
        alice_watchlist_page = self.client.get("/watchlist").get_data(as_text=True)
        self.assertIn("Dune: Part Two", alice_watchlist_page)
        alice_profile = self.client.get("/profile").get_data(as_text=True)
        self.assertIn("alice@example.com", alice_profile)
        self.assertIn("50% watched", alice_profile)

        # Bob (separate session) must see none of Alice's data.
        bob = web.app.test_client()
        bob_token = self._fetch_csrf(bob)
        reg = self.register(client=bob, token=bob_token, username="bob",
                            email="bob@example.com")
        self.assertEqual(reg.status_code, 201)
        self.assertEqual(bob.get("/api/user/watchlist").get_json()["items"], [])
        self.assertEqual(bob.get("/api/user/history").get_json()["items"], [])
        bob_profile = bob.get("/profile").get_data(as_text=True)
        self.assertIn("bob@example.com", bob_profile)
        self.assertNotIn("alice@example.com", bob_profile)
        self.assertIn("Your watchlist is empty", bob.get("/watchlist").get_data(as_text=True))

        # Alice's data is untouched by Bob's session.
        items = self.client.get("/api/user/watchlist").get_json()["items"]
        self.assertEqual([i["id"] for i in items], ["dune-part-two"])


if __name__ == "__main__":
    unittest.main()
