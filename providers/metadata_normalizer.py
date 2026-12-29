"""Metadata normalization, validation, deduplication, and pagination for INFOJOY providers."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Optional

from security import validate_safe_url

_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_TITLE_KEY = re.compile(r"[^a-z0-9]")

_QUALITY_TIER_MAP = (
    (("2160", "4k", "uhd"), "ULTRA HD"),
    (("1080", "fhd", "full hd"), "FULL HD"),
    (("720", "hd"), "HD READY"),
    (("480", "360", "sd"), "STANDARD"),
)


def slugify(text: str) -> str:
    """Return a clean lowercase URL slug."""
    cleaned = _RE_NON_ALNUM.sub("-", str(text or "").strip().lower()).strip("-")
    return cleaned or "item"


def canonical_title_key(title: str) -> str:
    """Return a compact alphanumeric title key used for duplicate detection."""
    return _RE_TITLE_KEY.sub("", str(title or "").strip().lower())


def _safe_public_url(url: Any) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    ok, _ = validate_safe_url(cleaned, resolve_dns=False)
    return cleaned if ok else None


def _quality_tier(label: str) -> str:
    low = str(label or "").lower()
    for tokens, tier in _QUALITY_TIER_MAP:
        if any(tok in low for tok in tokens):
            return tier
    return "FORMAT"


def _normalize_rating(raw_rating: Any) -> tuple[Optional[float], Optional[str]]:
    if raw_rating is None or raw_rating == "":
        return None, None
    try:
        val = float(str(raw_rating).split("/", 1)[0].strip())
    except (ValueError, TypeError):
        return None, None
    if val <= 0 or val > 10:
        return None, None
    rounded = round(val, 1)
    return rounded, f"{rounded:.1f}/10"


def _normalize_str_list(value: Any, *, fallback: Optional[list[str]] = None) -> list[str]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part).strip() for part in value if str(part).strip()]
    else:
        items = []
    if not items and fallback:
        return list(fallback)
    seen = set()
    out = []
    for item in items:
        low = item.lower()
        if low not in seen:
            seen.add(low)
            out.append(item)
    return out


def normalize_quality_options(raw_qualities: Any) -> list[dict[str, Any]]:
    """Normalize quality/edition options while enforcing URL safety on authorized downloads."""
    if not isinstance(raw_qualities, list):
        return []
    out = []
    seen_labels = set()
    for item in raw_qualities:
        if isinstance(item, str):
            label = item.strip()
            size = ""
            download_url = None
            authorized_download = False
            codec = ""
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("quality") or "").strip()
            size = str(item.get("size") or "").strip()
            authorized_download = bool(item.get("authorized_download"))
            download_url = _safe_public_url(item.get("download_url")) if authorized_download else None
            if not download_url:
                authorized_download = False
            codec = str(item.get("codec") or "").strip()
        else:
            continue
        if not label or label.lower() in seen_labels:
            continue
        seen_labels.add(label.lower())
        out.append({
            "label": label,
            "tier": _quality_tier(label),
            "size": size or "Varies by edition",
            "codec": codec or "MP4 / H.264",
            "authorized_download": authorized_download,
            "download_url": download_url,
        })
    return out


def normalize_streaming_providers(raw_providers: Any) -> list[dict[str, Any]]:
    """Normalize authorized streaming / playback platform entries."""
    if not isinstance(raw_providers, list):
        return []
    out = []
    seen = set()
    for entry in raw_providers:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        url = _safe_public_url(entry.get("url"))
        if not name or not url:
            continue
        key = (name.lower(), url)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "name": name,
            "type": str(entry.get("type") or "Streaming").strip(),
            "url": url,
            "region": str(entry.get("region") or "IN / Global").strip(),
        })
    return out


def normalize_movie(raw: dict[str, Any], *, provider_id: str = "catalog") -> dict[str, Any]:
    """Normalize a movie record to INFOJOY's canonical schema."""
    title = str(raw.get("title") or "Untitled Movie").strip()
    year_raw = raw.get("year")
    try:
        year = int(year_raw) if year_raw else None
    except (ValueError, TypeError):
        year = None

    slug = slugify(raw.get("slug") or (f"{title}-{year}" if year else title))
    poster = _safe_public_url(raw.get("poster"))
    backdrop = _safe_public_url(raw.get("backdrop")) or poster

    genres = _normalize_str_list(raw.get("genres") or raw.get("genre"), fallback=["Drama"])
    languages = _normalize_str_list(
        raw.get("available_languages") or raw.get("language"),
        fallback=["Tamil"],
    )
    primary_lang = str(raw.get("language") or languages[0]).strip()
    dubbed_lang = str(raw.get("dubbed_language") or "").strip()
    original_lang = str(raw.get("original_language") or primary_lang).strip()

    rating, rating_display = _normalize_rating(raw.get("rating"))
    qualities = normalize_quality_options(raw.get("qualities"))
    streaming_providers = normalize_streaming_providers(raw.get("streaming_providers"))
    trailer_embed_url = _safe_public_url(raw.get("trailer_embed_url"))
    playback_stream_url = _safe_public_url(raw.get("playback_stream_url"))

    download_available = any(q["authorized_download"] and q["download_url"] for q in qualities)
    streaming_available = bool(
        raw.get("streaming_available")
        or streaming_providers
        or trailer_embed_url
        or playback_stream_url
    )

    categories = _normalize_str_list(raw.get("categories"), fallback=["popular"])

    return {
        "id": str(raw.get("id") or f"{provider_id}:{slug}"),
        "slug": slug,
        "media_type": "movie",
        "title": title,
        "year": year,
        "poster": poster,
        "backdrop": backdrop,
        "language": primary_lang,
        "dubbed_language": dubbed_lang,
        "original_language": original_lang,
        "available_languages": languages,
        "genres": genres,
        "genre": ", ".join(genres),
        "description": str(raw.get("description") or "No synopsis available.").strip(),
        "rating": rating,
        "rating_display": rating_display,
        "runtime": str(raw.get("runtime") or "N/A").strip(),
        "director": str(raw.get("director") or "N/A").strip(),
        "cast": str(raw.get("cast") or "N/A").strip(),
        "categories": categories,
        "collection": str(raw.get("collection") or "").strip(),
        "qualities": qualities,
        "quality_labels": [q["label"] for q in qualities],
        "streaming_available": streaming_available,
        "streaming_providers": streaming_providers,
        "trailer_embed_url": trailer_embed_url,
        "playback_stream_url": playback_stream_url,
        "download_available": download_available,
        "license_note": str(raw.get("license_note") or "").strip(),
        "provider_id": str(raw.get("provider_id") or provider_id),
        "authorized": bool(raw.get("authorized", True)),
        "added_at": str(raw.get("added_at") or "").strip(),
        "popularity_score": float(raw.get("popularity_score") or (rating or 7.0) * 10),
    }


