"""Stage 4 keeps only the numeric file id and opens the stage-5 page URL."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import processing_unit as pu


class TestStage4FileIdFlow(unittest.TestCase):
    def test_kollyview_file_id_skips_moviespage_and_opens_download_page(self):
        rg = pu.request_generator("Vrushakarma", "1080p")
        self.assertEqual(rg.base_url, "https://moviesda38.com/")
        self.assertEqual(
            rg._stage5_page_from_reference("https://view.kollyview.xyz/open/file/104773"),
            "https://movies.downloadpage.xyz/download/page/104773",
        )
        self.assertEqual(
            rg._stage5_page_from_reference("https://download.moviespage.xyz/download/file/104773"),
            "https://movies.downloadpage.xyz/download/page/104773",
        )
        self.assertIsNone(rg._stage5_page_from_reference("https://example.com/page/123"))

        stage3_html = (
            b'<html><body><div class="left">'
            b'<a href="https://view.kollyview.xyz/open/file/104773">DL</a>'
            b"</div></body></html>"
        )
        stage5_html = (
            b'<html><body><div class="dlink">'
            b'<a href="https://cdn.example/vrushakarma.mp4">Download</a>'
            b"</div></body></html>"
        )
        fetched: list[str] = []

        def fake_fetch(url):
            fetched.append(url)
            if "moviesda38.com/download/" in url:
                return stage3_html
            if url == "https://movies.downloadpage.xyz/download/page/104773":
                return stage5_html
            raise AssertionError(f"unexpected fetch {url}")

        with patch.object(pu, "validate_safe_url", return_value=(True, "")):
            with patch.object(rg, "_fetch_html", side_effect=fake_fetch):
                ok = rg.stage3("https://moviesda38.com/download/vrushakarma-2026-original-1080p-hd/")

        self.assertTrue(ok)
        self.assertEqual(rg.f_link, "https://cdn.example/vrushakarma.mp4")
        self.assertEqual(rg.link4, "https://movies.downloadpage.xyz/download/page/104773")
        self.assertNotIn("download.moviespage.xyz", " ".join(fetched))
        self.assertNotIn("view.kollyview.xyz", " ".join(fetched))

    def test_stage4_url_uses_id_without_fetching_kollyview(self):
        rg = pu.request_generator("Vrushakarma", "1080p")
        fetched: list[str] = []
        stage5_html = (
            b'<html><body><div class="dlink">'
            b'<a href="https://cdn.example/vrushakarma.mp4">Download</a>'
            b"</div></body></html>"
        )

        def fake_fetch(url):
            fetched.append(url)
            return stage5_html

        with patch.object(pu, "validate_safe_url", return_value=(True, "")):
            with patch.object(rg, "_fetch_html", side_effect=fake_fetch):
                ok = rg.stage4("https://view.kollyview.xyz/open/file/104773")

        self.assertTrue(ok)
        self.assertEqual(fetched, ["https://movies.downloadpage.xyz/download/page/104773"])
        self.assertEqual(rg.f_link, "https://cdn.example/vrushakarma.mp4")

    def test_direct_page_link_still_goes_to_stage5(self):
        rg = pu.request_generator("X", "720p")
        fetched: list[str] = []
        html3 = b'<html><body><div class="dlink"><a href="https://example.com/page/123">Download</a></div></body></html>'
        html5 = b'<html><body><div class="dlink"><a href="https://cdn.example/x.mp4">Download</a></div></body></html>'

        def fake_fetch(url):
            fetched.append(url)
            return html3 if url.endswith("/q/") else html5

        with patch.object(pu, "validate_safe_url", return_value=(True, "")):
            with patch.object(rg, "_fetch_html", side_effect=fake_fetch):
                ok = rg.stage3("https://example.com/q/")

        self.assertTrue(ok)
        self.assertEqual(fetched[1], "https://example.com/page/123")
        self.assertEqual(rg.f_link, "https://cdn.example/x.mp4")


if __name__ == "__main__":
    unittest.main()
