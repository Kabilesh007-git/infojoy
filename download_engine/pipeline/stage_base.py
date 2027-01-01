"""Base abstractions and safe HTTP/HTML helpers for the five-stage pipeline."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from logging_utils import (
    get_logger,
    log_error,
    log_event,
    log_http_request,
    log_http_response,
    log_redirect,
    sanitize_url_for_log,
)
from security import validate_safe_url

logger = get_logger("infojoy.pipeline")

UrlValidator = Callable[..., tuple[bool, str | None]]


@dataclass
class StageResult:
    """Structured result emitted by each pipeline stage."""

    stage: int
    name: str
    status: str  # pending | processing | completed | failed | cancelled
    source_url: str
    final_url: str = ""
    page_title: str = ""
    next_resource: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error: str | None = None
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "name": self.name,
            "status": self.status,
            "page_title": self.page_title,
            "source_url": self.source_url,
            "final_url": self.final_url,
            "next_resource": self.next_resource,
            "metadata": self.metadata,
            "error_code": self.error_code,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 2),
        }


class _SafeLinkMetadataParser(HTMLParser):
    """Lightweight HTML parser that works with zero third-party dependencies."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.in_title = False
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.links: list[dict[str, str]] = []
        self._current_href: str | None = None
        self._current_rel: str = ""
        self._current_text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "title":
            self.in_title = True
        elif t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "")
            if key and content:
                if key in ("og:video", "og:video:url", "og:video:secure_url", "infojoy:next", "infojoy:resource"):
                    content = urljoin(self.base_url, content)
                self.meta.setdefault(key, content)
        elif t == "a":
            href = attr_map.get("href", "")
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._current_href = urljoin(self.base_url, href)
                self._current_rel = attr_map.get("data-stage", "") or attr_map.get("rel", "")
                self._current_text_parts = []
        elif t in ("video", "source"):
            src = attr_map.get("src", "")
            if src:
                self.links.append({
                    "url": urljoin(self.base_url, src),
                    "text": attr_map.get("type", ""),
                    "rel": "media",
                })

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self.in_title = False
        elif t == "a" and self._current_href:
            self.links.append({
                "url": self._current_href,
                "text": " ".join(" ".join(self._current_text_parts).split()),
                "rel": self._current_rel,
            })
            self._current_href = None
            self._current_rel = ""
            self._current_text_parts = []

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        elif self._current_href is not None:
            self._current_text_parts.append(data)

    @property
    def title(self) -> str:
        raw = "".join(self.title_parts).strip()
        return raw or self.meta.get("og:title", "")


def parse_html_page(html_text: str, base_url: str) -> tuple[str, dict[str, str], list[dict[str, str]]]:
    """Safely parse HTML and return (title, meta_dict, links_list)."""
    parser = _SafeLinkMetadataParser(base_url)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        logger.debug("Gracefully handled malformed HTML from %s", base_url)
    if parser._current_href:
        parser.links.append({
            "url": parser._current_href,
            "text": " ".join(" ".join(parser._current_text_parts).split()),
            "rel": parser._current_rel,
        })
    if not parser.links:
        for m in re.finditer(r"""href\s*=\s*['"]([^'"]+)['"]""", html_text, re.IGNORECASE):
            href = m.group(1).strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                parser.links.append({"url": urljoin(base_url, href), "text": "", "rel": ""})
    return parser.title, parser.meta, parser.links


