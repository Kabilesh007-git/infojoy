"""Stage 4 — Reference ID Extraction & Origin Validation."""

from __future__ import annotations

import logging
import re
import threading
from typing import Any
from urllib.parse import urlparse

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_base import PipelineStage, StageResult
from logging_utils import get_logger, log_event

logger = get_logger("infojoy.pipeline")

_REFERENCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ResourceReferenceStage(PipelineStage):
    """Extracts and validates a provider reference ID without assuming Stage 5's host."""

    stage_number = 4
    stage_name = "Resource Reference"
    stage_error_code = DownloadErrorCode.STAGE_4_FAILED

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
                failed_stage=4,
                source_url=input_url,
            )

        self._validate_url(input_url, origin_url=context.get("origin_url") or input_url)
        parsed = urlparse(input_url)

        if not parsed.path or parsed.path == "/":
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_REFERENCE,
                "Resource reference is missing a valid path.",
                http_status=422,
                failed_stage=4,
                source_url=context.get("origin_url") or input_url,
                resource_url=input_url,
            )

        # Reject bare numeric root paths unless explicitly authorized by provider context
        if parsed.path.strip("/").isdigit() and not context.get("authorized_provider"):
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_RESOURCE_REFERENCE,
                "Numeric resource identifier alone is insufficient proof of authorization.",
                http_status=403,
                failed_stage=4,
                source_url=context.get("origin_url") or input_url,
                resource_url=input_url,
            )

        # Extract reference_id from explicit metadata/context or final path segment; never invent IDs.
        raw_ref_id = str(context.get("reference_id") or "").strip()
        if not raw_ref_id:
            segments = [seg for seg in parsed.path.split("/") if seg]
            if segments:
                raw_ref_id = segments[-1].strip()

        if not raw_ref_id:
            raise DownloadEngineError(
                DownloadErrorCode.MISSING_REFERENCE_ID,
                "Provider reference ID is missing.",
                http_status=422,
                failed_stage=4,
                source_url=context.get("origin_url") or input_url,
                resource_url=input_url,
            )

        if not _REFERENCE_ID_RE.match(raw_ref_id.rsplit(".", 1)[0] if "." in raw_ref_id else raw_ref_id):
            raise DownloadEngineError(
                DownloadErrorCode.INVALID_REFERENCE,
                f"Malformed provider reference ID: '{raw_ref_id}'.",
                http_status=422,
                failed_stage=4,
                source_url=context.get("origin_url") or input_url,
                resource_url=input_url,
            )

        context["reference_id"] = raw_ref_id
        context["stage4_host"] = parsed.hostname
        context.setdefault("direct_media_url", input_url)
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "STAGE 4",
            "Resolving final download source | reference_id=%s | host=%s | path=%s",
            raw_ref_id,
            parsed.hostname,
            parsed.path,
        )

        return StageResult(
            stage=4,
            name=self.stage_name,
            status="completed",
            source_url=input_url,
            final_url=input_url,
            next_resource=raw_ref_id,
            metadata={
                "success": True,
                "reference_id": raw_ref_id,
                "stage": 4,
                "host": parsed.hostname,
                "path": parsed.path,
                "scheme": parsed.scheme,
            },
        )
