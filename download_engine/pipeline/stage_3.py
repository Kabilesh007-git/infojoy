"""Stage 3 — Download Information Page Reader."""

from __future__ import annotations

import logging
import threading
from typing import Any

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_base import PipelineStage, StageResult, parse_html_page
from logging_utils import get_logger, log_event, log_extracted_url

logger = get_logger("infojoy.pipeline")


class DownloadPageStage(PipelineStage):
    """Reads the authorized download-information page and locates the resource reference."""

    stage_number = 3
    stage_name = "Download Page"
    stage_error_code = DownloadErrorCode.STAGE_3_FAILED

    def execute(
        self,
        input_url: str,
        *,
        context: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        final_url, html_text = self._fetch_html(input_url, cancel_event=cancel_event)
        title, meta, links = parse_html_page(html_text, final_url)

        log_event(logger, logging.INFO, "PIPELINE", "STAGE 3", "Processing download page | title=%r | links=%d", title, len(links))
        next_resource = meta.get("infojoy:resource") or meta.get("og:video") or meta.get("infojoy:next")
        if not next_resource:
            for link in links:
                if link.get("rel", "").lower() in ("media", "resource", "reference", "stage4"):
                    next_resource = link.get("url")
                    break
        if not next_resource and links:
            next_resource = links[0].get("url")

        if not next_resource:
            raise DownloadEngineError(
                DownloadErrorCode.STAGE_3_FAILED,
                "No supported resource reference found on download page.",
                http_status=422,
                failed_stage=3,
                source_url=input_url,
                resource_url=final_url,
            )

        log_extracted_url(logger, "STAGE 3", "resource_reference_url", next_resource)
        return StageResult(
            stage=3,
            name=self.stage_name,
            status="completed",
            source_url=input_url,
            final_url=final_url,
            page_title=title,
            next_resource=next_resource,
            metadata={"meta": meta, "link_count": len(links)},
        )
