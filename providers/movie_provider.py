"""Movie metadata providers for INFOJOY (TMDB enrichment & general movie discovery)."""

from __future__ import annotations

import logging
import os
from typing import Any

from extract import ExtractBG
from providers.base_provider import BaseContentProvider, ProviderCache
from providers.metadata_normalizer import normalize_movie

logger = logging.getLogger("infojoy.providers.movies")


class TMDBMovieEnricher(BaseContentProvider):
    """Live TMDB metadata lookup provider using ExtractBG with caching & timeouts."""

    provider_id = "tmdb_public"
    display_name = "TMDB Public Metadata"
    authorized = True
    supports_movies = True

    def __init__(self):
        self._cache = ProviderCache(max_entries=256, default_ttl=1800)
        self._enabled = os.getenv("INFOJOY_ENABLE_LIVE_TMDB", "1") != "0"

    def search(self, query: str, *, media_type: str = "all") -> list[dict[str, Any]]:
        if not self._enabled or media_type not in ("all", "movie"):
            return []
        clean_q = str(query or "").strip()
        if len(clean_q) < 2:
            return []

        def _load():
            try:
                extractor = ExtractBG(clean_q)
                cards = extractor.prefetch_search() or []
                results = []
                for card in cards[:6]:
                    titles = card.get("titles") or []
                    title = str(titles[0]).strip() if titles else ""
                    if not title:
                        continue
                    href = str(card.get("href") or "")
                    tmdb_url = f"https://www.themoviedb.org{href}" if href.startswith("/") else href
                    results.append(
                        normalize_movie(
                            {
                                "title": title,
                                "year": card.get("year"),
                                "poster": card.get("poster"),
                                "description": card.get("overview") or "Metadata provided by TMDB.",
                                "language": "English",
                                "categories": ["popular"],
                                "streaming_available": bool(tmdb_url),
                                "streaming_providers": (
                                    [{"name": "TMDB Where to Watch", "type": "Official Guide", "url": tmdb_url}]
                                    if tmdb_url
                                    else []
                                ),
                            },
                            provider_id=self.provider_id,
                        )
                    )
                return results
            except Exception as exc:
                logger.debug("TMDB live search skipped for '%s': %s", clean_q, exc)
                return []

        return self._cache.get_or_load(("tmdb_search", clean_q.lower()), _load, ttl=900) or []