def normalize_episode(
    raw: dict[str, Any],
    *,
    series_slug: str = "",
    series_title: str = "",
    season_number: int = 1,
    provider_id: str = "catalog",
) -> dict[str, Any]:
    """Normalize a single web-series episode."""
    ep_num = max(1, int(raw.get("episode_number") or 1))
    s_num = max(1, int(raw.get("season_number") or season_number or 1))
    ep_title = str(raw.get("title") or f"Episode {ep_num}").strip()
    languages = _normalize_str_list(raw.get("available_languages"), fallback=["Tamil"])
    qualities = normalize_quality_options(raw.get("qualities"))
    streaming_providers = normalize_streaming_providers(raw.get("streaming_providers"))
    playback_url = _safe_public_url(raw.get("playback_url"))
    trailer_embed_url = _safe_public_url(raw.get("trailer_embed_url"))
    download_available = any(q["authorized_download"] and q["download_url"] for q in qualities)
    playback_available = bool(
        raw.get("playback_available", True)
        and (streaming_providers or playback_url or trailer_embed_url)
    )

    ep_id = f"{series_slug}:s{s_num}e{ep_num}"
    series_id = str(raw.get("series_id") or f"{provider_id}:series:{series_slug}")
    primary_quality = qualities[0]["label"] if qualities else ""

    return {
        "id": ep_id,
        "episode_id": ep_id,
        "series_id": series_id,
        "series_slug": series_slug,
        "series_title": series_title,
        "season_number": s_num,
        "episode_number": ep_num,
        "code": f"S{s_num:02d}E{ep_num:02d}",
        "title": ep_title,
        "episode_title": ep_title,
        "thumbnail": _safe_public_url(raw.get("thumbnail")),
        "description": str(raw.get("description") or "Episode details are currently unavailable.").strip(),
        "release_date": str(raw.get("release_date") or "Release date unavailable").strip(),
        "duration": str(raw.get("duration") or "N/A").strip(),
        "language": languages[0] if languages else "Tamil",
        "available_languages": languages,
        "quality": primary_quality,
        "playback_available": playback_available,
        "playback_url": playback_url,
        "trailer_embed_url": trailer_embed_url,
        "streaming_providers": streaming_providers,
        "qualities": qualities,
        "download_available": download_available,
        "provider_id": provider_id,
    }


