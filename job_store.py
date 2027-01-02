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

    def claim_active_key(self, owner_id: str, content_key: str, job_id: str, *, ttl: int = 1800) -> str:
        """Atomically claim an active-job slot for (owner_id, content_key).

        Returns ``job_id`` if claimed, or the existing ``job_id`` if already active.
        """
        return job_id

    def release_active_key(self, owner_id: str, content_key: str, job_id: str) -> None:
        """Release the active-job slot only if still held by ``job_id``."""
        return None

    def claim_user_slot(self, owner_id: str, job_id: str, max_slots: int, *, ttl: int = 1800) -> bool:
        """Atomically claim one of ``max_slots`` concurrent download slots for ``owner_id``."""
        return True

    def release_user_slot(self, owner_id: str, job_id: str) -> None:
        """Release the concurrent download slot held by ``job_id`` for ``owner_id``."""
        return None

    def save_session(self, download_id: str, owner_id: str, session_doc: dict, *, ttl: int = 3600) -> None:
        return None

    def get_session(self, download_id: str) -> Optional[dict]:
        return None

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        return []

    def health(self) -> dict:
        return {"backend": self.backend_name, "ok": True}


class InMemoryJobStore(BaseJobStore):
    """Thread-safe in-memory store with TTL pruning (single-process deployments)."""

    backend_name = "memory"

    def __init__(self, max_entries: int = 2048):
        self._lock = threading.Lock()
        self._jobs: dict[str, tuple[float, str, dict]] = {}
        self._cancels: dict[str, float] = {}
        self._active_keys: dict[tuple[str, str], tuple[float, str]] = {}
        self._user_slots: dict[str, dict[str, float]] = {}
        self._sessions: dict[str, tuple[float, str, dict]] = {}
        self._max_entries = max(64, int(max_entries))

    def _prune_locked(self, now: float) -> None:
        expired = [jid for jid, (exp, _, _) in self._jobs.items() if now >= exp]
        for jid in expired:
            self._jobs.pop(jid, None)
            self._cancels.pop(jid, None)

        expired_keys = [k for k, (exp, _) in self._active_keys.items() if now >= exp]
        for k in expired_keys:
            self._active_keys.pop(k, None)

        for uid, slots in list(self._user_slots.items()):
            for jid, exp in list(slots.items()):
                if now >= exp:
                    slots.pop(jid, None)
            if not slots:
                self._user_slots.pop(uid, None)

        expired_sess = [did for did, (exp, _, _) in self._sessions.items() if now >= exp]
        for did in expired_sess:
            self._sessions.pop(did, None)

        if len(self._jobs) > self._max_entries:
            ordered = sorted(self._jobs.items(), key=lambda kv: kv[1][0])
            for jid, _ in ordered[: len(self._jobs) - self._max_entries]:
                self._jobs.pop(jid, None)
                self._cancels.pop(jid, None)

    def claim_active_key(self, owner_id: str, content_key: str, job_id: str, *, ttl: int = 1800) -> str:
        if not owner_id or not content_key:
            return job_id
        now = time.time()
        key = (owner_id, content_key)
        with self._lock:
            self._prune_locked(now)
            existing = self._active_keys.get(key)
            if existing and now < existing[0]:
                return existing[1]
            self._active_keys[key] = (now + max(30, int(ttl)), job_id)
            return job_id

    def release_active_key(self, owner_id: str, content_key: str, job_id: str) -> None:
        if not owner_id or not content_key:
            return
        key = (owner_id, content_key)
        with self._lock:
            existing = self._active_keys.get(key)
            if existing and existing[1] == job_id:
                self._active_keys.pop(key, None)

    def claim_user_slot(self, owner_id: str, job_id: str, max_slots: int, *, ttl: int = 1800) -> bool:
        if not owner_id or not job_id:
            return True
        now = time.time()
        limit = max(1, int(max_slots))
        exp = now + max(30, int(ttl))
        with self._lock:
            self._prune_locked(now)
            slots = self._user_slots.setdefault(owner_id, {})
            if job_id in slots:
                slots[job_id] = exp
                return True
            if len(slots) >= limit:
                return False
            slots[job_id] = exp
            return True

    def release_user_slot(self, owner_id: str, job_id: str) -> None:
        if not owner_id or not job_id:
            return
        with self._lock:
            slots = self._user_slots.get(owner_id)
            if slots is not None:
                slots.pop(job_id, None)
                if not slots:
                    self._user_slots.pop(owner_id, None)

    def save_session(self, download_id: str, owner_id: str, session_doc: dict, *, ttl: int = 3600) -> None:
        return None

    def get_session(self, download_id: str) -> Optional[dict]:
        return None

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        return []

    def health(self) -> dict:
        with self._lock:
            count = len(self._jobs)
            active = len(self._active_keys)
        return {"backend": self.backend_name, "ok": True, "entries": count, "active_keys": active}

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

    def save_session(self, download_id: str, owner_id: str, session_doc: dict, *, ttl: int = 3600) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._sessions[download_id] = (now + max(60, int(ttl)), owner_id, dict(session_doc))

    def get_session(self, download_id: str) -> Optional[dict]:
        now = time.time()
        with self._lock:
            entry = self._sessions.get(download_id)
            if not entry:
                return None
            exp, _, doc = entry
            if now >= exp:
                self._sessions.pop(download_id, None)
                return None
            return dict(doc)

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            items = [dict(doc) for _, oid, doc in self._sessions.values() if oid == owner_id]
        items.sort(key=lambda s: s.get("created_at", ""), reverse=True)
        return items[:limit]


