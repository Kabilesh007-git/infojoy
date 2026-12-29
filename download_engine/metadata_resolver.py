"""Page Metadata Resolver for INFOJOY.

Safely fetches authorized media-page URLs or direct media URLs, validates
redirects against SSRF rules, parses HTML / Open Graph / JSON-LD metadata,
and detects expired or unavailable resources without bypassing DRM, auth,
or paywalls.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from security import validate_safe_url

logger = logging.getLogger("infojoy.metadata_resolver")

_VIDEO_CONTENT_TYPES = (
    "video/",
    "application/octet-stream",
    "application/mp4",
    "application/x-mpegurl",
    "application/vnd.apple.mpegurl",
)

_EXPIRED_KEYWORDS = (
    "link expired",
    "url expired",
    "token expired",
    "resource has expired",
    "file has been removed",
    "no longer available",
)


@dataclass
class ResolvedMediaMetadata:
    """Structured output from ``PageMetadataResolver``."""

    source_url: str
    resolved_url: str
    title: str = ""
    description: str = ""
    poster_url: str = ""
    content_type: str = ""
    content_length: int | None = None
    is_direct_media: bool = False
    media_urls: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class PageMetadataResolver:
    """Resolves authorized media pages and direct media URLs safely."""

    DEFAULT_TIMEOUT = (5.0, 15.0)
    MAX_REDIRECTS = 5
    MAX_HTML_BYTES = 2 * 1024 * 1024  # 2 MB cap for HTML parsing

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        resolve_dns: bool = True,
    ) -> None:
        self._session = session or requests.Session()
        self._timeout = timeout
        self._resolve_dns = resolve_dns

    def _validate_url(self, url: str) -> None:
        ok, reason = validate_safe_url(url, resolve_dns=self._resolve_dns)
        if not ok:
            raise DownloadEngineError(
                DownloadErrorCode.SSRF_BLOCKED,
                f"URL blocked by security policy: {reason}",
                http_status=400,
                details={"url": url, "reason": reason},
            )

    def _fetch_with_safe_redirects(self, url: str) -> requests.Response:
        current_url = url
        for _ in range(self.MAX_REDIRECTS + 1):
            self._validate_url(current_url)
            try:
                resp = self._session.get(
                    current_url,
                    timeout=self._timeout,
                    allow_redirects=False,
                    stream=True,
                    headers={"User-Agent": "INFOJOY-Downloader/2.0"},
                )
            except requests.Timeout as exc:
                raise DownloadEngineError(
                    DownloadErrorCode.NETWORK_TIMEOUT,
                    "Timed out while fetching media page.",
                    http_status=504,
                ) from exc
            except requests.RequestException as exc:
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    f"Failed to reach media server: {exc}",
                    http_status=502,
                ) from exc

            if resp.is_redirect or resp.is_permanent_redirect or (300 <= resp.status_code < 400 and "Location" in resp.headers):
                location = resp.headers.get("Location", "").strip()
                resp.close()
                if not location:
                    break
                current_url = urljoin(current_url, location)
                continue

            return resp

        raise DownloadEngineError(
            DownloadErrorCode.RESOURCE_UNAVAILABLE,
            "Too many redirects while resolving media URL.",
            http_status=502,
        )

    def resolve(self, url: str) -> ResolvedMediaMetadata:
        """Resolve a media page or direct media URL into structured metadata."""
        self._validate_url(url)
        resp = self._fetch_with_safe_redirects(url)
        try:
            if resp.status_code == 404:
                raise DownloadEngineError(
                    DownloadErrorCode.PAGE_NOT_FOUND,
                    "The requested media page was not found (404).",
                    http_status=404,
                )
            if resp.status_code == 410:
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_EXPIRED,
                    "The requested media resource has expired (410).",
                    http_status=410,
                )
            if resp.status_code in (401, 403):
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    f"Access denied by upstream server ({resp.status_code}).",
                    http_status=resp.status_code,
                )
            if resp.status_code >= 400:
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    f"Upstream server returned HTTP {resp.status_code}.",
                    http_status=502,
                )

            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            clen_raw = resp.headers.get("Content-Length")
            clen = int(clen_raw) if clen_raw and clen_raw.isdigit() else None

            if any(ctype.startswith(prefix) for prefix in _VIDEO_CONTENT_TYPES):
                return ResolvedMediaMetadata(
                    source_url=url,
                    resolved_url=resp.url or url,
                    content_type=ctype,
                    content_length=clen,
                    is_direct_media=True,
                    media_urls=[resp.url or url],
                )

            if "html" not in ctype and ctype:
                raise DownloadEngineError(
                    DownloadErrorCode.INVALID_CONTENT_TYPE,
                    f"Unsupported content type '{ctype}'.",
                    http_status=415,
                    details={"content_type": ctype},
                )

            raw_bytes = resp.raw.read(self.MAX_HTML_BYTES, decode_content=True) if hasattr(resp, "raw") and resp.raw else resp.content[: self.MAX_HTML_BYTES]
            html_text = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)
        finally:
            resp.close()

        lowered = html_text.lower()
        if any(kw in lowered for kw in _EXPIRED_KEYWORDS):
            raise DownloadEngineError(
                DownloadErrorCode.RESOURCE_EXPIRED,
                "The media link on this page has expired.",
                http_status=410,
            )

        return self._parse_html_metadata(url, resp.url or url, html_text, ctype)

    def _parse_html_metadata(
        self,
        source_url: str,
        resolved_url: str,
        html_text: str,
        content_type: str,
    ) -> ResolvedMediaMetadata:
        title = ""
        description = ""
        poster_url = ""
        media_urls: list[str] = []
        extra_meta: dict[str, Any] = {}

        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(html_text, "html.parser")
            if soup.title and soup.title.string:
                title = soup.title.string.strip()

            for meta in soup.find_all("meta"):
                prop = (meta.get("property") or meta.get("name") or "").strip().lower()
                content = (meta.get("content") or "").strip()
                if not prop or not content:
                    continue
                if prop in ("og:title", "twitter:title") and not title:
                    title = content
                elif prop in ("og:description", "description") and not description:
                    description = content
                elif prop in ("og:image", "twitter:image") and not poster_url:
                    poster_url = urljoin(resolved_url, content)
                elif prop in ("og:video", "og:video:url", "og:video:secure_url"):
                    media_urls.append(urljoin(resolved_url, content))

            for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
                try:
                    ld = json.loads(script.string or "{}")
                    if isinstance(ld, dict):
                        extra_meta["json_ld"] = ld
                        if not title and isinstance(ld.get("name"), str):
                            title = ld["name"].strip()
                        if isinstance(ld.get("contentUrl"), str):
                            media_urls.append(urljoin(resolved_url, ld["contentUrl"].strip()))
                except Exception:
                    continue

            for video_tag in soup.find_all(["video", "source"]):
                src = (video_tag.get("src") or "").strip()
                if src:
                    media_urls.append(urljoin(resolved_url, src))
        except ImportError:
            from html.parser import HTMLParser

            class _FallbackHTMLParser(HTMLParser):
                def __init__(self) -> None:
                    super().__init__()
                    self.in_title = False
                    self.in_ld_json = False
                    self.title_parts: list[str] = []
                    self.ld_parts: list[str] = []

                def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                    attr_map = {k.lower(): (v or "") for k, v in attrs}
                    t = tag.lower()
                    if t == "title":
                        self.in_title = True
                    elif t == "meta":
                        prop = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
                        content = attr_map.get("content", "").strip()
                        if prop in ("og:title", "twitter:title") and not nonlocal_vars["title"]:
                            nonlocal_vars["title"] = content
                        elif prop in ("og:description", "description") and not nonlocal_vars["description"]:
                            nonlocal_vars["description"] = content
                        elif prop in ("og:image", "twitter:image") and not nonlocal_vars["poster_url"]:
                            nonlocal_vars["poster_url"] = urljoin(resolved_url, content)
                        elif prop in ("og:video", "og:video:url", "og:video:secure_url") and content:
                            media_urls.append(urljoin(resolved_url, content))
                    elif t == "script" and attr_map.get("type", "").lower() == "application/ld+json":
                        self.in_ld_json = True
                        self.ld_parts = []
                    elif t in ("video", "source"):
                        src = attr_map.get("src", "").strip()
                        if src:
                            media_urls.append(urljoin(resolved_url, src))

                def handle_endtag(self, tag: str) -> None:
                    t = tag.lower()
                    if t == "title":
                        self.in_title = False
                    elif t == "script" and self.in_ld_json:
                        self.in_ld_json = False
                        try:
                            ld = json.loads("".join(self.ld_parts) or "{}")
                            if isinstance(ld, dict):
                                extra_meta["json_ld"] = ld
                                if not nonlocal_vars["title"] and isinstance(ld.get("name"), str):
                                    nonlocal_vars["title"] = ld["name"].strip()
                                if isinstance(ld.get("contentUrl"), str):
                                    media_urls.append(urljoin(resolved_url, ld["contentUrl"].strip()))
                        except Exception:
                            pass

                def handle_data(self, data: str) -> None:
                    if self.in_title:
                        self.title_parts.append(data)
                    elif self.in_ld_json:
                        self.ld_parts.append(data)

            nonlocal_vars = {"title": title, "description": description, "poster_url": poster_url}
            parser = _FallbackHTMLParser()
            parser.feed(html_text)
            title = "".join(parser.title_parts).strip() or nonlocal_vars["title"]
            description = nonlocal_vars["description"]
            poster_url = nonlocal_vars["poster_url"]

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique_media: list[str] = []
        for m in media_urls:
            if m and m not in seen:
                seen.add(m)
                unique_media.append(m)

        return ResolvedMediaMetadata(
            source_url=source_url,
            resolved_url=resolved_url,
            title=title,
            description=description,
            poster_url=poster_url,
            content_type=content_type,
            is_direct_media=False,
            media_urls=unique_media,
            metadata=extra_meta,
        )
