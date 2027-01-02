"""Regression and fairness tests for INFOJOY multi-user download scheduling."""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from download_engine.fair_scheduler import FairConnectionBudget, FairUserJobScheduler
from job_store import InMemoryJobStore, RedisJobStore, create_job_store


class TestFairUserJobScheduler(unittest.TestCase):
    def test_drr_prevents_heavy_user_starving_light_user(self):
        # Global limit = 2, per-user active = 1 so heavy user's extra jobs queue up
        sched = FairUserJobScheduler(max_global_active=2, max_user_active=1, max_user_queued=6)
        started: list[str] = []
        started_lock = threading.Lock()
        gate = threading.Event()

        def _work(label: str):
            with started_lock:
                started.append(label)
            gate.wait(timeout=2.0)

        # Heavy user submits 4 jobs; 1st starts, 2..4 queue
        for i in range(4):
            ok, _ = sched.submit("heavy", f"h_{i}", _work, f"heavy_{i}")
            self.assertTrue(ok)

        # Light user submits 1 job; must start immediately in the 2nd global slot!
        ok, state = sched.submit("light", "l_0", _work, "light_0")
        self.assertTrue(ok)
        self.assertEqual(state, "running")

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(started) < 2:
            time.sleep(0.01)

        self.assertEqual(set(started[:2]), {"heavy_0", "light_0"})
        gate.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(started) < 5:
            time.sleep(0.02)

        self.assertEqual(len(started), 5)

    def test_failed_job_releases_worker_capacity(self):
        sched = FairUserJobScheduler(max_global_active=1, max_user_active=1, max_user_queued=4)
        done = threading.Event()

        def _fail():
            raise RuntimeError("boom")

        def _ok():
            done.set()

        sched.submit("u1", "j1", _fail)
        sched.submit("u2", "j2", _ok)
        self.assertTrue(done.wait(timeout=2.0))
        time.sleep(0.05)
        st = sched.stats()
        self.assertEqual(st["global_active"], 0)
        self.assertEqual(st["total_queued"], 0)

    def test_cancel_queued_job_frees_queue(self):
        sched = FairUserJobScheduler(max_global_active=1, max_user_active=1, max_user_queued=4)
        blocker = threading.Event()
        ran_second = threading.Event()

        sched.submit("u1", "j_run", lambda: blocker.wait(timeout=2.0))
        sched.submit("u1", "j_q", lambda: ran_second.set())
        self.assertTrue(sched.cancel_queued("j_q"))
        blocker.set()
        time.sleep(0.05)
        self.assertFalse(ran_second.is_set())


class TestFairConnectionBudget(unittest.TestCase):
    def test_fair_share_by_user_not_by_job_count(self):
        budget = FairConnectionBudget(global_budget=24)
        # Heavy user has 4 jobs, light user has 1 job -> each user gets 12 streams
        for i in range(4):
            budget.register_job("heavy", f"h_{i}")
        budget.register_job("light", "l_0")

        self.assertEqual(budget.recommended_workers("heavy", 12), 3)  # 12 // 4 = 3 per job (12 total)
        self.assertEqual(budget.recommended_workers("light", 12), 12)  # 12 // 1 = 12 total

        for i in range(4):
            budget.unregister_job("heavy", f"h_{i}")
        budget.unregister_job("light", "l_0")
        self.assertEqual(budget.stats()["total_streams"], 0)

    def test_global_budget_never_exceeded_and_cancellation_releases(self):
        budget = FairConnectionBudget(global_budget=4)
        budget.register_job("u1", "j1")
        budget.register_job("u2", "j2")

        for _ in range(4):
            self.assertTrue(budget.acquire_stream("u1", "j1", timeout=0.2))
        # 5th stream must block/timeout while all 4 are held
        self.assertFalse(budget.acquire_stream("u2", "j2", timeout=0.1))

        # Cancellation check aborts wait immediately
        self.assertFalse(budget.acquire_stream("u2", "j2", cancel_check=lambda: True, timeout=5.0))

        # Unregistering j1 releases all leaked streams cleanly
        budget.unregister_job("u1", "j1")
        self.assertEqual(budget.stats()["total_streams"], 0)
        self.assertTrue(budget.acquire_stream("u2", "j2", timeout=0.2))
        budget.unregister_job("u2", "j2")


class TestJobStoreUserSlotsAndRedisFallback(unittest.TestCase):
    def test_inmemory_user_slot_claim_and_release(self):
        store = InMemoryJobStore()
        self.assertTrue(store.claim_user_slot("u1", "j1", max_slots=2))
        self.assertTrue(store.claim_user_slot("u1", "j2", max_slots=2))
        self.assertFalse(store.claim_user_slot("u1", "j3", max_slots=2))
        # Different user is isolated
        self.assertTrue(store.claim_user_slot("u2", "j4", max_slots=2))

        store.release_user_slot("u1", "j1")
        self.assertTrue(store.claim_user_slot("u1", "j3", max_slots=2))

    def test_redis_disconnection_falls_back_to_memory(self):
        store = create_job_store(redis_url="redis://127.0.0.1:6399/0")
        self.assertEqual(store.backend_name, "memory")

    def test_redis_user_slot_lua_error_graceful(self):
        fake_store = object.__new__(RedisJobStore)
        fake_store._prefix = "infojoy:job:"
        fake_store._client = MagicMock()
        fake_store._client.eval.side_effect = RuntimeError("redis down")
        # Graceful degradation when Redis temporarily disconnects
        self.assertTrue(fake_store.claim_user_slot("u1", "j1", max_slots=4))


if __name__ == "__main__":
    unittest.main()
