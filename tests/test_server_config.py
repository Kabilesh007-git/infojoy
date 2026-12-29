"""Tests for FLASK_SECRET_KEY enforcement, cross-restart session persistence, and WSGI config."""

from __future__ import annotations

import os
import sys
import unittest
import warnings
from unittest.mock import patch

from flask import Flask, jsonify, session

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web


class TestServerConfigAndSessions(unittest.TestCase):
    def test_require_secret_key_raises_when_missing(self):
        with patch.dict(os.environ, {"FLASK_SECRET_KEY": "", "INFOJOY_REQUIRE_SECRET_KEY": "1"}, clear=False):
            with self.assertRaises(RuntimeError):
                web.resolve_secret_key()

    def test_missing_secret_key_warns_safely(self):
        with patch.dict(os.environ, {"FLASK_SECRET_KEY": "", "INFOJOY_REQUIRE_SECRET_KEY": "0"}, clear=False):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                key, configured = web.resolve_secret_key()
            self.assertFalse(configured)
            self.assertTrue(len(key) >= 32)
            self.assertTrue(any(issubclass(w.category, RuntimeWarning) for w in caught))

    def test_configured_secret_key_no_warning(self):
        with patch.dict(os.environ, {"FLASK_SECRET_KEY": "test-production-secret-key-value", "INFOJOY_REQUIRE_SECRET_KEY": "1"}, clear=False):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                key, configured = web.resolve_secret_key()
            self.assertTrue(configured)
            self.assertEqual(key, "test-production-secret-key-value")
            self.assertEqual(len(caught), 0)

    def test_session_persists_across_app_restarts_with_same_secret(self):
        shared_secret = "consistent-restart-secret-0123456789abcdef"

        def make_app():
            app = Flask("restart_test")
            app.secret_key = shared_secret

            @app.route("/login")
            def _login():
                session["user_id"] = 42
                return jsonify({"ok": True})

            @app.route("/whoami")
            def _whoami():
                return jsonify({"user_id": session.get("user_id")})

            return app

        app1 = make_app()
        client1 = app1.test_client()
        login_resp = client1.get("/login")
        self.assertEqual(login_resp.status_code, 200)
        cookie_header = login_resp.headers.get("Set-Cookie", "")
        self.assertIn("session=", cookie_header)
        cookie_val = cookie_header.split("session=", 1)[1].split(";", 1)[0]

        # Simulate full process restart: brand new Flask app instance with same secret
        app2 = make_app()
        client2 = app2.test_client()
        client2.set_cookie("session", cookie_val)
        who_resp = client2.get("/whoami")
        self.assertEqual(who_resp.status_code, 200)
        self.assertEqual(who_resp.get_json()["user_id"], 42)
