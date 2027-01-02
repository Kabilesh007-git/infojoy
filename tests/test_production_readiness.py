"""Production-readiness tests for multi-instance coordination, failure recovery, and resource cleanup."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import downloader as dl_mod
import security
from download_engine.fair_scheduler import FairUserJobScheduler, get_fair_connection_budget
from job_store import BaseJobStore, InMemoryJobStore, RedisJobStore


class _FakeSharedRedisBackend(BaseJobStore):
    """Simulates a shared Redis server accessed by two independent Flask/worker instances."""

    backend_name = "redis-sim"

    def __init__(self):
        self._inner = InMemoryJobStore()

    def save_snapshot(self, job_id, owner_id, snapshot, *, ttl=600):
        return self._inner.save_snapshot(job_id, owner_id, snapshot, ttl=ttl)

    def get_snapshot(self, job_id):
        return self._inner.get_snapshot(job_id)

    def list_owner_snapshots(self, owner_id, limit=20):
        return self._inner.list_owner_snapshots(owner_id, limit=limit)

    def request_cancel(self, job_id):
        return self._inner.request_cancel(job_id)

    def is_cancel_requested(self, job_id):
        return self._inner.is_cancel_requested(job_id)

    def claim_active_key(self, owner_id, content_key, job_id, *, ttl=1800):
        return self._inner.claim_active_key(owner_id, content_key, job_id, ttl=ttl)

    def release_active_key(self, owner_id, content_key, job_id):
        return self._inner.release_active_key(owner_id, content_key, job_id)

    def claim_user_slot(self, owner_id, job_id, max_slots, *, ttl=1800):
        return self._inner.claim_user_slot(owner_id, job_id, max_slots, ttl=ttl)

    def release_user_slot(self, owner_id, job_id):
        return self._inner.release_user_slot(owner_id, job_id)


class TestMultiInstanceAndFailureRecovery(unittest.TestCase):
    def test_cross_instance_dedup_cancel_and_restart_lookup(self):
        shared_redis = _FakeSharedRedisBackend()
        # Instance A claims job_a
        self.assertEqual(shared_redis.claim_active_key("u1", "movie::1::1080p", "job_a"), "job_a")
        # Instance B sees existing job_a and does not launch duplicate
        self.assertEqual(shared_redis.claim_active_key("u1", "movie::1::1080p", "job_b"), "job_a")

        # Instance A saves snapshot; Instance B (or restarted Instance A) reads it
        shared_redis.save_snapshot("job_a", "u1", {"job_id": "job_a", "status": "downloading", "running": True, "_owner_id": "u1"})
        snap = shared_redis.get_snapshot("job_a")
        self.assertIsNotNone(snap)
        self.assertEqual(snap["status"], "downloading")

        # Instance B requests cancel; Instance A sees it
        shared_redis.request_cancel("job_a")
        self.assertTrue(shared_redis.is_cancel_requested("job_a"))

    def test_expired_job_pruning(self):
        store = InMemoryJobStore()
        store.save_snapshot("j_exp", "u1", {"job_id": "j_exp", "status": "completed"}, ttl=30)
        # Force expiration
        exp, oid, snap = store._jobs["j_exp"]
        store._jobs["j_exp"] = (time.time() - 1.0, oid, snap)
        self.assertIsNone(store.get_snapshot("j_exp"))

    def test_worker_crash_and_network_interruption_release_all_resources(self):
        class _FlakyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", "1048576")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                self.send_response(500)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        budget = get_fair_connection_budget()
        before_streams = budget.stats()["total_streams"]

        try:
            with tempfile.TemporaryDirectory() as tmpdir, \
                 patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
                 patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
                 patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):
                target = SimpleNamespace(
                    f_link=f"http://127.0.0.1:{srv.server_address[1]}/broken.mp4",
                    movie_name="Broken",
                    quality="1080p",
                    details={"Movie": "Broken"},
                )
                dl = dl_mod.MovieDownloader(target, owner_id="u_err", job_id="j_err")
                status_data = {}
                with self.assertRaises(Exception):
                    dl.download(status_data, threading.Lock())
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(budget.stats()["total_streams"], before_streams)

    def test_scheduler_releases_on_worker_exception(self):
        sched = FairUserJobScheduler(max_global_active=1, max_user_active=1)
        ran = threading.Event()

        def _crash():
            raise ValueError("worker crashed")

        sched.submit("u1", "j1", _crash)
        sched.submit("u2", "j2", lambda: ran.set())
        self.assertTrue(ran.wait(timeout=2.0))
        time.sleep(0.05)
        self.assertEqual(sched.stats()["global_active"], 0)


if __name__ == "__main__":
    unittest.main()
