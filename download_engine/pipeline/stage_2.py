"""Stage 2 — Quality Page Reader."""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_base import PipelineStage, StageResult, parse_html_page
from logging_utils import get_logger, log_event, log_extracted_url

logger = get_logger("infojoy.pipeline")

_QUALITY_PATTERN = re.compile(r"\b(2160p|4k|1440p|1080p|720p|480p|360p)\b", re.IGNORECASE)


class QualityPageStage(PipelineStage):
    """Reads the authorized quality-selection page and extracts next navigation link."""

    stage_number = 2
    stage_name = "Quality Page"
    stage_error_code = DownloadErrorCode.STAGE_2_FAILED

    def execute(
        self,
        input_url: str,
        *,
        context: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        final_url, html_text = self._fetch_html(input_url, cancel_event=cancel_event)
        title, meta, links = parse_html_page(html_text, final_url)

        qualities: list[str] = []
        for link in links:
            match = _QUALITY_PATTERN.search(f"{link.get('text', '')} {link.get('url', '')}")
            if match:
                q = match.group(1).lower()
                if q not in qualities:
                    qualities.append(q)

        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "STAGE 2",
            "Extracting movie quality links | found=%s | preferred=%s",
            qualities or "none",
            context.get("preferred_quality") or "auto",
        )
        preferred = str(context.get("preferred_quality") or "").strip().lower()
        next_resource = meta.get("infojoy:next")
        if not next_resource and preferred:
            for link in links:
                if preferred in f"{link.get('text', '')} {link.get('url', '')}".lower():
                    next_resource = link.get("url")
                    break
        if not next_resource:
            for link in links:
                if "download" in f"{link.get('rel', '')} {link.get('text', '')}".lower():
                    next_resource = link.get("url")
                    break
        if not next_resource and links:
            next_resource = links[0].get("url")

        if not next_resource:
            raise DownloadEngineError(
                DownloadErrorCode.STAGE_2_FAILED,
                "No supported download-page reference found on quality page.",
                http_status=422,
                failed_stage=2,
                source_url=input_url,
                resource_url=final_url,
            )

        log_extracted_url(logger, "STAGE 2", "download_page_url", next_resource)
        return StageResult(
            stage=2,
            name=self.stage_name,
            status="completed",
            source_url=input_url,
            final_url=final_url,
            page_title=title,
            next_resource=next_resource,
            metadata={"qualities": qualities, "meta": meta},
        )
