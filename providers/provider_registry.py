"""Central movie provider registry with caching, deduplication, and unified search."""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from providers.base_provider import BaseContentProvider, ProviderCache
from providers.metadata_normalizer import deduplicate_media_items, paginate_items
from providers.movie_provider import TMDBMovieEnricher

logger = logging.getLogger("infojoy.providers.registry")


class ProviderRegistry:
    """Coordinates authorized movie metadata providers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._movie_providers: list[BaseContentProvider] = []
        self._cache = ProviderCache(max_entries=512, default_ttl=300)

    def register_movie_provider(self, provider: BaseContentProvider) -> None:
        if not getattr(provider, "authorized", False):
            raise ValueError(f"Refusing unauthorized provider: {getattr(provider, 'provider_id', provider)}")
        with self._lock:
            self._movie_providers.append(provider)
            self._cache.clear()

    def _all_movies(self) -> list[dict[str, Any]]:
        def _load():
            raw: list[dict[str, Any]] = []
            with self._lock:
                providers = list(self._movie_providers)
            for prov in providers:
                try:
                    raw.extend(prov.list_movies() or [])
                except Exception as exc:
                    logger.warning("Movie provider '%s' list failed: %s", prov.provider_id, exc)
            deduped = deduplicate_media_items(raw)
            deduped.sort(
                key=lambda m: (m.get("added_at") or "", m.get("year") or 0, m.get("popularity_score") or 0),
                reverse=True,
            )
            return deduped

        return self._cache.get_or_load("all_movies", _load, ttl=300) or []

    def get_movie_details(self, slug: str) -> Optional[dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        if not clean:
            return None

        def _load():
            with self._lock:
                providers = list(self._movie_providers)
            for prov in providers:
                try:
                    found = prov.get_movie(clean)
                    if found:
                        return found
                except Exception as exc:
                    logger.warning("Movie detail lookup failed in '%s': %s", prov.provider_id, exc)
            return None

        return self._cache.get_or_load(("movie_detail", clean), _load, ttl=300)

    def search_all(
        self,
        query: str,
        *,
        media_type: str = "movie",
        include_live_tmdb: bool = False,
        page: int = 1,
        per_page: int = 18,
    ) -> dict[str, Any]:
        clean_q = str(query or "").strip()
        if not clean_q:
            return paginate_items([], page=page, per_page=per_page)

        cache_key = ("search", clean_q.lower(), media_type, bool(include_live_tmdb))

        def _load():
            results: list[dict[str, Any]] = []
            with self._lock:
                m_provs = list(self._movie_providers)
            for prov in m_provs:
                if not include_live_tmdb and prov.provider_id == "tmdb_public":
                    continue
                try:
                    results.extend(prov.search(clean_q, media_type="movie") or [])
                except Exception as exc:
                    logger.warning("Search failed in '%s': %s", prov.provider_id, exc)
            return {"items": deduplicate_media_items(results)}

        found = self._cache.get_or_load(cache_key, _load, ttl=180) or {"items": []}
        return paginate_items(found["items"], page=page, per_page=per_page)

    def get_suggestions(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        needle = str(query or "").strip().lower()
        out = []
        seen = set()
        for m in self._all_movies():
            if needle and needle not in m["title"].lower():
                continue
            key = m["title"].lower()
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "title": m["title"],
                "year": m.get("year") or "",
                "poster": m.get("poster") or "",
                "source": "catalog",
                "media_type": "movie",
            })
            if len(out) >= limit:
                return out
        return out

    def health(self) -> dict[str, Any]:
        with self._lock:
            m_provs = list(self._movie_providers)
        return {
            "ok": True,
            "movie_providers": [p.health() for p in m_provs],
            "movies_count": len(self._all_movies()),
            "cache": self._cache.stats(),
        }


_DEFAULT_REGISTRY: Optional[ProviderRegistry] = None
_REGISTRY_LOCK = threading.Lock()


def get_registry() -> ProviderRegistry:
    """Return the singleton ProviderRegistry pre-wired with authorized movie providers."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        with _REGISTRY_LOCK:
            if _DEFAULT_REGISTRY is None:
                reg = ProviderRegistry()
                reg.register_movie_provider(TMDBMovieEnricher())
                _DEFAULT_REGISTRY = reg
    return _DEFAULT_REGISTRY
