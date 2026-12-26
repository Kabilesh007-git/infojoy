"""Pluggable download job-state store for INFOJOY.

Architecture:
    * Single-process / dedicated WSGI (Waitress on Windows, Gunicorn ``-w 1 --threads 64``
      on Linux): uses ``InMemoryJobStore`` with zero external dependencies.
    * Multi-instance / serverless deployments (e.g., Vercel + external worker):
      set ``INFOJOY_REDIS_URL`` (or ``REDIS_URL``) and install the optional ``redis``
      package to enable ``RedisJobStore`` so independent web instances and background
      workers share job status, cancellation flags, and ownership metadata.

If Redis is configured but unavailable or not installed, ``create_job_store()`` logs a
warning and falls back safely to ``InMemoryJobStore`` so local execution never breaks.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Optional

logger = logging.getLogger("infojoy.job_store")


class BaseJobStore:
    """Minimal interface for persisting download job snapshots across workers."""

    backend_name = "base"

    def save_snapshot(self, job_id: str, owner_id: str, snapshot: dict, *, ttl: int = 600) -> None:
        raise NotImplementedError

    def get_snapshot(self, job_id: str) -> Optional[dict]:
        raise NotImplementedError

    def list_owner_snapshots(self, owner_id: str, limit: int = 20) -> list[dict]:
        raise NotImplementedError

    def request_cancel(self, job_id: str) -> None:
        raise NotImplementedError

    def is_cancel_requested(self, job_id: str) -> bool:
        raise NotImplementedError

    def health(self) -> dict:
        return {"backend": self.backend_name, "ok": True}


class InMemoryJobStore(BaseJobStore):
    """Thread-safe in-memory store with TTL pruning (single-process deployments)."""

    backend_name = "memory"

    def __init__(self, max_entries: int = 2048):
        self._lock = threading.Lock()
        self._jobs: dict[str, tuple[float, str, dict]] = {}
        self._cancels: dict[str, float] = {}
        self._max_entries = max(64, int(max_entries))

    def _prune_locked(self, now: float) -> None:
        expired = [jid for jid, (exp, _, _) in self._jobs.items() if now >= exp]
        for jid in expired:
            self._jobs.pop(jid, None)
            self._cancels.pop(jid, None)

        if len(self._jobs) > self._max_entries:
            ordered = sorted(self._jobs.items(), key=lambda kv: kv[1][0])
            for jid, _ in ordered[: len(self._jobs) - self._max_entries]:
                self._jobs.pop(jid, None)
                self._cancels.pop(jid, None)

    def save_snapshot(self, job_id: str, owner_id: str, snapshot: dict, *, ttl: int = 600) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._jobs[job_id] = (now + max(30, int(ttl)), owner_id, dict(snapshot))

    def get_snapshot(self, job_id: str) -> Optional[dict]:
        now = time.time()
        with self._lock:
            entry = self._jobs.get(job_id)
            if not entry:
                return None
            exp, _, snap = entry
            if now >= exp:
                self._jobs.pop(job_id, None)
                return None
            return dict(snap)

    def list_owner_snapshots(self, owner_id: str, limit: int = 20) -> list[dict]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            items = [dict(snap) for _, oid, snap in self._jobs.values() if oid == owner_id]
        items.sort(key=lambda s: float(s.get("_updated_at", 0.0)), reverse=True)
        return items[:limit]

    def request_cancel(self, job_id: str) -> None:
        with self._lock:
            self._cancels[job_id] = time.time() + 600

    def is_cancel_requested(self, job_id: str) -> bool:
        now = time.time()
        with self._lock:
            exp = self._cancels.get(job_id)
            if exp is None:
                return False
            if now >= exp:
                self._cancels.pop(job_id, None)
                return False
            return True


class RedisJobStore(BaseJobStore):
    """Optional Redis-backed shared job store for multi-instance / worker deployments."""

    backend_name = "redis"

    def __init__(self, redis_url: str, key_prefix: str = "infojoy:job:"):
        import redis  # Optional dependency — only imported when Redis URL is configured

        self._client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
        self._prefix = key_prefix

    def _job_key(self, job_id: str) -> str:
        return f"{self._prefix}{job_id}"

    def _owner_key(self, owner_id: str) -> str:
        return f"{self._prefix}owner:{owner_id}"

    def _cancel_key(self, job_id: str) -> str:
        return f"{self._prefix}cancel:{job_id}"

    def save_snapshot(self, job_id: str, owner_id: str, snapshot: dict, *, ttl: int = 600) -> None:
        ttl = max(30, int(ttl))
        payload = json.dumps(snapshot, separators=(",", ":"))
        pipe = self._client.pipeline()
        pipe.setex(self._job_key(job_id), ttl, payload)
        pipe.zadd(self._owner_key(owner_id), {job_id: time.time()})
        pipe.expire(self._owner_key(owner_id), ttl)
        pipe.execute()

    def get_snapshot(self, job_id: str) -> Optional[dict]:
        raw = self._client.get(self._job_key(job_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def list_owner_snapshots(self, owner_id: str, limit: int = 20) -> list[dict]:
        job_ids = self._client.zrevrange(self._owner_key(owner_id), 0, max(0, limit - 1))
        if not job_ids:
            return []
        raw_values = self._client.mget([self._job_key(jid) for jid in job_ids])
        out = []
        for raw in raw_values:
            if not raw:
                continue
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    out.append(data)
            except ValueError:
                continue
        return out

    def request_cancel(self, job_id: str) -> None:
        self._client.setex(self._cancel_key(job_id), 600, "1")

    def is_cancel_requested(self, job_id: str) -> bool:
        return bool(self._client.exists(self._cancel_key(job_id)))

    def health(self) -> dict:
        try:
            ok = bool(self._client.ping())
            return {"backend": self.backend_name, "ok": ok}
        except Exception as exc:
            return {"backend": self.backend_name, "ok": False, "error": str(exc)}


def create_job_store(redis_url: Optional[str] = None) -> BaseJobStore:
    """Create a RedisJobStore when configured and reachable; otherwise InMemoryJobStore."""
    url = (redis_url if redis_url is not None else (os.getenv("INFOJOY_REDIS_URL") or os.getenv("REDIS_URL") or "")).strip()
    if not url:
        return InMemoryJobStore()

    try:
        store = RedisJobStore(url)
        status = store.health()
        if status.get("ok"):
            logger.info("Using RedisJobStore for shared download state.")
            return store
        logger.warning("Redis ping failed (%s); falling back to InMemoryJobStore.", status.get("error"))
    except ImportError:
        logger.warning("INFOJOY_REDIS_URL is set, but optional package 'redis' is not installed; falling back to InMemoryJobStore.")
    except Exception as exc:
        logger.warning("Could not initialize RedisJobStore (%s); falling back to InMemoryJobStore.", exc)

    return InMemoryJobStore()
