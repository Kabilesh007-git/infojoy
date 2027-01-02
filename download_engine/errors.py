"""Structured error codes and exceptions for the INFOJOY download engine."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum


class DownloadErrorCode(str, Enum):
    """Canonical error codes surfaced to backend logs and frontend UI."""

    INVALID_SOURCE = "invalid_source"
    INVALID_REFERENCE = "invalid_reference"
    MISSING_REFERENCE_ID = "missing_reference_id"
    PROVIDER_NOT_CONFIGURED = "provider_not_configured"
    PROVIDER_NOT_FOUND = "provider_not_found"
    UPSTREAM_TIMEOUT = "upstream_timeout"
    UPSTREAM_FORBIDDEN = "upstream_forbidden"
    INVALID_RESPONSE = "invalid_response"
    UNSUPPORTED_CONTENT_TYPE = "unsupported_content_type"
    MEDIA_VALIDATION_FAILED = "media_validation_failed"

    STAGE_1_FAILED = "STAGE_1_FAILED"
    STAGE_2_FAILED = "STAGE_2_FAILED"
    STAGE_3_FAILED = "STAGE_3_FAILED"
    STAGE_4_FAILED = "STAGE_4_FAILED"
    STAGE_5_FAILED = "STAGE_5_FAILED"

    PAGE_NOT_FOUND = "PAGE_NOT_FOUND"
    RESOURCE_EXPIRED = "RESOURCE_EXPIRED"
    INVALID_CONTENT_TYPE = "INVALID_CONTENT_TYPE"
    INVALID_RESOURCE_REFERENCE = "INVALID_RESOURCE_REFERENCE"
    RESOURCE_UNAVAILABLE = "RESOURCE_UNAVAILABLE"
    UNSUPPORTED_RANGE_REQUEST = "UNSUPPORTED_RANGE_REQUEST"
    NETWORK_TIMEOUT = "NETWORK_TIMEOUT"
    REDIRECT_REJECTED = "REDIRECT_REJECTED"
    STORAGE_ERROR = "STORAGE_ERROR"
    DOWNLOAD_CANCELLED = "DOWNLOAD_CANCELLED"
    FILE_VERIFICATION_FAILED = "FILE_VERIFICATION_FAILED"
    SSRF_BLOCKED = "SSRF_BLOCKED"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    DNS_FAILURE = "dns_failure"
    RATE_LIMITED = "rate_limited"
    UPSTREAM_SERVER_ERROR = "upstream_server_error"
    WORKER_QUEUE_EXHAUSTED = "worker_queue_exhausted"


_DEFAULT_USER_MESSAGES: dict[DownloadErrorCode, str] = {
    DownloadErrorCode.INVALID_SOURCE: "The source page URL is invalid or unauthorized.",
    DownloadErrorCode.INVALID_REFERENCE: "The provider reference is malformed or unauthorized.",
    DownloadErrorCode.MISSING_REFERENCE_ID: "Required provider reference ID is missing.",
    DownloadErrorCode.PROVIDER_NOT_CONFIGURED: "No authorized provider adapter is configured for Stage 5.",
    DownloadErrorCode.PROVIDER_NOT_FOUND: "The requested resource was not found on the provider.",
    DownloadErrorCode.UPSTREAM_TIMEOUT: "The upstream provider timed out.",
    DownloadErrorCode.UPSTREAM_FORBIDDEN: "Access to the upstream provider resource was forbidden.",
    DownloadErrorCode.INVALID_RESPONSE: "The upstream provider returned an invalid response.",
    DownloadErrorCode.UNSUPPORTED_CONTENT_TYPE: "The upstream server returned an unsupported content type.",
    DownloadErrorCode.MEDIA_VALIDATION_FAILED: "Media resource validation failed.",
    DownloadErrorCode.STAGE_1_FAILED: "Failed to read the source media page.",
    DownloadErrorCode.STAGE_2_FAILED: "Failed to read the media quality page.",
    DownloadErrorCode.STAGE_3_FAILED: "Failed to read the download information page.",
    DownloadErrorCode.STAGE_4_FAILED: "Resource reference validation failed.",
    DownloadErrorCode.STAGE_5_FAILED: "Media resource validation failed.",
    DownloadErrorCode.PAGE_NOT_FOUND: "The requested media page could not be found.",
    DownloadErrorCode.RESOURCE_EXPIRED: "This media link has expired. Please refresh and try again.",
    DownloadErrorCode.INVALID_CONTENT_TYPE: "The server returned an invalid file type instead of media.",
    DownloadErrorCode.INVALID_RESOURCE_REFERENCE: "The media resource reference is invalid or untrusted.",
    DownloadErrorCode.RESOURCE_UNAVAILABLE: "The media resource is currently unavailable.",
    DownloadErrorCode.UNSUPPORTED_RANGE_REQUEST: "The server does not support parallel range requests.",
    DownloadErrorCode.NETWORK_TIMEOUT: "The connection timed out while reaching the media server.",
    DownloadErrorCode.REDIRECT_REJECTED: "A redirect to an untrusted or invalid destination was rejected.",
    DownloadErrorCode.STORAGE_ERROR: "A storage error occurred while saving the file.",
    DownloadErrorCode.DOWNLOAD_CANCELLED: "The download was cancelled.",
    DownloadErrorCode.FILE_VERIFICATION_FAILED: "Downloaded file verification failed.",
    DownloadErrorCode.SSRF_BLOCKED: "The requested URL was blocked by security policy.",
    DownloadErrorCode.FILE_TOO_LARGE: "The media file exceeds the maximum allowed size.",
    DownloadErrorCode.INVALID_STATE_TRANSITION: "Invalid download state transition.",
    DownloadErrorCode.DNS_FAILURE: "Could not resolve the media server hostname (DNS failure).",
    DownloadErrorCode.RATE_LIMITED: "The media server is rate-limiting requests (HTTP 429). Please wait and retry.",
    DownloadErrorCode.UPSTREAM_SERVER_ERROR: "The media server encountered an internal error (HTTP 5xx).",
    DownloadErrorCode.WORKER_QUEUE_EXHAUSTED: "Download worker queue is full. Please try again shortly.",
}

_RETRYABLE_CODES: frozenset[DownloadErrorCode] = frozenset({
    DownloadErrorCode.NETWORK_TIMEOUT,
    DownloadErrorCode.RATE_LIMITED,
    DownloadErrorCode.UPSTREAM_SERVER_ERROR,
    DownloadErrorCode.RESOURCE_UNAVAILABLE,
    DownloadErrorCode.STORAGE_ERROR,
    DownloadErrorCode.WORKER_QUEUE_EXHAUSTED,
})


class DownloadEngineError(Exception):
    """Structured exception carrying a ``DownloadErrorCode`` and safe user message."""

    def __init__(
        self,
        code: DownloadErrorCode,
        message: str | None = None,
        *,
        http_status: int = 400,
        details: dict | None = None,
        failed_stage: int | None = None,
        source_url: str | None = None,
        resource_url: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        self.code = code
        self.user_message = message or _DEFAULT_USER_MESSAGES.get(code, "Download failed.")
        self.http_status = http_status
        self.details = details or {}
        self.failed_stage = failed_stage
        self.source_url = source_url
        self.resource_url = resource_url
        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.retryable = (code in _RETRYABLE_CODES) if retryable is None else bool(retryable)
        super().__init__(f"[{self.code.value}] {self.user_message}")

    def to_dict(self) -> dict:
        return {
            "error_code": self.code.value,
            "failed_stage": self.failed_stage,
            "error": self.user_message,
            "source_url": self.source_url,
            "resource_url": self.resource_url,
            "timestamp": self.timestamp,
            "retryable": self.retryable,
            "details": self.details,
        }
