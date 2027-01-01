"""Media Validation Engine for INFOJOY.

Validates an authorized media URL before downloading:
- SSRF safety
- HTTP status (rejects 4xx/5xx, detects 404/410 expired resources)
- Content-Type (never treats HTML/JSON error pages as media)
- Content-Length and configurable max file-size limits
- File extension
- HTTP Range-request support
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from logging_utils import (
    format_bytes,
    get_logger,
    log_error,
    log_event,
    log_http_request,
    log_http_response,
    log_redirect,
    sanitize_url_for_log,
)
from security import validate_safe_url

logger = get_logger("infojoy.media_validator")

_ALLOWED_MEDIA_MIME_PREFIXES = (
    "video/",
    "audio/",
    "application/octet-stream",
    "application/mp4",
    "binary/octet-stream",
)

_REJECTED_MIME_PREFIXES = (
    "text/html",
    "text/plain",
    "application/json",
    "application/xml",
    "text/xml",
)

_ALLOWED_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".mp3", ".m4a",
}


@dataclass
class MediaValidationResult:
    """Result of pre-download media validation."""

    url: str
    final_url: str
    status_code: int
    content_type: str
    content_length: int | None
    supports_range: bool
    filename_hint: str = ""


class MediaValidationEngine:
    """Validates remote media resources before starting a download job."""

    DEFAULT_TIMEOUT = (5.0, 15.0)
    DEFAULT_MAX_FILE_BYTES = int(os.getenv("INFOJOY_MAX_DOWNLOAD_BYTES", str(10 * 1024 * 1024 * 1024)))

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        resolve_dns: bool = True,
        url_validator=None,
    ) -> None:
        self._session = session or requests.Session()
        self._timeout = timeout
        self._max_file_bytes = max_file_bytes
        self._resolve_dns = resolve_dns
        self._url_validator = url_validator or validate_safe_url

    def validate(self, url: str) -> MediaValidationResult:
        """Validate that ``url`` points to an available, downloadable media resource."""
        log_event(
            logger,
            logging.INFO,
            "VALIDATOR",
            "STAGE 5",
            "Validating media resource | url=%s",
            sanitize_url_for_log(url, is_private_download=True),
        )
        ok, reason = self._url_validator(url, resolve_dns=self._resolve_dns)
        if not ok:
            log_event(
                logger,
                logging.WARNING,
                "VALIDATOR",
                "STAGE 5",
                "Media URL blocked by security policy: %s | url=%s",
                reason,
                sanitize_url_for_log(url, is_private_download=True),
            )
            raise DownloadEngineError(
                DownloadErrorCode.SSRF_BLOCKED,
                f"Download URL blocked: {reason}",
                http_status=400,
            )

        resp = self._probe(url)
        try:
            self._check_status(resp.status_code)
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            self._check_content_type(ctype, resp.url or url)

            clen_raw = resp.headers.get("Content-Length")
            content_length = int(clen_raw) if clen_raw and clen_raw.isdigit() else None
            if content_length is not None and content_length > self._max_file_bytes:
                raise DownloadEngineError(
                    DownloadErrorCode.FILE_TOO_LARGE,
                    f"File size ({content_length} bytes) exceeds maximum allowed limit.",
                    http_status=413,
                    details={"content_length": content_length, "max_bytes": self._max_file_bytes},
                )

            accept_ranges = (resp.headers.get("Accept-Ranges") or "").strip().lower()
            supports_range = accept_ranges == "bytes" or resp.status_code == 206

            result = MediaValidationResult(
                url=url,
                final_url=resp.url or url,
                status_code=resp.status_code,
                content_type=ctype,
                content_length=content_length,
                supports_range=supports_range,
            )
            log_event(
                logger,
                logging.INFO,
                "VALIDATOR",
                "STAGE 5",
                "Media validated | status=%s | type=%s | size=%s | range=%s | final_url=%s",
                result.status_code,
                result.content_type or "unknown",
                format_bytes(result.content_length),
                result.supports_range,
                sanitize_url_for_log(result.final_url, is_private_download=True),
            )
            return result
        finally:
            resp.close()

    def _probe(self, url: str) -> requests.Response:
        headers = {"User-Agent": "INFOJOY-Downloader/2.0"}
        try:
            log_http_request(logger, "HEAD", url, is_private=True)
            resp = self._session.head(
                url,
                timeout=self._timeout,
                allow_redirects=True,
                headers=headers,
            )
            for hop_idx, h_resp in enumerate(getattr(resp, "history", []) or [], start=1):
                loc = h_resp.headers.get("Location") or getattr(h_resp, "url", "")
                if loc:
                    log_redirect(logger, getattr(h_resp, "url", url), loc, h_resp.status_code, hop=hop_idx, is_private=True)
            log_http_response(logger, "HEAD", url, resp.status_code, final_url=getattr(resp, "url", None), is_private=True)
            if resp.status_code in (405, 501):
                resp.close()
                log_http_request(logger, "GET", url, is_private=True)
                resp = self._session.get(
                    url,
                    timeout=self._timeout,
                    allow_redirects=True,
                    stream=True,
                    headers={**headers, "Range": "bytes=0-0"},
                )
                for hop_idx, h_resp in enumerate(getattr(resp, "history", []) or [], start=1):
                    loc = h_resp.headers.get("Location") or getattr(h_resp, "url", "")
                    if loc:
                        log_redirect(logger, getattr(h_resp, "url", url), loc, h_resp.status_code, hop=hop_idx, is_private=True)
                log_http_response(logger, "GET", url, resp.status_code, final_url=getattr(resp, "url", None), is_private=True)
            return resp
        except requests.Timeout as exc:
            log_error(logger, "VALIDATOR", "STAGE 5", exc, message="Media probe timeout", url=url, is_private=True)
            raise DownloadEngineError(
                DownloadErrorCode.NETWORK_TIMEOUT,
                "Timed out while validating media resource.",
                http_status=504,
            ) from exc
        except requests.RequestException as exc:
            log_error(logger, "VALIDATOR", "STAGE 5", exc, message="Media probe request failed", url=url, is_private=True)
            raise DownloadEngineError(
                DownloadErrorCode.RESOURCE_UNAVAILABLE,
                f"Media resource unavailable: {exc}",
                http_status=502,
            ) from exc

    @staticmethod
    def _check_status(status_code: int) -> None:
        if status_code in (200, 206):
            return
        if status_code == 404:
            raise DownloadEngineError(
                DownloadErrorCode.PAGE_NOT_FOUND,
                "Media resource not found (404).",
                http_status=404,
            )
        if status_code == 410:
            raise DownloadEngineError(
                DownloadErrorCode.RESOURCE_EXPIRED,
                "Media resource has expired (410).",
                http_status=410,
            )
        raise DownloadEngineError(
            DownloadErrorCode.RESOURCE_UNAVAILABLE,
            f"Media server returned HTTP {status_code}.",
            http_status=502,
        )

    @staticmethod
    def _check_content_type(ctype: str, url: str) -> None:
        if any(ctype.startswith(bad) for bad in _REJECTED_MIME_PREFIXES):
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_CONTENT_TYPE,
                f"Expected media file, but server returned '{ctype}'.",
                http_status=415,
                details={"content_type": ctype},
            )
        if ctype and not any(ctype.startswith(ok) for ok in _ALLOWED_MEDIA_MIME_PREFIXES):
            path_ext = os.path.splitext(urlparse(url).path)[1].lower()
            if path_ext not in _ALLOWED_EXTENSIONS:
                raise DownloadEngineError(
                    DownloadErrorCode.INVALID_CONTENT_TYPE,
                    f"Unsupported media content type '{ctype}'.",
                    http_status=415,
                    details={"content_type": ctype},
                )
