"""Sequential five-stage download resolution pipeline manager."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.console_logger import format_pipeline_status_block
from download_engine.pipeline.movie_metadata import MovieMetadata, extract_movie_fields_from_meta
from download_engine.pipeline.stage_1 import SourcePageStage
from download_engine.pipeline.stage_2 import QualityPageStage
from download_engine.pipeline.stage_3 import DownloadPageStage
from download_engine.pipeline.stage_4 import ResourceReferenceStage
from download_engine.pipeline.stage_5 import MediaValidationStage, ProviderAdapter
from download_engine.pipeline.stage_base import PipelineStage, StageResult, UrlValidator
from logging_utils import get_logger, log_error, log_event, sanitize_url_for_log

logger = get_logger("infojoy.pipeline.manager")

_PIPELINE_STAGE_NAMES = {
    1: "Source Page",
    2: "Quality Page",
    3: "Download Page",
    4: "Resource Reference",
    5: "Media Validation",
}


@dataclass
class PipelineExecutionResult:
    """Complete snapshot of a five-stage pipeline run."""

    source_url: str
    status: str  # queued | resolving | validating | completed | failed | cancelled
    resolved_media_url: str | None = None
    media_metadata: dict[str, Any] = field(default_factory=dict)
    movie_metadata: dict[str, Any] = field(default_factory=dict)
    reference_id: str | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    failed_stage: int | None = None
    error_code: str | None = None
    error: str | None = None
    duration_ms: float = 0.0
    from_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_url": self.source_url,
            "status": self.status,
            "resolved_media_url": self.resolved_media_url,
            "media_metadata": self.media_metadata,
            "movie_metadata": self.movie_metadata,
            "reference_id": self.reference_id,
            "stages": self.stages,
            "failed_stage": self.failed_stage,
            "error_code": self.error_code,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 2),
            "from_cache": self.from_cache,
        }


class PipelineManager:
    """Executes stages 1–5 sequentially with cancellation, caching, and deduplication."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = (5.0, 15.0),
        allowed_hosts: set[str] | frozenset[str] | None = None,
        resolve_dns: bool = True,
        url_validator: UrlValidator | None = None,
        cache_ttl_seconds: float = 60.0,
        stages: list[PipelineStage] | None = None,
        provider_adapter: ProviderAdapter | None = None,
        require_provider_adapter: bool = False,
    ) -> None:
        self._session = session or requests.Session()
        self._timeout = timeout
        self._provider_adapter = provider_adapter
        self._require_provider_adapter = require_provider_adapter
        self._cache_ttl = max(0.0, float(cache_ttl_seconds))
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[float, PipelineExecutionResult]] = {}
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

        common = {
            "session": self._session,
            "timeout": self._timeout,
            "allowed_hosts": allowed_hosts,
            "resolve_dns": resolve_dns,
            "url_validator": url_validator,
        }
        self._stages: list[PipelineStage] = stages or [
            SourcePageStage(**common),
            QualityPageStage(**common),
            DownloadPageStage(**common),
            ResourceReferenceStage(**common),
            MediaValidationStage(**common),
        ]

    def _init_stage_statuses(self, source_url: str) -> list[dict[str, Any]]:
        return [
            {
                "stage": s.stage_number,
                "name": s.stage_name or _PIPELINE_STAGE_NAMES.get(s.stage_number, f"Stage {s.stage_number}"),
                "status": "queued",
                "progress": 0,
                "started_at": None,
                "completed_at": None,
                "page_title": "",
                "source_url": source_url if s.stage_number == 1 else "",
                "final_url": "",
                "next_resource": None,
                "metadata": {},
                "error_code": None,
                "error": None,
                "duration_ms": 0.0,
            }
            for s in self._stages
        ]

    def run(
        self,
        source_url: str,
        *,
        preferred_quality: str = "",
        authorized_provider: bool = False,
        cancel_event: threading.Event | None = None,
        use_cache: bool = True,
        on_progress: Callable[[list[dict[str, Any]], int | None], None] | None = None,
    ) -> PipelineExecutionResult:
        """Execute all five stages sequentially, stopping immediately on failure or cancellation."""
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "MANAGER",
            "Starting pipeline | source_url=%s | quality=%s | authorized=%s",
            sanitize_url_for_log(source_url),
            preferred_quality or "auto",
            authorized_provider,
        )
        cache_key = f"{source_url}||{preferred_quality.lower()}"
        if use_cache and self._cache_ttl > 0:
            with self._cache_lock:
                entry = self._cache.get(cache_key)
                if entry and (time.monotonic() < entry[0]):
                    cached = entry[1]
                    log_event(
                        logger,
                        logging.INFO,
                        "PIPELINE",
                        "MANAGER",
                        "Cache hit for source_url=%s | status=%s",
                        sanitize_url_for_log(source_url),
                        cached.status,
                    )
                    return PipelineExecutionResult(
                        source_url=cached.source_url,
                        status=cached.status,
                        resolved_media_url=cached.resolved_media_url,
                        media_metadata=dict(cached.media_metadata),
                        stages=[dict(st) for st in cached.stages],
                        duration_ms=0.0,
                        from_cache=True,
                    )

        # Duplicate request prevention: serialize concurrent runs for the same source+quality
        with self._inflight_lock:
            waiter = self._inflight.get(cache_key)
            if waiter is None:
                waiter = threading.Event()
                self._inflight[cache_key] = waiter
                is_owner = True
            else:
                is_owner = False

        if not is_owner:
            waiter.wait(timeout=sum(self._timeout) + 5.0)
            with self._cache_lock:
                entry = self._cache.get(cache_key)
                if entry:
                    cached = entry[1]
                    return PipelineExecutionResult(
                        source_url=cached.source_url,
                        status=cached.status,
                        resolved_media_url=cached.resolved_media_url,
                        media_metadata=dict(cached.media_metadata),
                        stages=[dict(st) for st in cached.stages],
                        duration_ms=0.0,
                        from_cache=True,
                    )

        t0 = time.perf_counter()
        stage_records = self._init_stage_statuses(source_url)
        movie_meta = MovieMetadata(quality=preferred_quality or None)
        context: dict[str, Any] = {
            "origin_url": source_url,
            "preferred_quality": preferred_quality,
            "authorized_provider": authorized_provider,
            "provider_adapter": self._provider_adapter,
            "require_provider_adapter": self._require_provider_adapter,
            "movie_metadata": movie_meta,
        }
        current_url = source_url
        exec_result = PipelineExecutionResult(
            source_url=source_url,
            status="queued",
            movie_metadata=movie_meta.to_dict(),
            stages=stage_records,
        )

        try:
            for idx, stage in enumerate(self._stages):
                if cancel_event and cancel_event.is_set():
                    stage_records[idx]["status"] = "cancelled"
                    stage_records[idx]["completed_at"] = datetime.now(timezone.utc).isoformat()
                    if on_progress:
                        on_progress([dict(r) for r in stage_records], stage.stage_number)
                    exec_result.status = "cancelled"
                    exec_result.failed_stage = stage.stage_number
                    exec_result.error_code = DownloadErrorCode.DOWNLOAD_CANCELLED.value
                    exec_result.error = "Pipeline cancelled."
                    return exec_result

                exec_result.status = "validating" if stage.stage_number >= 4 else "resolving"
                stage_records[idx]["status"] = "running"
                stage_records[idx]["progress"] = 50
                stage_records[idx]["started_at"] = datetime.now(timezone.utc).isoformat()
                stage_records[idx]["source_url"] = current_url
                if on_progress:
                    on_progress([dict(r) for r in stage_records], None)

                res: StageResult = stage.run(current_url, context=context, cancel_event=cancel_event)
                rec = res.to_dict()
                rec["progress"] = 100 if res.status == "completed" else 0
                rec["started_at"] = stage_records[idx]["started_at"]
                rec["completed_at"] = datetime.now(timezone.utc).isoformat()
                stage_records[idx] = rec
                if on_progress:
                    on_progress([dict(r) for r in stage_records], None if res.status == "completed" else stage.stage_number)

                if res.status != "completed" or not res.next_resource:
                    exec_result.status = "failed"
                    exec_result.failed_stage = stage.stage_number
                    exec_result.error_code = res.error_code or stage.stage_error_code.value
                    exec_result.error = res.error or f"Stage {stage.stage_number} did not return a valid resource."
                    log_event(
                        logger,
                        logging.WARNING,
                        "PIPELINE",
                        f"STAGE {stage.stage_number}",
                        "Pipeline halted | error_code=%s | error=%s",
                        exec_result.error_code,
                        exec_result.error,
                    )
                    return exec_result

                current_url = res.next_resource
                if stage.stage_number in (1, 2, 3):
                    extracted = extract_movie_fields_from_meta(res.metadata.get("meta", {}), res.page_title)
                    if stage.stage_number == 2 and not movie_meta.quality and res.metadata.get("qualities"):
                        extracted.setdefault("quality", res.metadata["qualities"][0])
                    movie_meta.merge(extracted)
                elif stage.stage_number == 4:
                    exec_result.reference_id = res.metadata.get("reference_id") or current_url
                elif stage.stage_number == 5:
                    exec_result.media_metadata = dict(res.metadata)
                    ctype = str(res.metadata.get("content_type") or "")
                    fmt = ctype.split("/")[-1].upper() if "/" in ctype else None
                    movie_meta.merge({
                        "file_format": fmt,
                        "file_size": res.metadata.get("content_length"),
                    })
                exec_result.movie_metadata = movie_meta.to_dict()
                logger.debug("\n%s", format_pipeline_status_block(movie_meta, stage_records, reference_id=exec_result.reference_id))

            exec_result.status = "completed"
            exec_result.resolved_media_url = current_url
            total_ms = (time.perf_counter() - t0) * 1000.0
            log_event(
                logger,
                logging.INFO,
                "PIPELINE",
                "MANAGER",
                "Pipeline completed | movie=%s | quality=%s | time=%.1fms | media_url=%s",
                movie_meta.name or "Unknown",
                movie_meta.quality or "Unknown",
                total_ms,
                sanitize_url_for_log(current_url, is_private_download=True),
            )

            if use_cache and self._cache_ttl > 0:
                with self._cache_lock:
                    self._cache[cache_key] = (time.monotonic() + self._cache_ttl, exec_result)
            return exec_result

        except DownloadEngineError as exc:
            failed_stage = exc.failed_stage or 0
            log_error(
                logger,
                "PIPELINE",
                f"STAGE {failed_stage}" if failed_stage else "MANAGER",
                exc,
                message=f"Pipeline aborted [{exc.code.value}]",
                url=exc.resource_url or exc.source_url or source_url,
                is_private=(failed_stage >= 4),
            )
            for rec in stage_records:
                if rec["stage"] == failed_stage or rec["status"] in ("processing", "running"):
                    rec["status"] = "cancelled" if exc.code == DownloadErrorCode.DOWNLOAD_CANCELLED else "failed"
                    rec["progress"] = 0
                    rec["completed_at"] = datetime.now(timezone.utc).isoformat()
                    rec["error_code"] = exc.code.value
                    rec["error"] = exc.user_message
                    break
            if on_progress:
                on_progress([dict(r) for r in stage_records], failed_stage or None)
            exec_result.status = "cancelled" if exc.code == DownloadErrorCode.DOWNLOAD_CANCELLED else "failed"
            exec_result.failed_stage = failed_stage or None
            exec_result.error_code = exc.code.value
            exec_result.error = exc.user_message
            return exec_result

        except Exception as exc:
            log_error(logger, "PIPELINE", "MANAGER", exc, message="Unexpected pipeline failure", url=source_url)
            for rec in stage_records:
                if rec["status"] == "processing":
                    rec["status"] = "failed"
                    rec["error_code"] = DownloadErrorCode.RESOURCE_UNAVAILABLE.value
                    rec["error"] = str(exc)
                    exec_result.failed_stage = rec["stage"]
                    break
            exec_result.status = "failed"
            exec_result.error_code = DownloadErrorCode.RESOURCE_UNAVAILABLE.value
            exec_result.error = "Pipeline resolution failed unexpectedly."
            return exec_result

        finally:
            exec_result.duration_ms = (time.perf_counter() - t0) * 1000.0
            if is_owner:
                with self._inflight_lock:
                    self._inflight.pop(cache_key, None)
                    waiter.set()
