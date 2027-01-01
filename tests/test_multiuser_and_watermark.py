"""Tests for multi-user random individual ID isolation, ID-lock enforcement,
per-owner file storage isolation, and the Watermark Remover Studio & tools.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import index as web
from downloader import MovieDownloader
from processing_unit import rg
import storage
import video_watermark_tools as wm


class TestMultiUserRandomIdIsolation(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client_a = web.app.test_client()
        self.client_b = web.app.test_client()

    def test_each_user_gets_distinct_sticky_random_id(self):
        id_a1 = self.client_a.get("/api/session/identity").get_json()["user_id"]
        id_b1 = self.client_b.get("/api/session/identity").get_json()["user_id"]

        self.assertTrue(id_a1.startswith("ij_"))
        self.assertTrue(id_b1.startswith("ij_"))
        self.assertNotEqual(id_a1, id_b1)

        # Repeated requests by same user must stay in the exact same ID (never move)
        for path in ("/api/auth/me", "/api/csrf-token", "/api/session/identity", "/api/download_jobs"):
            res = self.client_a.get(path).get_json()
            self.assertEqual(res["user_id"], id_a1)

    def test_client_id_lock_rejects_mismatched_id_header(self):
        id_a = self.client_a.get("/api/session/identity").get_json()["user_id"]
        # Matching header works
        ok_resp = self.client_a.get("/api/download_jobs", headers={"X-Infojoy-Client-Id": id_a})
        self.assertEqual(ok_resp.status_code, 200)

        # Stale / mismatched client ID header must be rejected with 409 (never cross-contaminate)
        bad_resp = self.client_a.get("/api/download_jobs", headers={"X-Infojoy-Client-Id": "ij_other_wrong_id"})
        self.assertEqual(bad_resp.status_code, 409)
        data = bad_resp.get_json()
        self.assertEqual(data["code"], "session_id_mismatch")
        self.assertEqual(data["active_user_id"], id_a)

    def test_session_rotate_and_logout_isolate_new_user(self):
        id_1 = self.client_a.get("/api/session/identity").get_json()["user_id"]
        csrf = self.client_a.get("/api/csrf-token").get_json()["csrf_token"]

        # Without CSRF -> 403
        self.assertEqual(self.client_a.post("/api/session/new", json={}).status_code, 403)

        # With CSRF -> fresh random individual ID
        rot = self.client_a.post("/api/session/new", headers={"X-CSRF-Token": csrf}, json={})
        self.assertEqual(rot.status_code, 200)
        rot_data = rot.get_json()
        self.assertTrue(rot_data["success"])
        self.assertNotEqual(rot_data["user_id"], id_1)

        # Logout also rotates infojoy_uid so next person never sees previous user's files
        csrf2 = rot_data["csrf_token"]
        lo = self.client_a.post("/api/auth/logout", headers={"X-CSRF-Token": csrf2}, json={})
        self.assertEqual(lo.status_code, 200)
        self.assertNotEqual(lo.get_json()["user_id"], rot_data["user_id"])

    def test_per_user_downloaded_files_isolated_across_concurrent_users(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}), patch.object(web, "IS_VERCEL", False):
                web._invalidate_files_cache()

                id_a = self.client_a.get("/api/session/identity").get_json()["user_id"]
                id_b = self.client_b.get("/api/session/identity").get_json()["user_id"]

                # Simulate User A and User B downloading the exact same movie filename
                target_a = rg("Same Movie", "720p")
                dl_a = MovieDownloader(target_a, owner_id=id_a, job_id="joba")
                with open(dl_a.filepath, "wb") as f:
                    f.write(b"USER_A_VIDEO_CONTENT")

                target_b = rg("Same Movie", "720p")
                dl_b = MovieDownloader(target_b, owner_id=id_b, job_id="jobb")
                with open(dl_b.filepath, "wb") as f:
                    f.write(b"USER_B_VIDEO_CONTENT")

                self.assertNotEqual(dl_a.filepath, dl_b.filepath)

                # User B puts a second private file only in User B's folder
                only_b_path = os.path.join(dl_b.folder, "OnlyUserB (1080p).mp4")
                with open(only_b_path, "wb") as f:
                    f.write(b"SECRET_B")

                # User A lists files -> sees ONLY Same Movie (720p).mp4, NOT OnlyUserB
                jobs_a = self.client_a.get("/api/download_jobs").get_json()
                names_a = [f["name"] for f in jobs_a["files"]]
                self.assertEqual(names_a, ["Same Movie (720p).mp4"])

                # User B lists files -> sees both of User B's files
                jobs_b = self.client_b.get("/api/download_jobs").get_json()
                names_b = sorted(f["name"] for f in jobs_b["files"])
                self.assertEqual(names_b, ["OnlyUserB (1080p).mp4", "Same Movie (720p).mp4"])

                # User A gets their own bytes for Same Movie, never User B's bytes
                dl_resp_a = self.client_a.get("/download_file/Same%20Movie%20(720p).mp4")
                self.assertEqual(dl_resp_a.status_code, 200)
                self.assertEqual(dl_resp_a.data, b"USER_A_VIDEO_CONTENT")
                dl_resp_a.close()

                # User A cannot download or delete User B's private file
                self.assertEqual(self.client_a.get("/download_file/OnlyUserB%20(1080p).mp4?format=json").status_code, 404)
                del_a = self.client_a.post("/delete_file", json={"filename": "OnlyUserB (1080p).mp4"})
                self.assertEqual(del_a.status_code, 404)
                self.assertTrue(os.path.isfile(only_b_path))

                # User A deleting Same Movie only deletes User A's copy, leaving User B's intact
                del_own = self.client_a.post("/delete_file", json={"filename": "Same Movie (720p).mp4"})
                self.assertEqual(del_own.status_code, 200)
                self.assertFalse(os.path.isfile(dl_a.filepath))
                self.assertTrue(os.path.isfile(dl_b.filepath))


class TestWatermarkToolsAndStudio(unittest.TestCase):
    def setUp(self):
        web.app.config["TESTING"] = True
        self.client_a = web.app.test_client()
        self.client_b = web.app.test_client()

    def test_clamp_delogo_region_prevents_ffmpeg_border_errors(self):
        # Edge touching (0, 0) or full frame edge (1280, 720) must inset by >= 1px
        x, y, w, h = wm.clamp_delogo_region(0, 0, 1280, 720, frame_width=1280, frame_height=720)
        self.assertGreaterEqual(x, 1)
        self.assertGreaterEqual(y, 1)
        self.assertLessEqual(x + w, 1279)
        self.assertLessEqual(y + h, 719)

    def test_multi_region_and_timed_filter_builder(self):
        regions = wm.normalize_regions(
            regions=[
                {"x": 0, "y": 0, "width": 160, "height": 50, "start_time": 1.0, "end_time": 5.5},
                {"x": 1000, "y": 600, "width": 200, "height": 80},
            ],
            frame_width=1280,
            frame_height=720,
        )
        self.assertEqual(len(regions), 2)
        flt, is_complex = wm.build_removal_filter(regions, mode="delogo")
        self.assertFalse(is_complex)
        self.assertIn("delogo=x=1:y=1:w=160:h=50:enable='between(t,1.000,5.500)'", flt)
        self.assertIn("delogo=x=1000:y=600:w=200:h=80", flt)

        complex_flt, is_complex_blur = wm.build_removal_filter(regions, mode="smooth_blur", strength=6)
        self.assertTrue(is_complex_blur)
        self.assertIn("delogo=", complex_flt)
        self.assertIn("boxblur=", complex_flt)
        self.assertIn("overlay=", complex_flt)

    def test_remove_authorized_watermark_with_mocked_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "source.mp4")
            dst = os.path.join(tmp, "clean.mp4")
            with open(src, "wb") as f:
                f.write(b"source-video")

            fake_probe = wm.VideoProbeInfo(width=1280, height=720, duration=10.0, fps=30.0, has_audio=True, codec="h264")

            def _fake_run(cmd, tmp_out, final_out, **kwargs):
                with open(tmp_out, "wb") as f:
                    f.write(b"cleaned-video-bytes")
                os.replace(tmp_out, final_out)
                return final_out.stat().st_size

            with (
                patch.object(wm, "_get_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                patch.object(wm, "probe_video", return_value=fake_probe),
                patch.object(wm, "_run_ffmpeg_to_output", side_effect=_fake_run) as mock_exec,
            ):
                res = wm.remove_authorized_watermark(
                    src,
                    dst,
                    regions=[{"x": 0, "y": 650, "width": 200, "height": 70}],
                    mode="delogo",
                    authorized=True,
                )
                self.assertTrue(res.original_preserved)
                self.assertEqual(res.regions_applied, 1)
                self.assertTrue(os.path.isfile(src))
                self.assertTrue(os.path.isfile(dst))
                cmd_used = mock_exec.call_args[0][0]
                self.assertIn("-movflags", cmd_used)
                self.assertIn("+faststart", cmd_used)
                self.assertIn("-pix_fmt", cmd_used)

    def test_watermark_page_and_capabilities(self):
        r_page = self.client_a.get("/watermark")
        self.assertEqual(r_page.status_code, 200)
        self.assertEqual(r_page.headers.get("Cache-Control"), "no-store")
        html = r_page.get_data(as_text=True)
        self.assertIn("Watermark", html)
        self.assertIn("wmOverlayCanvas", html)

        r_cap = self.client_a.get("/api/watermark/capabilities")
        self.assertEqual(r_cap.status_code, 200)
        cap = r_cap.get_json()
        self.assertTrue(cap["success"])
        self.assertTrue(cap["browser_studio"])
        self.assertIn("delogo", [m["id"] for m in cap["modes"]])

    def test_watermark_api_auth_validation_and_owner_isolation(self):
        # Missing authorization -> 400
        r_unauth = self.client_a.post("/api/watermark/process", json={
            "authorized": False,
            "source_filename": "demo.mp4",
            "regions": [{"x": 10, "y": 10, "width": 100, "height": 40}],
        })
        self.assertEqual(r_unauth.status_code, 400)

        # Missing regions -> 400
        r_noreg = self.client_a.post("/api/watermark/process", json={
            "authorized": True,
            "source_filename": "demo.mp4",
            "regions": [],
        })
        self.assertEqual(r_noreg.status_code, 400)

        # When ffmpeg is available, verify full job creation & cross-user 403 isolation
        with tempfile.TemporaryDirectory() as tmp:
            wm_tmp = os.path.join(tmp, "wm_ws")
            with (
                patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmp}),
                patch.object(web, "IS_VERCEL", False),
                patch.object(web, "_WATERMARK_DIR", wm_tmp),
                patch.object(web, "is_ffmpeg_available", return_value=True),
            ):
                id_a = self.client_a.get("/api/session/identity").get_json()["user_id"]
                self.client_b.get("/api/session/identity")

                # Put a video only in User A's isolated download folder
                user_a_dir = os.path.join(tmp, storage.owner_storage_tag(id_a))
                os.makedirs(user_a_dir, exist_ok=True)
                with open(os.path.join(user_a_dir, "MyClip.mp4"), "wb") as f:
                    f.write(b"clip-bytes")

                # User B cannot use User A's file
                r_cross = self.client_b.post("/api/watermark/process", json={
                    "authorized": True,
                    "source_filename": "MyClip.mp4",
                    "regions": [{"x": 10, "y": 10, "width": 80, "height": 30}],
                })
                self.assertEqual(r_cross.status_code, 404)

                done_ev = threading.Event()

                def _fake_remove(inp, outp, **kwargs):
                    with open(outp, "wb") as fh:
                        fh.write(b"CLEAN_MP4_DATA")
                    done_ev.set()
                    return wm.WatermarkResult(
                        input_path=inp,
                        output_path=outp,
                        operation="remove_authorized_watermark",
                        original_preserved=True,
                        bytes_written=14,
                        regions_applied=1,
                        mode="delogo",
                    )

                with patch.object(web, "remove_authorized_watermark", side_effect=_fake_remove):
                    r_proc = self.client_a.post("/api/watermark/process", json={
                        "authorized": True,
                        "source_filename": "MyClip.mp4",
                        "mode": "delogo",
                        "regions": [{"x": 10, "y": 10, "width": 80, "height": 30}],
                    })
                    self.assertEqual(r_proc.status_code, 200)
                    jid = r_proc.get_json()["job_id"]
                    self.assertTrue(done_ev.wait(timeout=3.0))

                    # Wait briefly for job status update
                    for _ in range(30):
                        st = self.client_a.get(f"/api/watermark/status?job_id={jid}").get_json()["job"]
                        if not st["running"]:
                            break
                        time.sleep(0.02)

                    self.assertTrue(st["completed"])

                    # User B must get 403 on User A's watermark job status, download, cancel, delete
                    self.assertEqual(self.client_b.get(f"/api/watermark/status?job_id={jid}").status_code, 403)
                    self.assertEqual(self.client_b.get(f"/api/watermark/download/{jid}").status_code, 403)
                    self.assertEqual(self.client_b.post("/api/watermark/cancel", json={"job_id": jid}).status_code, 403)
                    self.assertEqual(self.client_b.post("/api/watermark/delete", json={"job_id": jid}).status_code, 403)

                    # User A can download their cleaned file
                    dl_clean = self.client_a.get(f"/api/watermark/download/{jid}")
                    self.assertEqual(dl_clean.status_code, 200)
                    self.assertEqual(dl_clean.data, b"CLEAN_MP4_DATA")
                    dl_clean.close()


if __name__ == "__main__":
    unittest.main()