class RedisJobStore(BaseJobStore):
    """Optional Redis-backed shared job store for multi-instance / worker deployments."""

    backend_name = "redis"

    def __init__(self, redis_url: str, key_prefix: str = "infojoy:job:"):
        import redis  # Optional dependency — only imported when Redis URL is configured

        pool = redis.ConnectionPool.from_url(
            redis_url,
            max_connections=max(16, int(os.getenv("INFOJOY_REDIS_MAX_CONNECTIONS", "64") or "64")),
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
            retry_on_timeout=True,
        )
        self._client = redis.Redis(connection_pool=pool)
        self._prefix = key_prefix

    def _job_key(self, job_id: str) -> str:
        return f"{self._prefix}{job_id}"

    def _owner_key(self, owner_id: str) -> str:
        return f"{self._prefix}owner:{owner_id}"

    def _cancel_key(self, job_id: str) -> str:
        return f"{self._prefix}cancel:{job_id}"

    def _active_key(self, owner_id: str, content_key: str) -> str:
        return f"{self._prefix}active:{owner_id}:{content_key}"

    def _user_slots_key(self, owner_id: str) -> str:
        return f"{self._prefix}user_slots:{owner_id}"

    def _session_key(self, download_id: str) -> str:
        return f"{self._prefix}session:{download_id}"

    def _session_owner_key(self, owner_id: str) -> str:
        return f"{self._prefix}session_owner:{owner_id}"

    def claim_active_key(self, owner_id: str, content_key: str, job_id: str, *, ttl: int = 1800) -> str:
        if not owner_id or not content_key:
            return job_id
        rkey = self._active_key(owner_id, content_key)
        if self._client.set(rkey, job_id, nx=True, ex=max(30, int(ttl))):
            return job_id
        existing = self._client.get(rkey)
        return existing or job_id

    def release_active_key(self, owner_id: str, content_key: str, job_id: str) -> None:
        if not owner_id or not content_key:
            return
        rkey = self._active_key(owner_id, content_key)
        # Atomic compare-and-delete via Lua so we never delete another job's claim
        lua = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
        try:
            self._client.eval(lua, 1, rkey, job_id)
        except Exception:
            pass

    def claim_user_slot(self, owner_id: str, job_id: str, max_slots: int, *, ttl: int = 1800) -> bool:
        if not owner_id or not job_id:
            return True
        skey = self._user_slots_key(owner_id)
        now = time.time()
        limit = max(1, int(max_slots))
        ttl_s = max(30, int(ttl))
        # Atomic Lua: prune expired members, allow re-entrant job_id, enforce limit
        lua = (
            "redis.call('zremrangebyscore', KEYS[1], '-inf', tonumber(ARGV[1])) "
            "if redis.call('zscore', KEYS[1], ARGV[2]) then "
            "  redis.call('zadd', KEYS[1], tonumber(ARGV[3]), ARGV[2]) "
            "  redis.call('expire', KEYS[1], tonumber(ARGV[4])) "
            "  return 1 "
            "end "
            "if redis.call('zcard', KEYS[1]) >= tonumber(ARGV[5]) then return 0 end "
            "redis.call('zadd', KEYS[1], tonumber(ARGV[3]), ARGV[2]) "
            "redis.call('expire', KEYS[1], tonumber(ARGV[4])) "
            "return 1"
        )
        try:
            res = self._client.eval(lua, 1, skey, str(now), job_id, str(now + ttl_s), str(ttl_s), str(limit))
            return int(res or 0) == 1
        except Exception:
            return True

    def release_user_slot(self, owner_id: str, job_id: str) -> None:
        if not owner_id or not job_id:
            return
        try:
            self._client.zrem(self._user_slots_key(owner_id), job_id)
        except Exception:
            pass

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
        owner_key = self._owner_key(owner_id)
        job_ids = self._client.zrevrange(owner_key, 0, max(0, limit - 1))
        if not job_ids:
            return []
        raw_values = self._client.mget([self._job_key(jid) for jid in job_ids])
        out = []
        stale_ids = []
        for jid, raw in zip(job_ids, raw_values):
            if not raw:
                stale_ids.append(jid)
                continue
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    out.append(data)
            except ValueError:
                continue
        if stale_ids:
            try:
                self._client.zrem(owner_key, *stale_ids)
            except Exception:
                pass
        return out

    def request_cancel(self, job_id: str) -> None:
        self._client.setex(self._cancel_key(job_id), 600, "1")

    def is_cancel_requested(self, job_id: str) -> bool:
        return bool(self._client.exists(self._cancel_key(job_id)))

    def save_session(self, download_id: str, owner_id: str, session_doc: dict, *, ttl: int = 3600) -> None:
        ttl = max(60, int(ttl))
        payload = json.dumps(session_doc, separators=(",", ":"))
        pipe = self._client.pipeline()
        pipe.setex(self._session_key(download_id), ttl, payload)
        pipe.zadd(self._session_owner_key(owner_id), {download_id: time.time()})
        pipe.expire(self._session_owner_key(owner_id), ttl)
        pipe.execute()

    def get_session(self, download_id: str) -> Optional[dict]:
        raw = self._client.get(self._session_key(download_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        okey = self._session_owner_key(owner_id)
        dids = self._client.zrevrange(okey, 0, max(0, limit - 1))
        if not dids:
            return []
        raw_vals = self._client.mget([self._session_key(d) for d in dids])
        out = []
        stale = []
        for did, raw in zip(dids, raw_vals):
            if not raw:
                stale.append(did)
                continue
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    out.append(data)
            except ValueError:
                continue
        if stale:
            try:
                self._client.zrem(okey, *stale)
            except Exception:
                pass
        return out

    def save_session(self, download_id: str, owner_id: str, session_doc: dict, *, ttl: int = 3600) -> None:
        return None

    def get_session(self, download_id: str) -> Optional[dict]:
        return None

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        return []

    def health(self) -> dict:
        t0 = time.perf_counter()
        try:
            ok = bool(self._client.ping())
            return {
                "backend": self.backend_name,
                "ok": ok,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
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
