"""Tests for the INFOJOY platform transformation: palette, 3D intro, /movie/<slug>, sharing, and download states."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from api import index as web


class TestPlatformTransformation(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()

    def _csrf_headers(self, client=None):
        c = client or self.client
        tok = c.get("/api/csrf-token").get_json()["csrf_token"]
        return {"X-CSRF-Token": tok}

    def test_palette_tokens_present_in_css(self):
        with open(os.path.join(web.STATIC_DIR, "css", "base.css"), "r", encoding="utf-8") as f:
            base_css = f.read()
        with open(os.path.join(web.STATIC_DIR, "css", "redesign.css"), "r", encoding="utf-8") as f:
            redesign_css = f.read()
        for token in ("#08090C", "#0D1016", "#121720", "#181F2A", "#252D3A", "#4388FF", "#8B5CF6"):
            self.assertIn(token, base_css)
            self.assertIn(token, redesign_css)
        with open(os.path.join(web.STATIC_DIR, "css", "infojoy-platform.css"), "r", encoding="utf-8") as f:
            platform_css = f.read()
        for token in ("#08090C", "#0D1016", "#121720", "#181F2A", "#252D3A", "#4388FF", "#8B5CF6"):
            self.assertIn(token, platform_css)
        for forbidden in ("#E5B95C", "#F5C451", "#C89B3C", "--accent-gold"):
            self.assertNotIn(forbidden, base_css)
            self.assertNotIn(forbidden, redesign_css)
            self.assertNotIn(forbidden, platform_css)

    def test_homepage_contains_3d_cinematic_intro_and_skip(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('id="cinemaIntro"', body)
        self.assertIn('id="skipCinemaIntro"', body)
        self.assertIn("Infinity of Joy", body)

    def test_direct_movie_links_and_404(self):
        r_ok = self.client.get("/movie/dune-part-two")
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.get_data(as_text=True)
        self.assertIn("Dune: Part Two", body)
        self.assertIn('id="copyMovieLinkBtn"', body)
        self.assertIn('id="shareMovieBtn"', body)
        self.assertIn('id="openMovieLinkBtn"', body)
        self.assertIn('id="shareModal"', body)

        self.assertEqual(self.client.get("/movie/nonexistent-movie-xyz").status_code, 404)
        self.assertEqual(self.client.get("/movie/INVALID_SLUG!").status_code, 404)
        self.assertEqual(self.client.get("/title/dune-part-two").status_code, 200)

    def test_media_cards_have_copy_share_and_open_link(self):
        resp = self.client.get("/movies")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("data-copy-link=", body)
        self.assertIn("data-share-trigger", body)
        self.assertIn("Open Link", body)

    def test_download_display_states_complete(self):
        for raw, expected in (
            ("waiting", "Waiting"),
            ("connecting", "Connecting"),
            ("downloading", "Downloading"),
            ("paused", "Paused"),
            ("completed", "Completed"),
            ("cancelled", "Cancelled"),
            ("failed", "Failed"),
        ):
            self.assertEqual(web._display_status_for(raw), expected)

    def test_download_share_link_isolation_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_storage = web._STORAGE
            with patch("storage.get_download_folder", return_value=tmpdir):
                local_storage = web.create_storage_backend()
                web._STORAGE = local_storage
                try:
                    # Initialize owner A session and create a file in owner A's dir
                    c_a = web.app.test_client()
                    me_a = c_a.get("/api/auth/me").get_json()
                    owner_a = me_a["user_id"]
                    dir_a = local_storage._folder(owner_id=owner_a)
                    os.makedirs(dir_a, exist_ok=True)
                    with open(os.path.join(dir_a, "owned.mp4"), "wb") as fh:
                        fh.write(b"VIDEO_BYTES")

                    # Owner A creates a share link
                    headers_a = self._csrf_headers(c_a)
                    r_share = c_a.post("/api/downloads/share", json={"filename": "owned.mp4"}, headers=headers_a)
                    self.assertEqual(r_share.status_code, 200)
                    share_path = r_share.get_json()["share_path"]

                    # Owner B cannot create a share link for Owner A's file
                    c_b = web.app.test_client()
                    headers_b = self._csrf_headers(c_b)
                    r_b = c_b.post("/api/downloads/share", json={"filename": "owned.mp4"}, headers=headers_b)
                    self.assertEqual(r_b.status_code, 404)

                    # Valid share link downloads the file
                    r_dl = c_b.get(share_path)
                    self.assertEqual(r_dl.status_code, 200)
                    self.assertEqual(r_dl.data, b"VIDEO_BYTES")
                    r_dl.close()

                    # Expired share token returns 410
                    expired_tok = web._encode_state(
                        {"fn": "owned.mp4", "oid": owner_a, "exp": 1},
                        kind="download_share",
                    )
                    r_exp = c_b.get(f"/shared/{expired_tok}")
                    self.assertEqual(r_exp.status_code, 410)
                finally:
                    web._STORAGE = orig_storage


if __name__ == "__main__":
    unittest.main()
