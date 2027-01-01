"""Stage 1 — Source Page Reader."""

from __future__ import annotations

import logging
import threading
from typing import Any

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_base import PipelineStage, StageResult, parse_html_page
from logging_utils import get_logger, log_event, log_extracted_url

logger = get_logger("infojoy.pipeline")


class SourcePageStage(PipelineStage):
    """Validates and reads the authorized source media page."""

    stage_number = 1
    stage_name = "Source Page"
    stage_error_code = DownloadErrorCode.STAGE_1_FAILED

    def execute(
        self,
        input_url: str,
        *,
        context: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> StageResult:
        final_url, html_text = self._fetch_html(input_url, cancel_event=cancel_event)
        title, meta, links = parse_html_page(html_text, final_url)

        log_event(logger, logging.INFO, "PIPELINE", "STAGE 1", "Parsing source page | title=%r | links=%d", title, len(links))
        next_resource = _select_next_link(links, meta, ("quality", "next", "stage2"))
        if not next_resource:
            raise DownloadEngineError(
                DownloadErrorCode.STAGE_1_FAILED,
                "No supported next-page navigation link found on source page.",
                http_status=422,
                failed_stage=1,
                source_url=input_url,
                resource_url=final_url,
            )

        log_extracted_url(logger, "STAGE 1", "quality_page_url", next_resource)

        return StageResult(
            stage=1,
            name=self.stage_name,
            status="completed",
            source_url=input_url,
            final_url=final_url,
            page_title=title,
            next_resource=next_resource,
            metadata={"meta": meta, "link_count": len(links)},
        )


def _select_next_link(
    links: list[dict[str, str]],
    meta: dict[str, str],
    keywords: tuple[str, ...],
) -> str | None:
    if meta.get("infojoy:next"):
        return meta["infojoy:next"]
    for link in links:
        rel = link.get("rel", "").lower()
        text = link.get("text", "").lower()
        url = link.get("url", "")
        if any(kw in rel or kw in text for kw in keywords):
            return url
    for link in links:
        if link.get("url"):
            return link["url"]
    return None
