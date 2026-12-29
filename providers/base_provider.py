"""Base classes, bounded caching, and error types for INFOJOY content providers."""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger("infojoy.providers")


class ProviderError(RuntimeError):
    """Base error raised by content providers."""


class ProviderTimeoutError(ProviderError):
    """Raised when an upstream authorized provider times out."""


class ProviderUnavailableError(ProviderError):
    """Raised when a provider is unreachable or returns an invalid response."""


class ProviderCache:
    """Thread-safe bounded LRU + TTL cache with singleflight request coalescing."""

    def __init__(self, max_entries: int = 512, default_ttl: int = 600):
        self._lock = threading.Lock()
        self._entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._inflight_lock = threading.Lock()
        self._inflight: dict[Any, threading.Event] = {}
        self._max_entries = max(32, int(max_entries))
        self._default_ttl = max(5, int(default_ttl))
        self._hits = 0
        self._misses = 0

    def get(self, key: Any) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                self._misses += 1
                return False, None
            expires_at, value = entry
            if now >= expires_at:
                self._entries.pop(key, None)
                self._misses += 1
                return False, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, value

    def set(self, key: Any, value: Any, ttl: Optional[int] = None) -> None:
        ttl_val = self._default_ttl if ttl is None else max(1, int(ttl))
        expires_at = time.monotonic() + ttl_val
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = (expires_at, value)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get_or_load(
        self,
        key: Any,
        loader: Callable[[], Any],
        *,
        ttl: Optional[int] = None,
        wait_timeout: float = 10.0,
    ) -> Any:
        hit, val = self.get(key)
        if hit:
            return val

        with self._inflight_lock:
            event = self._inflight.get(key)
            if event is None:
                event = threading.Event()
                self._inflight[key] = event
                is_leader = True
            else:
                is_leader = False

        if not is_leader:
            event.wait(timeout=wait_timeout)
            hit2, val2 = self.get(key)
            if hit2:
                return val2
            return loader()

        try:
            result = loader()
            if result is not None:
                self.set(key, result, ttl=ttl)
            return result
        finally:
            with self._inflight_lock:
                if self._inflight.get(key) is event:
                    self._inflight.pop(key, None)
            event.set()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._hits + self._misses
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate_pct": round((self._hits / total) * 100.0, 2) if total else 0.0,
            }


class BaseContentProvider:
    """Abstract interface implemented by every authorized movie or web-series provider."""

    provider_id: str = "base"
    display_name: str = "Base Provider"
    authorized: bool = True
    supports_movies: bool = False
    supports_series: bool = False

    def list_movies(self) -> list[dict[str, Any]]:
        return []

    def get_movie(self, slug: str) -> Optional[dict[str, Any]]:
        return None

    def list_series(self) -> list[dict[str, Any]]:
        return []

    def get_series(self, slug: str) -> Optional[dict[str, Any]]:
        return None

    def search(self, query: str, *, media_type: str = "all") -> list[dict[str, Any]]:
        return []

    def health(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "authorized": self.authorized,
            "supports_movies": self.supports_movies,
            "supports_series": self.supports_series,
            "ok": True,
        }