def normalize_series(raw: dict[str, Any], *, provider_id: str = "catalog") -> dict[str, Any]:
    """Normalize a web series with full seasons & episodes hierarchy."""
    title = str(raw.get("title") or "Untitled Series").strip()
    year_raw = raw.get("year")
    try:
        year = int(year_raw) if year_raw else None
    except (ValueError, TypeError):
        year = None

    slug = slugify(raw.get("slug") or (f"{title}-{year}" if year else title))
    poster = _safe_public_url(raw.get("poster"))
    backdrop = _safe_public_url(raw.get("backdrop")) or poster
    genres = _normalize_str_list(raw.get("genres") or raw.get("genre"), fallback=["Drama"])
    languages = _normalize_str_list(
        raw.get("available_languages") or raw.get("language"),
        fallback=["Tamil"],
    )
    primary_lang = str(raw.get("language") or languages[0]).strip()
    rating, rating_display = _normalize_rating(raw.get("rating"))
    streaming_providers = normalize_streaming_providers(raw.get("streaming_providers"))
    trailer_embed_url = _safe_public_url(raw.get("trailer_embed_url"))

    raw_seasons = raw.get("seasons") if isinstance(raw.get("seasons"), list) else []
    seasons = []
    seen_season_nums = set()
    total_episodes = 0
    any_download = False

    for idx, s_raw in enumerate(raw_seasons, start=1):
        if not isinstance(s_raw, dict):
            continue
        s_num = max(1, int(s_raw.get("season_number") or idx))
        if s_num in seen_season_nums:
            continue
        seen_season_nums.add(s_num)
        raw_eps = s_raw.get("episodes") if isinstance(s_raw.get("episodes"), list) else []
        episodes = []
        seen_ep_nums = set()
        for e_idx, e_raw in enumerate(raw_eps, start=1):
            if not isinstance(e_raw, dict):
                continue
            ep_norm = normalize_episode(
                {
                    **e_raw,
                    "episode_number": e_raw.get("episode_number") or e_idx,
                    "season_number": s_num,
                    "thumbnail": e_raw.get("thumbnail") or backdrop or poster,
                    "available_languages": e_raw.get("available_languages") or languages,
                    "streaming_providers": e_raw.get("streaming_providers") or streaming_providers,
                },
                series_slug=slug,
                series_title=title,
                season_number=s_num,
                provider_id=provider_id,
            )
            if ep_norm["episode_number"] in seen_ep_nums:
                continue
            seen_ep_nums.add(ep_norm["episode_number"])
            if ep_norm["download_available"]:
                any_download = True
            episodes.append(ep_norm)
        episodes.sort(key=lambda ep: ep["episode_number"])
        total_episodes += len(episodes)
        seasons.append({
            "season_number": s_num,
            "title": str(s_raw.get("title") or f"Season {s_num}").strip(),
            "year": s_raw.get("year") or year,
            "description": str(s_raw.get("description") or "").strip(),
            "episode_count": len(episodes),
            "episodes": episodes,
        })

    seasons.sort(key=lambda s: s["season_number"])
    status_raw = str(raw.get("series_status") or raw.get("status") or "Ongoing").strip()
    series_status = "Completed" if status_raw.lower() == "completed" else "Ongoing"

    categories = _normalize_str_list(raw.get("categories"), fallback=["latest-tamil-series"])
    status_cat = "completed" if series_status == "Completed" else "ongoing"
    if status_cat not in categories:
        categories.append(status_cat)

    streaming_available = bool(
        raw.get("streaming_available")
        or streaming_providers
        or trailer_embed_url
        or any(ep.get("playback_available") for s in seasons for ep in s["episodes"])
    )

    return {
        "id": str(raw.get("id") or f"{provider_id}:series:{slug}"),
        "slug": slug,
        "media_type": "series",
        "title": title,
        "year": year,
        "poster": poster,
        "backdrop": backdrop,
        "language": primary_lang,
        "available_languages": languages,
        "genres": genres,
        "genre": ", ".join(genres),
        "description": str(raw.get("description") or "No series synopsis available.").strip(),
        "creator": str(raw.get("creator") or "N/A").strip(),
        "cast": str(raw.get("cast") or "N/A").strip(),
        "rating": rating,
        "rating_display": rating_display,
        "series_status": series_status,
        "categories": categories,
        "num_seasons": int(raw.get("num_seasons") or len(seasons) or 1),
        "num_episodes": int(raw.get("num_episodes") or total_episodes),
        "seasons": seasons,
        "streaming_available": streaming_available,
        "streaming_providers": streaming_providers,
        "trailer_embed_url": trailer_embed_url,
        "download_available": bool(raw.get("download_available") or any_download),
        "license_note": str(raw.get("license_note") or "").strip(),
        "provider_id": str(raw.get("provider_id") or provider_id),
        "authorized": bool(raw.get("authorized", True)),
        "added_at": str(raw.get("added_at") or "").strip(),
        "popularity_score": float(raw.get("popularity_score") or (rating or 7.2) * 10),
    }


