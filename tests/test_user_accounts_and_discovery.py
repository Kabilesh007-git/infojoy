"""Tests for user accounts, server-synced watchlists/history, and discovery endpoints."""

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


class TestUserAccountsAndSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db_path = os.path.join(self._tmp.name, "test_users.db")
        self._orig_store = web._USER_STORE
        web._USER_STORE = UserStore(db_path)
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()
        self.csrf_token = self.client.get("/api/csrf-token").get_json()["csrf_token"]

    def _post(self, path, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["X-CSRF-Token"] = self.csrf_token
        resp = self.client.post(path, headers=headers, **kwargs)
        data = resp.get_json(silent=True) or {}
        if data.get("csrf_token"):
            self.csrf_token = data["csrf_token"]
        return resp

    def tearDown(self):
        web._USER_STORE = self._orig_store
        self._tmp.cleanup()

    def test_protected_routes_require_auth(self):
        for method, path in (
            ("GET", "/api/user/watchlist"),
            ("POST", "/api/user/watchlist"),
            ("GET", "/api/user/history"),
            ("POST", "/api/user/history"),
            ("POST", "/api/user/profile"),
        ):
            if method == "POST":
                resp = self._post(path, json={})
            else:
                resp = getattr(self.client, method.lower())(path, json={})
            self.assertEqual(resp.status_code, 401)

    def test_register_login_profile_watchlist_history_logout(self):
        # Reject weak password
        bad = self._post("/api/auth/register", json={
            "username": "cinephile",
            "email": "cine@example.com",
            "password": "short",
        })
        self.assertEqual(bad.status_code, 400)

        # Register valid user
        reg = self._post("/api/auth/register", json={
            "username": "cinephile",
            "email": "cine@example.com",
            "password": "StrongPassword123",
        })
        self.assertEqual(reg.status_code, 201)
        data = reg.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["user"]["username"], "cinephile")

        # Update profile
        prof = self._post("/api/user/profile", json={
            "display_name": "Nolan Fan",
            "preferred_quality": "1080p",
        })
        self.assertEqual(prof.status_code, 200)
        self.assertEqual(prof.get_json()["user"]["display_name"], "Nolan Fan")
        self.assertEqual(prof.get_json()["user"]["preferred_quality"], "1080p")

        # Toggle watchlist
        wl = self._post("/api/user/watchlist", json={
            "id": "dune-part-two",
            "title": "Dune: Part Two",
            "year": "2024",
            "media_type": "movie",
        })
        self.assertEqual(wl.status_code, 200)
        self.assertTrue(wl.get_json()["saved"])
        self.assertEqual(len(wl.get_json()["items"]), 1)

        # Upsert viewing history / progress
        hist = self._post("/api/user/history", json={
            "id": "dune-part-two",
            "title": "Dune: Part Two",
            "progress_sec": 120.5,
            "duration_sec": 300.0,
        })
        self.assertEqual(hist.status_code, 200)
        self.assertEqual(hist.get_json()["items"][0]["progress_sec"], 120.5)

        # Logout & verify /api/auth/me
        self.assertEqual(self._post("/api/auth/logout").status_code, 200)
        me = self.client.get("/api/auth/me").get_json()
        self.assertFalse(me["authenticated"])

        # Login again & verify persisted watchlist/history
        login = self._post("/api/auth/login", json={
            "identifier": "cine@example.com",
            "password": "StrongPassword123",
        })
        self.assertEqual(login.status_code, 200)
        login_data = login.get_json()
        self.assertEqual(len(login_data["watchlist"]), 1)
        self.assertEqual(login_data["history"][0]["id"], "dune-part-two")

    def test_discovery_and_suggestions_routes(self):
        self.assertEqual(self.client.get("/discover").status_code, 200)
        self.assertEqual(self.client.get("/title/dune-part-two").status_code, 200)
        self.assertEqual(self.client.get("/title/nonexistent-title-xyz").status_code, 404)

        sugs = self.client.get("/api/suggestions?q=dune&live=0").get_json()
        self.assertTrue(sugs["success"])
        self.assertTrue(any("Dune" in s["title"] for s in sugs["suggestions"]))

    def test_failure_modes_and_wsgi_entrypoint(self):
        # Missing CSRF token returns 403
        no_csrf = self.client.post("/api/auth/login", json={
            "identifier": "unknown_user",
            "password": "WrongPassword123",
        })
        self.assertEqual(no_csrf.status_code, 403)

        # Invalid login with valid CSRF returns 401
        bad_login = self._post("/api/auth/login", json={
            "identifier": "unknown_user",
            "password": "WrongPassword123",
        })
        self.assertEqual(bad_login.status_code, 401)
        self.assertFalse(bad_login.get_json()["success"])

        # Empty search / suggestions handled gracefully
        empty_sugs = self.client.get("/api/suggestions?q=&live=0")
        self.assertEqual(empty_sugs.status_code, 200)
        self.assertTrue(empty_sugs.get_json()["success"])

        # Invalid pagination returns 400
        bad_page = self.client.get("/api/search?q=dune&page=notanumber")
        self.assertEqual(bad_page.status_code, 400)

        # WSGI app is importable
        import wsgi
        self.assertIsNotNone(wsgi.app)
