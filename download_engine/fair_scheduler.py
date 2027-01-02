"""Fair multi-user job scheduling and dynamic HTTP connection budgeting for INFOJOY.

Provides two complementary layers of fairness:
1. ``FairUserJobScheduler``: Deficit Round-Robin (DRR) job dispatcher over a
   bounded ``ThreadPoolExecutor``. Prevents any single user from monopolising
   worker threads or starving other users' queued downloads.
2. ``FairConnectionBudget``: Three-tier (global -> per-user -> per-job) dynamic
   stream slot allocator. Divides ``GLOBAL_STREAM_BUDGET`` fairly across active
   *users* (not active *jobs*), rebalances dynamically at segment boundaries,
   and wakes waiting users in round-robin order so no user can starve another.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("infojoy.fair_scheduler")


@dataclass
class _QueuedJob:
    job_id: str
    owner_id: str
    fn: Callable[..., None]
    args: tuple
    kwargs: dict
    enqueued_at: float = field(default_factory=time.monotonic)
    cancelled: bool = False


class FairUserJobScheduler:
    """Deficit Round-Robin (DRR) multi-user job scheduler with bounded worker pool."""

    def __init__(
        self,
        *,
        max_global_active: int = 24,
        max_user_active: int = 4,
        max_user_queued: int = 8,
        quantum: float = 1.0,
        thread_name_prefix: str = "infojoy-dl-worker",
    ) -> None:
        self.max_global_active = max(1, int(max_global_active))
        self.max_user_active = max(1, int(max_user_active))
        self.max_user_queued = max(1, int(max_user_queued))
        self.quantum = max(0.1, float(quantum))

        self._executor = ThreadPoolExecutor(
            max_workers=self.max_global_active,
            thread_name_prefix=thread_name_prefix,
        )
        self._lock = threading.Lock()
        self._user_queues: dict[str, deque[_QueuedJob]] = {}
        self._user_order: deque[str] = deque()
        self._user_deficits: dict[str, float] = {}
        self._user_active: dict[str, int] = {}
        self._active_jobs: dict[str, str] = {}  # job_id -> owner_id
        self._queued_index: dict[str, _QueuedJob] = {}

    def submit(
        self,
        owner_id: str,
        job_id: str,
        fn: Callable[..., None],
        *args,
        **kwargs,
    ) -> tuple[bool, str]:
        """Enqueue a job for fair DRR dispatch.

        Returns ``(accepted, state)`` where ``state`` is ``"running"``,
        ``"queued"``, or ``"rejected"``.
        """
        uid = str(owner_id or "anonymous")
        with self._lock:
            if job_id in self._active_jobs or job_id in self._queued_index:
                return True, "queued"

            q = self._user_queues.get(uid)
            if q is not None and len(q) >= self.max_user_queued:
                return False, "rejected"

            item = _QueuedJob(
                job_id=job_id,
                owner_id=uid,
                fn=fn,
                args=args,
                kwargs=kwargs,
            )
            if q is None:
                q = deque()
                self._user_queues[uid] = q
                self._user_order.append(uid)
                self._user_deficits.setdefault(uid, 0.0)
            q.append(item)
            self._queued_index[job_id] = item

            dispatched = self._dispatch_locked()
            state = "running" if job_id in self._active_jobs else "queued"
            if dispatched:
                logger.debug("DRR dispatched %d job(s); latest=%s state=%s", dispatched, job_id[:8], state)
            return True, state

    def cancel_queued(self, job_id: str) -> bool:
        """Remove a job from the pending queue before it starts. Returns True if removed."""
        with self._lock:
            item = self._queued_index.pop(job_id, None)
            if item is None:
                return False
            item.cancelled = True
            q = self._user_queues.get(item.owner_id)
            if q:
                try:
                    q.remove(item)
                except ValueError:
                    pass
                if not q:
                    self._cleanup_empty_user_locked(item.owner_id)
            return True

    def release_job(self, owner_id: str, job_id: str) -> None:
        """Release an active job slot and immediately dispatch the next fair job."""
        uid = str(owner_id or "anonymous")
        with self._lock:
            removed_owner = self._active_jobs.pop(job_id, None)
            target_uid = removed_owner or uid
            if target_uid in self._user_active:
                self._user_active[target_uid] = max(0, self._user_active[target_uid] - 1)
                if self._user_active[target_uid] == 0 and target_uid not in self._user_queues:
                    self._user_active.pop(target_uid, None)
            self._dispatch_locked()

    def _cleanup_empty_user_locked(self, uid: str) -> None:
        q = self._user_queues.get(uid)
        if q is not None and not q:
            self._user_queues.pop(uid, None)
            self._user_deficits.pop(uid, None)
            try:
                self._user_order.remove(uid)
            except ValueError:
                pass

    def _dispatch_locked(self) -> int:
        dispatched = 0
        if not self._user_order:
            return 0

        # Bound scan to avoid infinite loops when all queued users are at max_user_active
        max_rounds = len(self._user_order) * 2
        rounds = 0
        while len(self._active_jobs) < self.max_global_active and self._user_order and rounds < max_rounds:
            rounds += 1
            uid = self._user_order.popleft()
            q = self._user_queues.get(uid)
            if not q:
                self._user_queues.pop(uid, None)
                self._user_deficits.pop(uid, None)
                continue

            user_act = self._user_active.get(uid, 0)
            if user_act >= self.max_user_active:
                self._user_order.append(uid)
                continue

            self._user_deficits[uid] = min(2.0, self._user_deficits.get(uid, 0.0) + self.quantum)
            if self._user_deficits[uid] >= 1.0:
                item = q.popleft()
                self._queued_index.pop(item.job_id, None)
                self._user_deficits[uid] -= 1.0

                if not item.cancelled:
                    self._active_jobs[item.job_id] = uid
                    self._user_active[uid] = user_act + 1
                    dispatched += 1
                    self._executor.submit(self._run_and_release, item)

            if q:
                self._user_order.append(uid)
            else:
                self._cleanup_empty_user_locked(uid)

        return dispatched

    def _run_and_release(self, item: _QueuedJob) -> None:
        try:
            item.fn(*item.args, **item.kwargs)
        finally:
            self.release_job(item.owner_id, item.job_id)

    def stats(self) -> dict:
        with self._lock:
            queued_by_user = {u: len(q) for u, q in self._user_queues.items() if q}
            active_by_user = {u: c for u, c in self._user_active.items() if c > 0}
            return {
                "max_global_active": self.max_global_active,
                "max_user_active": self.max_user_active,
                "global_active": len(self._active_jobs),
                "total_queued": len(self._queued_index),
                "active_users": len(active_by_user),
                "active_by_user": active_by_user,
                "queued_by_user": queued_by_user,
            }


class FairConnectionBudget:
    """Three-tier (global -> per-user -> per-job) dynamic HTTP stream allocator.

    Ensures:
    - Total concurrent HTTP streams never exceed ``global_budget``.
    - Each active user receives a fair share ``global_budget // active_users``.
    - A user with 4 active jobs shares their user budget across those 4 jobs
      instead of multiplying their share by 4x at the expense of other users.
    - When ``active_users > global_budget``, waiting users are served in
      round-robin order so every user makes steady progress without starvation.
    """

    def __init__(self, global_budget: Optional[int] = None) -> None:
        env_budget = int(os.getenv("INFOJOY_GLOBAL_STREAM_BUDGET", "24") or "24")
        self.global_budget = max(4, int(global_budget if global_budget is not None else env_budget))
        self._cond = threading.Condition()
        self._active_jobs: dict[str, str] = {}        # job_id -> owner_id
        self._user_jobs: dict[str, set[str]] = {}     # owner_id -> set(job_id)
        self._user_streams: dict[str, int] = {}       # owner_id -> active stream count
        self._job_streams: dict[str, int] = {}        # job_id -> active stream count
        self._waiting_users: dict[str, int] = {}      # owner_id -> waiting thread count
        self._total_streams: int = 0
        self._peak_total_streams: int = 0
        self._leaked_streams_reclaimed: int = 0

    def register_job(self, owner_id: str, job_id: str) -> None:
        uid = str(owner_id or "anonymous")
        jid = str(job_id or f"anon_{threading.get_ident()}")
        with self._cond:
            self._active_jobs[jid] = uid
            self._user_jobs.setdefault(uid, set()).add(jid)
            self._user_streams.setdefault(uid, 0)
            self._job_streams.setdefault(jid, 0)
            self._cond.notify_all()

    def unregister_job(self, owner_id: str, job_id: str) -> None:
        uid = str(owner_id or "anonymous")
        jid = str(job_id or f"anon_{threading.get_ident()}")
        with self._cond:
            leaked = self._job_streams.pop(jid, 0)
            if leaked > 0:
                self._total_streams = max(0, self._total_streams - leaked)
                self._leaked_streams_reclaimed += leaked
                if uid in self._user_streams:
                    self._user_streams[uid] = max(0, self._user_streams[uid] - leaked)
            self._active_jobs.pop(jid, None)
            jobs = self._user_jobs.get(uid)
            if jobs is not None:
                jobs.discard(jid)
                if not jobs:
                    self._user_jobs.pop(uid, None)
                    if self._user_streams.get(uid, 0) == 0:
                        self._user_streams.pop(uid, None)
            self._cond.notify_all()

    def _user_fair_cap_locked(self, uid: str) -> int:
        active_users = max(1, len(self._user_jobs))
        if active_users == 1:
            return self.global_budget
        # Fair share per active user; always at least 1 stream
        return max(1, self.global_budget // active_users)

    def recommended_workers(self, owner_id: str, base_workers: int) -> int:
        """Compute current per-job worker count based on active *users* (not jobs)."""
        uid = str(owner_id or "anonymous")
        with self._cond:
            active_users = max(1, len(self._user_jobs))
            user_jobs = max(1, len(self._user_jobs.get(uid, ())))
            if active_users == 1 and user_jobs == 1:
                return max(1, min(base_workers, self.global_budget))
            user_share = max(1, self.global_budget // active_users)
            per_job_share = max(1, user_share // user_jobs)
            return max(1, min(base_workers, per_job_share))

    def acquire_stream(
        self,
        owner_id: str,
        job_id: str,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
        timeout: float = 30.0,
    ) -> bool:
        """Acquire one HTTP stream slot subject to global and per-user fair budgets."""
        uid = str(owner_id or "anonymous")
        jid = str(job_id or f"anon_{threading.get_ident()}")
        deadline = time.monotonic() + max(0.5, float(timeout))

        with self._cond:
            if jid not in self._active_jobs:
                self._active_jobs[jid] = uid
                self._user_jobs.setdefault(uid, set()).add(jid)
                self._user_streams.setdefault(uid, 0)
                self._job_streams.setdefault(jid, 0)

            self._waiting_users[uid] = self._waiting_users.get(uid, 0) + 1
            try:
                while True:
                    if cancel_check is not None and cancel_check():
                        return False

                    user_cap = self._user_fair_cap_locked(uid)
                    cur_user_streams = self._user_streams.get(uid, 0)

                    # Water-filling fairness: never take an extra stream if another waiting
                    # user currently has fewer active streams than we do.
                    waiting_with_fewer = any(
                        other_uid != uid
                        and cnt > 0
                        and self._user_streams.get(other_uid, 0) < cur_user_streams
                        for other_uid, cnt in self._waiting_users.items()
                    )
                    other_under_cap = any(
                        other_uid != uid
                        and (self._waiting_users.get(other_uid, 0) > 0 or self._user_streams.get(other_uid, 0) > 0)
                        and self._user_streams.get(other_uid, 0) < self._user_fair_cap_locked(other_uid)
                        for other_uid in self._user_jobs
                    )
                    can_take = (
                        self._total_streams < self.global_budget
                        and not waiting_with_fewer
                        and (cur_user_streams < user_cap or not other_under_cap)
                    )

                    if can_take:
                        self._total_streams += 1
                        if self._total_streams > self._peak_total_streams:
                            self._peak_total_streams = self._total_streams
                        self._user_streams[uid] = cur_user_streams + 1
                        self._job_streams[jid] = self._job_streams.get(jid, 0) + 1
                        return True

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=min(0.02, remaining))
            finally:
                w = self._waiting_users.get(uid, 0) - 1
                if w <= 0:
                    self._waiting_users.pop(uid, None)
                else:
                    self._waiting_users[uid] = w

    def release_stream(self, owner_id: str, job_id: str) -> None:
        uid = str(owner_id or "anonymous")
        jid = str(job_id or f"anon_{threading.get_ident()}")
        with self._cond:
            if self._job_streams.get(jid, 0) > 0:
                self._job_streams[jid] -= 1
            if self._user_streams.get(uid, 0) > 0:
                self._user_streams[uid] -= 1
            if self._total_streams > 0:
                self._total_streams -= 1
            self._cond.notify_all()

    def reset_peak(self) -> None:
        with self._cond:
            self._peak_total_streams = self._total_streams

    def stats(self) -> dict:
        with self._cond:
            return {
                "global_budget": self.global_budget,
                "total_streams": self._total_streams,
                "peak_total_streams": self._peak_total_streams,
                "leaked_streams_reclaimed": self._leaked_streams_reclaimed,
                "active_users": len(self._user_jobs),
                "active_jobs": len(self._active_jobs),
                "streams_by_user": dict(self._user_streams),
            }


_GLOBAL_CONNECTION_BUDGET = FairConnectionBudget()


def get_fair_connection_budget() -> FairConnectionBudget:
    """Return the process-wide FairConnectionBudget singleton."""
    return _GLOBAL_CONNECTION_BUDGET