class PipelineStage:
    """Base class for all five sequential resolution stages."""

    stage_number: int = 0
    stage_name: str = "Stage"
    stage_error_code: DownloadErrorCode = DownloadErrorCode.STAGE_1_FAILED
    MAX_REDIRECTS = 5
    MAX_HTML_BYTES = 2 * 1024 * 1024

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = (5.0, 15.0),
        allowed_hosts: set[str] | frozenset[str] | None = None,
        resolve_dns: bool = True,
        url_validator: UrlValidator | None = None,
    ) -> None:
        self._session = session or requests.Session()
        self._timeout = timeout
        self._allowed_hosts = {h.lower() for h in allowed_hosts} if allowed_hosts else None
        self._resolve_dns = resolve_dns
        self._url_validator = url_validator or validate_safe_url

    def _validate_url(self, url: str, *, origin_url: str | None = None, is_redirect: bool = False) -> None:
        if not url or not isinstance(url, str):
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_RESOURCE_REFERENCE,
                "Missing or invalid URL.",
                http_status=400,
                failed_stage=self.stage_number,
                source_url=origin_url or url,
                resource_url=url,
            )
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_RESOURCE_REFERENCE,
                f"Unsupported URL scheme or missing hostname: '{parsed.scheme}'.",
                http_status=400,
                failed_stage=self.stage_number,
                source_url=origin_url or url,
                resource_url=url,
            )
        host = parsed.hostname.lower()
        if self._allowed_hosts is not None and host not in self._allowed_hosts:
            code = DownloadErrorCode.REDIRECT_REJECTED if is_redirect else DownloadErrorCode.SSRF_BLOCKED
            raise DownloadEngineError(
                code,
                f"Host '{host}' is not in the authorized host allowlist.",
                http_status=403,
                failed_stage=self.stage_number,
                source_url=origin_url or url,
                resource_url=url,
            )
        ok, reason = self._url_validator(url, resolve_dns=self._resolve_dns)
        if not ok:
            code = DownloadErrorCode.REDIRECT_REJECTED if is_redirect else DownloadErrorCode.SSRF_BLOCKED
            raise DownloadEngineError(
                code,
                f"URL blocked by security policy: {reason}",
                http_status=403,
                failed_stage=self.stage_number,
                source_url=origin_url or url,
                resource_url=url,
            )

    def _fetch_html(self, url: str, *, cancel_event: threading.Event | None = None) -> tuple[str, str]:
        """Fetch an authorized HTML page with safe redirect validation."""
        current = url
        for hop in range(self.MAX_REDIRECTS + 1):
            if cancel_event and cancel_event.is_set():
                raise DownloadEngineError(
                    DownloadErrorCode.DOWNLOAD_CANCELLED,
                    "Resolution cancelled.",
                    http_status=499,
                    failed_stage=self.stage_number,
                    source_url=url,
                )
            self._validate_url(current, origin_url=url, is_redirect=(hop > 0))
            stage_tag = f"STAGE {self.stage_number}"
            log_http_request(logger, "GET", current)
            t_req = time.perf_counter()
            try:
                resp = self._session.get(
                    current,
                    timeout=self._timeout,
                    allow_redirects=False,
                    stream=True,
                    headers={"User-Agent": "INFOJOY-Pipeline/2.0"},
                )
            except requests.Timeout as exc:
                err = DownloadEngineError(
                    DownloadErrorCode.NETWORK_TIMEOUT,
                    f"Timed out during stage {self.stage_number}.",
                    http_status=504,
                    failed_stage=self.stage_number,
                    source_url=url,
                    resource_url=current,
                )
                log_error(logger, "PIPELINE", stage_tag, exc, message="HTTP timeout", url=current)
                raise err from exc
            except requests.RequestException as exc:
                err = DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    f"Failed to reach page during stage {self.stage_number}: {exc}",
                    http_status=502,
                    failed_stage=self.stage_number,
                    source_url=url,
                    resource_url=current,
                )
                log_error(logger, "PIPELINE", stage_tag, exc, message="HTTP request failed", url=current)
                raise err from exc

            elapsed_ms = (time.perf_counter() - t_req) * 1000.0
            log_http_response(logger, "GET", current, resp.status_code, elapsed_ms=elapsed_ms, final_url=getattr(resp, "url", None))

            if resp.is_redirect or (300 <= resp.status_code < 400 and resp.headers.get("Location")):
                location = resp.headers.get("Location", "").strip()
                resp.close()
                if not location:
                    raise DownloadEngineError(
                        DownloadErrorCode.REDIRECT_REJECTED,
                        "Redirect response missing Location header.",
                        http_status=502,
                        failed_stage=self.stage_number,
                        source_url=url,
                        resource_url=current,
                    )
                next_url = urljoin(current, location)
                log_redirect(logger, current, next_url, resp.status_code, hop=hop + 1)
                self._validate_url(next_url, origin_url=url, is_redirect=True)
                current = next_url
                continue

            try:
                if resp.status_code == 404:
                    raise DownloadEngineError(
                        DownloadErrorCode.PAGE_NOT_FOUND,
                        f"Page not found (404) at stage {self.stage_number}.",
                        http_status=404,
                        failed_stage=self.stage_number,
                        source_url=url,
                        resource_url=current,
                    )
                if resp.status_code == 410:
                    raise DownloadEngineError(
                        DownloadErrorCode.RESOURCE_EXPIRED,
                        f"Resource expired (410) at stage {self.stage_number}.",
                        http_status=410,
                        failed_stage=self.stage_number,
                        source_url=url,
                        resource_url=current,
                    )
                if resp.status_code >= 400:
                    raise DownloadEngineError(
                        DownloadErrorCode.RESOURCE_UNAVAILABLE,
                        f"Server returned HTTP {resp.status_code} at stage {self.stage_number}.",
                        http_status=502,
                        failed_stage=self.stage_number,
                        source_url=url,
                        resource_url=current,
                    )
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype and "html" not in ctype:
                    raise DownloadEngineError(
                        DownloadErrorCode.INVALID_CONTENT_TYPE,
                        f"Expected HTML page at stage {self.stage_number}, got '{ctype}'.",
                        http_status=415,
                        failed_stage=self.stage_number,
                        source_url=url,
                        resource_url=current,
                    )
                raw = resp.raw.read(self.MAX_HTML_BYTES, decode_content=True) if hasattr(resp, "raw") and resp.raw else resp.content[: self.MAX_HTML_BYTES]
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                return resp.url or current, text
            finally:
                resp.close()

        raise DownloadEngineError(
            DownloadErrorCode.REDIRECT_REJECTED,
            "Too many redirects while reading page.",
            http_status=502,
            failed_stage=self.stage_number,
            source_url=url,
            resource_url=current,
        )

    def run(
        self,
        input_url: str,
        *,
        context: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        stage_tag = f"STAGE {self.stage_number}"
        is_priv = self.stage_number >= 4
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            stage_tag,
            "Starting %s | source_url=%s",
            self.stage_name,
            sanitize_url_for_log(input_url, is_private_download=is_priv),
        )
        t0 = time.perf_counter()
        try:
            result = self.execute(input_url, context={} if context is None else context, cancel_event=cancel_event)
            result.duration_ms = (time.perf_counter() - t0) * 1000.0
            log_event(
                logger,
                logging.INFO,
                "PIPELINE",
                stage_tag,
                "Completed %s | status=%s | time=%.1fms | final_url=%s | next=%s",
                self.stage_name,
                result.status,
                result.duration_ms,
                sanitize_url_for_log(result.final_url, is_private_download=is_priv),
                sanitize_url_for_log(result.next_resource, is_private_download=is_priv),
            )
            return result
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            log_error(
                logger,
                "PIPELINE",
                stage_tag,
                exc,
                message=f"{self.stage_name} failed after {elapsed_ms:.1f}ms",
                url=input_url,
                is_private=is_priv,
            )
            raise

    def execute(
        self,
        input_url: str,
        *,
        context: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        raise NotImplementedError
