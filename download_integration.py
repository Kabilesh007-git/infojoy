"""Unified movie download normalization and validation layer for INFOJOY.

Normalizes download requests from verified movie details tokens, validates
SSRF URL safety, and produces a target object compatible with ``MovieDownloader``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from processing_unit import rg
from security import validate_safe_url


def sanitize_download_filename(title: str, quality: str = "", extension: str = ".mp4") -> str:
    """Build a filesystem-safe download filename without path traversal."""
    base = str(title or "movie").strip()
    qual = str(quality or "").strip()
    if qual and qual.lower() not in base.lower():
        base = f"{base} ({qual})"

    for ch in '<>:"/\\|?*':
        base = base.replace(ch, "_")

    base = " ".join(base.split()).strip(" .")
    if not base:
        base = "movie"

    ext = extension if extension.startswith(".") else f".{extension}"
    if not base.lower().endswith(ext.lower()):
        base = f"{base}{ext}"
    return base


@dataclass
class NormalizedDownloadRequest:
    """Canonical internal representation of a validated movie download request."""

    content_id: str
    content_title: str
    quality: str
    authorized_source: str
    filename: str
    owner_id: str = ""
    poster: str = ""
    bg_poster: str = ""
    language: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    qualities: list[str] = field(default_factory=list)
    content_type: str = "movie"
    source_page_url: str = ""

    def content_key(self) -> str:
        """Return a collision-free key for active-job deduplication."""
        cid = str(self.content_id or self.content_title).strip().lower()
        qual = str(self.quality or "").strip().lower()
        return f"movie::{cid}::{qual}"

    def to_downloader_target(self):
        """Build a MovieDownloader-compatible target preserving existing contracts."""
        target = rg(self.content_title, self.quality)
        details = dict(self.details or {})
        details.setdefault("Movie", self.content_title)
        if self.language and "Language" not in details:
            details["Language"] = self.language
        target.details = details
        target.f_link = self.authorized_source
        target.poster = self.poster or None
        target.bg_poster = self.bg_poster or None
        target.filename = self.filename
        target.content_type = "movie"
        target.content_id = self.content_id
        target.source_page_url = self.source_page_url
        return target


def resolve_from_details_token(
    token_data: dict[str, Any],
    *,
    owner_id: str = "",
) -> tuple[NormalizedDownloadRequest | None, int, str]:
    """Validate and normalize a decoded details_token payload."""
    if not isinstance(token_data, dict):
        return None, 400, "Invalid download token payload."

    final_link = str(token_data.get("l") or "").strip()
    if not final_link:
        return None, 404, "Download source link is missing."

    safe_ok, safe_reason = validate_safe_url(final_link, resolve_dns=False)
    if not safe_ok:
        return None, 400, f"Download URL blocked: {safe_reason}"

    title = str(token_data.get("m") or "movie").strip() or "movie"
    quality = str(token_data.get("q") or "").strip()
    content_id = str(token_data.get("cid") or f"movie:{title.lower()}").strip()
    filename = str(token_data.get("fn") or "").strip() or sanitize_download_filename(title, quality)

    source_page_url = str(token_data.get("src_page") or "").strip()
    if source_page_url:
        sp_ok, sp_reason = validate_safe_url(source_page_url, resolve_dns=False)
        if not sp_ok:
            return None, 400, f"Source page URL blocked: {sp_reason}"

    req = NormalizedDownloadRequest(
        content_id=content_id,
        content_title=title,
        quality=quality,
        authorized_source=final_link,
        filename=filename,
        owner_id=owner_id,
        poster=str(token_data.get("p") or ""),
        bg_poster=str(token_data.get("b") or ""),
        language=str(token_data.get("lang") or (token_data.get("d") or {}).get("Language") or ""),
        details=dict(token_data.get("d") or {}),
        qualities=list(token_data.get("qs") or ([quality] if quality else [])),
        source_page_url=source_page_url,
    )
    return req, 200, ""