def _completeness_score(item: dict[str, Any]) -> int:
    score = 0
    for key in ("poster", "backdrop", "description", "rating", "director", "cast"):
        val = item.get(key)
        if val and val != "N/A":
            score += 2
    if item.get("qualities"):
        score += len(item["qualities"])
    if item.get("streaming_providers"):
        score += len(item["streaming_providers"])
    if item.get("download_available"):
        score += 3
    return score


def deduplicate_media_items(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge and deduplicate media entries by canonical (media_type, title_key, year)."""
    by_key: dict[tuple[str, str, Any], dict[str, Any]] = {}
    order: list[tuple[str, str, Any]] = []

    for item in items:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        key = (
            str(item.get("media_type") or "movie"),
            canonical_title_key(item["title"]),
            item.get("year"),
        )
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = dict(item)
            order.append(key)
            continue

        # Keep richer entry and union categories/languages
        primary, secondary = (
            (item, existing)
            if _completeness_score(item) > _completeness_score(existing)
            else (existing, item)
        )
        merged = dict(primary)
        merged["categories"] = _normalize_str_list(
            list(primary.get("categories") or []) + list(secondary.get("categories") or [])
        )
        merged["available_languages"] = _normalize_str_list(
            list(primary.get("available_languages") or []) + list(secondary.get("available_languages") or [])
        )
        if not merged.get("poster") and secondary.get("poster"):
            merged["poster"] = secondary["poster"]
        if not merged.get("backdrop") and secondary.get("backdrop"):
            merged["backdrop"] = secondary["backdrop"]
        if not merged.get("rating") and secondary.get("rating"):
            merged["rating"] = secondary["rating"]
            merged["rating_display"] = secondary.get("rating_display")
        by_key[key] = merged

    return [by_key[k] for k in order]


def paginate_items(items: list[dict[str, Any]], *, page: int = 1, per_page: int = 12) -> dict[str, Any]:
    """Slice items cleanly with bounded page & per_page values."""
    per_page = max(1, min(48, int(per_page or 12)))
    total = len(items)
    total_pages = max(1, math.ceil(total / per_page)) if total else 1
    page = max(1, min(total_pages, int(page or 1)))
    start = (page - 1) * per_page
    end = start + per_page
    return {
        "items": items[start:end],
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1,
    }
