"""Shared movie metadata schema and non-destructive merge helpers."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

from logging_utils import get_logger, log_event

logger = get_logger("infojoy.metadata_resolver")


@dataclass
class MovieMetadata:
    """Canonical movie metadata preserved across all five pipeline stages."""

    name: str | None = None
    original_name: str | None = None
    year: int | None = None
    language: str | None = None
    genre: list[str] = field(default_factory=list)
    movie_type: str | None = None
    imdb_rating: float | str | None = None
    tmdb_rating: float | str | None = None
    director: str | None = None
    cast: list[str] = field(default_factory=list)
    runtime: str | None = None
    release_date: str | None = None
    country: str | None = None
    quality: str | None = None
    resolution: str | None = None
    file_format: str | None = None
    file_size: int | None = None
    rating: float | str | None = None
    poster_url: str | None = None
    backdrop_url: str | None = None
    description: str | None = None
    source_page_title: str | None = None

    def merge(self, updates: dict[str, Any] | None) -> "MovieMetadata":
        """Merge non-empty fields without overwriting already-collected metadata."""
        if not updates:
            return self
        for key, val in updates.items():
            if not hasattr(self, key):
                continue
            if val is None or val == "" or val == []:
                continue
            current = getattr(self, key)
            if current is None or current == "" or current == []:
                if key == "year":
                    try:
                        setattr(self, key, int(str(val).strip()[:4]))
                    except (TypeError, ValueError):
                        pass
                elif key in ("genre", "cast") and isinstance(val, str):
                    items = [x.strip() for x in val.split(",") if x.strip()]
                    if items:
                        setattr(self, key, items)
                else:
                    setattr(self, key, val)
        if updates:
            log_event(
                logger,
                logging.DEBUG,
                "METADATA",
                "MOVIE_META",
                "Merged movie metadata | name=%s | year=%s | quality=%s | format=%s | size=%s",
                self.name or "Unknown",
                self.year or "Unknown",
                self.quality or "Unknown",
                self.file_format or "Unknown",
                self.file_size if self.file_size is not None else "Unknown",
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_movie_fields_from_meta(meta: dict[str, str], title: str = "") -> dict[str, Any]:
    """Extract normalized movie metadata fields from HTML meta tags without inventing values."""
    out: dict[str, Any] = {}
    if title:
        out["source_page_title"] = title
        out["name"] = meta.get("og:title") or title
    elif meta.get("og:title"):
        out["name"] = meta["og:title"]

    mapping = {
        "infojoy:movie_name": "name",
        "infojoy:original_name": "original_name",
        "infojoy:year": "year",
        "infojoy:language": "language",
        "infojoy:genre": "genre",
        "infojoy:movie_type": "movie_type",
        "infojoy:imdb_rating": "imdb_rating",
        "infojoy:tmdb_rating": "tmdb_rating",
        "infojoy:director": "director",
        "infojoy:cast": "cast",
        "infojoy:runtime": "runtime",
        "infojoy:release_date": "release_date",
        "infojoy:country": "country",
        "infojoy:quality": "quality",
        "infojoy:resolution": "resolution",
        "infojoy:file_format": "file_format",
        "og:description": "description",
        "description": "description",
        "og:image": "poster_url",
        "infojoy:backdrop": "backdrop_url",
    }
    for meta_key, field_name in mapping.items():
        val = meta.get(meta_key)
        if val:
            out.setdefault(field_name, val)
    return out
