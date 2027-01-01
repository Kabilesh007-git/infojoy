"""Stage 5 — Authorized Provider Resolution & Media Validation."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urljoin

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.media_validator import MediaValidationEngine
from download_engine.pipeline.stage_base import PipelineStage, StageResult, parse_html_page
from logging_utils import get_logger, log_event, log_extracted_url, sanitize_url_for_log

logger = get_logger("infojoy.pipeline")


@dataclass(frozen=True)
class ProviderAdapter:
    """Configurable, documented provider adapter for Stage 5 resolution."""

    name: str
    stage5_url_template: str
    stage5_is_page: bool = False
    intermediate_enabled: bool = False
    intermediate_url_template: str | None = None
    allowed_hosts: frozenset[str] | set[str] | None = None

    def build_stage5_url(self, reference_id: str) -> str:
        if not self.stage5_url_template or "{reference_id}" not in self.stage5_url_template:
            raise DownloadEngineError(
                DownloadErrorCode.PROVIDER_NOT_CONFIGURED,
                f"Provider '{self.name}' has an invalid Stage 5 URL template.",
                http_status=500,
                failed_stage=5,
            )
        return self.stage5_url_template.format(reference_id=quote(reference_id, safe=""))

    def build_intermediate_url(self, reference_id: str) -> str | None:
        if not self.intermediate_enabled or not self.intermediate_url_template:
            return None
        if "{reference_id}" not in self.intermediate_url_template:
            raise DownloadEngineError(
                DownloadErrorCode.PROVIDER_NOT_CONFIGURED,
                f"Provider '{self.name}' has an invalid intermediate URL template.",
                http_status=500,
                failed_stage=5,
            )
        return self.intermediate_url_template.format(reference_id=quote(reference_id, safe=""))


class MediaValidationStage(PipelineStage):
    """Resolves Stage 4's reference ID via ProviderAdapter and validates the media resource."""

    stage_number = 5
    stage_name = "Media Validation"
    stage_error_code = DownloadErrorCode.STAGE_5_FAILED

    def __init__(
        self,
        *,
        validator: MediaValidationEngine | None = None,
        provider_adapter: ProviderAdapter | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._provider_adapter = provider_adapter
        self._validator = validator or MediaValidationEngine(
            session=self._session,
            timeout=self._timeout,
            resolve_dns=self._resolve_dns,
            url_validator=self._url_validator,
        )

    def _effective_allowed_hosts(self, adapter: ProviderAdapter | None) -> set[str] | None:
        hosts: set[str] = set(self._allowed_hosts) if self._allowed_hosts else set()
        if adapter and adapter.allowed_hosts:
            hosts.update(h.lower() for h in adapter.allowed_hosts)
        return hosts if (self._allowed_hosts is not None or (adapter and adapter.allowed_hosts)) else None

    def _validate_target_host(self, url: str, adapter: ProviderAdapter | None, *, origin_url: str) -> None:
        orig_allowed = self._allowed_hosts
        try:
            eff = self._effective_allowed_hosts(adapter)
            if eff is not None:
                self._allowed_hosts = eff
            self._validate_url(url, origin_url=origin_url)
        finally:
            self._allowed_hosts = orig_allowed

    def _resolve_intermediate(
        self,
        intermediate_url: str,
        adapter: ProviderAdapter,
        *,
        origin_url: str,
        cancel_event: threading.Event | None,
    ) -> str:
        orig_allowed = self._allowed_hosts
        try:
            eff = self._effective_allowed_hosts(adapter)
            if eff is not None:
                self._allowed_hosts = eff
            final_url, html_text = self._fetch_html(intermediate_url, cancel_event=cancel_event)
        except DownloadEngineError as exc:
            if exc.code == DownloadErrorCode.PAGE_NOT_FOUND:
                raise DownloadEngineError(
                    DownloadErrorCode.PROVIDER_NOT_FOUND,
                    exc.user_message,
                    http_status=404,
                    failed_stage=5,
                    source_url=origin_url,
                    resource_url=intermediate_url,
                ) from exc
            if exc.code == DownloadErrorCode.NETWORK_TIMEOUT:
                raise DownloadEngineError(
                    DownloadErrorCode.UPSTREAM_TIMEOUT,
                    exc.user_message,
                    http_status=504,
                    failed_stage=5,
                    source_url=origin_url,
                    resource_url=intermediate_url,
                ) from exc
            raise
        finally:
            self._allowed_hosts = orig_allowed

        _, meta, links = parse_html_page(html_text, final_url)
        candidate = meta.get("og:video") or meta.get("infojoy:media")
        if not candidate:
            for link in links:
                rel = link.get("rel", "").lower()
                text = link.get("text", "").lower()
                url = link.get("url", "")
                if (
                    rel in ("media", "download", "video")
                    or any(kw in text for kw in ("download", "direct", "media", "video"))
                    or url.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".m4v"))
                ):
                    candidate = url
                    break
        if not candidate and links:
            candidate = links[0].get("url")
        if not candidate:
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_RESPONSE,
                "Intermediate provider step did not return a valid media URL.",
                http_status=502,
                failed_stage=5,
                source_url=origin_url,
                resource_url=final_url,
            )
        return urljoin(final_url, candidate)

    def execute(
        self,
        input_url: str,
        *,
        context: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        if cancel_event and cancel_event.is_set():
            raise DownloadEngineError(
                DownloadErrorCode.DOWNLOAD_CANCELLED,
                "Resolution cancelled.",
                http_status=499,
                failed_stage=5,
                source_url=input_url,
            )

        adapter: ProviderAdapter | None = context.get("provider_adapter") or self._provider_adapter
        # Stage 4 passes ONLY reference_id as input_url; also accept context["reference_id"]
        reference_id = str(
            context.get("reference_id")
            or (input_url if input_url and not input_url.startswith(("http://", "https://")) else "")
        ).strip()
        origin_url = str(context.get("origin_url") or input_url)

        if context.get("require_provider_adapter") and adapter is None:
            raise DownloadEngineError(
                DownloadErrorCode.PROVIDER_NOT_CONFIGURED,
                "No Stage 5 provider adapter is configured.",
                http_status=500,
                failed_stage=5,
                source_url=origin_url,
            )

        if adapter is not None:
            if not reference_id:
                raise DownloadEngineError(
                    DownloadErrorCode.MISSING_REFERENCE_ID,
                    "Stage 5 requires a valid reference_id from Stage 4.",
                    http_status=422,
                    failed_stage=5,
                    source_url=origin_url,
                )
            intermediate_url = adapter.build_intermediate_url(reference_id)
            if intermediate_url:
                log_event(
                    logger,
                    logging.INFO,
                    "PIPELINE",
                    "STAGE 5",
                    "Preparing downloader via intermediate URL | provider=%s | url=%s",
                    adapter.name,
                    sanitize_url_for_log(intermediate_url, is_private_download=True),
                )
                target_url = self._resolve_intermediate(
                    intermediate_url,
                    adapter,
                    origin_url=origin_url,
                    cancel_event=cancel_event,
                )
            else:
                target_url = adapter.build_stage5_url(reference_id)
                log_event(
                    logger,
                    logging.INFO,
                    "PIPELINE",
                    "STAGE 5",
                    "Preparing downloader via provider URL | provider=%s | url=%s",
                    adapter.name,
                    sanitize_url_for_log(target_url, is_private_download=True),
                )
                if adapter.stage5_is_page:
                    target_url = self._resolve_intermediate(
                        target_url,
                        adapter,
                        origin_url=origin_url,
                        cancel_event=cancel_event,
                    )
        else:
            if input_url.startswith(("http://", "https://")):
                target_url = input_url
            elif context.get("direct_media_url"):
                target_url = str(context["direct_media_url"])
            else:
                raise DownloadEngineError(
                    DownloadErrorCode.PROVIDER_NOT_CONFIGURED,
                    "No Stage 5 provider adapter is configured.",
                    http_status=500,
                    failed_stage=5,
                    source_url=origin_url,
                )

        self._validate_target_host(target_url, adapter, origin_url=origin_url)
        log_extracted_url(logger, "STAGE 5", "final_download_url", target_url, is_private=True)

        try:
            validation = self._validator.validate(target_url)
        except DownloadEngineError as exc:
            mapped_code = exc.code
            if exc.code == DownloadErrorCode.PAGE_NOT_FOUND:
                mapped_code = DownloadErrorCode.PROVIDER_NOT_FOUND
            elif exc.code == DownloadErrorCode.NETWORK_TIMEOUT:
                mapped_code = DownloadErrorCode.UPSTREAM_TIMEOUT
            elif exc.code == DownloadErrorCode.INVALID_CONTENT_TYPE:
                mapped_code = DownloadErrorCode.UNSUPPORTED_CONTENT_TYPE
            elif exc.code == DownloadErrorCode.RESOURCE_UNAVAILABLE and "403" in exc.user_message:
                mapped_code = DownloadErrorCode.UPSTREAM_FORBIDDEN
            raise DownloadEngineError(
                mapped_code,
                exc.user_message,
                http_status=exc.http_status,
                details=exc.details,
                failed_stage=5,
                source_url=origin_url,
                resource_url=target_url,
            ) from exc

        return StageResult(
            stage=5,
            name=self.stage_name,
            status="completed",
            source_url=target_url,
            final_url=validation.final_url,
            next_resource=validation.final_url,
            metadata={
                "reference_id": reference_id or None,
                "provider": adapter.name if adapter else None,
                "status_code": validation.status_code,
                "content_type": validation.content_type,
                "content_length": validation.content_length,
                "supports_range": validation.supports_range,
            },
        )
