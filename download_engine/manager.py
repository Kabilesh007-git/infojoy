"""Thread-safe Download Manager for INFOJOY.

Coordinates:
- Validated state machine transitions
- Media validation before downloading
- Streaming chunked downloads with connection/read timeouts
- Accurate downloaded/total bytes, speed, and ETA
- Post-download file verification (never reporting 100% before verification)
- Cancellation, retry, concurrency limits, and job deduplication
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

import requests

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.media_validator import MediaValidationEngine, MediaValidationResult
from download_engine.states import DownloadState, DownloadStateMachine

logger = logging.getLogger("infojoy.download_manager")


@dataclass
class DownloadJob:
    """Thread-safe representation of a single download job."""

    job_id: str
    owner_id: str
    url: str
    filepath: str
    content_key: str = ""
    title: str = ""
    quality: str = ""
    state_machine: DownloadStateMachine = field(default_factory=DownloadStateMachine)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    downloaded_bytes: int = 0
    total_bytes: int = 0
    percentage: float = 0.0
    speed_bps: float = 0.0
    eta_seconds: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    @property
    def temp_filepath(self) -> str:
        return f"{self.filepath}.{self.job_id[:8]}.part"

    def snapshot(self) -> dict:
        with self.lock:
            state = self.state_machine.state.value
            return {
                "job_id": self.job_id,
                "owner_id": self.owner_id,
                "title": self.title,
                "quality": self.quality,
                "status": state,
                "running": self.state_machine.is_active,
                "completed": state == DownloadState.COMPLETED.value,
                "cancelled": state == DownloadState.CANCELLED.value,
                "downloaded_bytes": self.downloaded_bytes,
                "total_bytes": self.total_bytes,
                "percentage": self.percentage,
                "speed_bps": round(self.speed_bps, 2),
                "eta_seconds": self.eta_seconds,
                "error_code": self.error_code,
                "error": self.error_message,
            }


class DownloadManager:
    """Manages background download jobs with concurrency limits and deduplication."""

    CHUNK_SIZE = 256 * 1024  # 256 KB streaming chunks
    DEFAULT_TIMEOUT = (5.0, 30.0)

    def __init__(
        self,
        *,
        max_concurrent_jobs: int = 4,
        validator: MediaValidationEngine | None = None,
        session: requests.Session | None = None,
        on_state_change: Callable[[DownloadJob], None] | None = None,
    ) -> None:
        self._max_concurrent_jobs = max(1, int(max_concurrent_jobs))
        self._session = session or requests.Session()
        self._validator = validator or MediaValidationEngine(session=self._session)
        self._on_state_change = on_state_change
        self._registry_lock = threading.Lock()
        self._jobs: dict[str, DownloadJob] = {}

    def start_job(
        self,
        *,
        owner_id: str,
        url: str,
        filepath: str,
        content_key: str = "",
        title: str = "",
        quality: str = "",
        background: bool = True,
    ) -> DownloadJob:
        """Create and start a download job, deduplicating active jobs for the same content."""
        with self._registry_lock:
            if content_key:
                for existing in self._jobs.values():
                    if (
                        existing.owner_id == owner_id
                        and existing.content_key == content_key
                        and existing.state_machine.is_active
                    ):
                        return existing

            active_count = sum(1 for j in self._jobs.values() if j.state_machine.is_active)
            if active_count >= self._max_concurrent_jobs:
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    "Server download capacity reached. Please try again shortly.",
                    http_status=429,
                )

            job = DownloadJob(
                job_id=uuid.uuid4().hex,
                owner_id=owner_id,
                url=url,
                filepath=filepath,
                content_key=content_key,
                title=title,
                quality=quality,
            )
            self._jobs[job.job_id] = job

        if background:
            t = threading.Thread(
                target=self._execute_job,
                args=(job,),
                name=f"infojoy-dl-{job.job_id[:8]}",
                daemon=True,
            )
            t.start()
        else:
            self._execute_job(job)

        return job

    def get_job(self, job_id: str, *, owner_id: str | None = None) -> DownloadJob | None:
        with self._registry_lock:
            job = self._jobs.get(job_id)
        if job and owner_id is not None and job.owner_id != owner_id:
            return None
        return job

    def cancel_job(self, job_id: str, *, owner_id: str | None = None) -> bool:
        job = self.get_job(job_id, owner_id=owner_id)
        if not job:
            return False
        job.cancel_event.set()
        with job.lock:
            if job.state_machine.is_active:
                job.state_machine.transition(DownloadState.CANCELLED)
                job.error_code = DownloadErrorCode.DOWNLOAD_CANCELLED.value
                job.error_message = "Download cancelled."
                job.speed_bps = 0.0
                job.eta_seconds = None
                job.finished_at = time.time()
        self._notify(job)
        return True

    def _notify(self, job: DownloadJob) -> None:
        if self._on_state_change:
            try:
                self._on_state_change(job)
            except Exception:
                logger.exception("Error in on_state_change callback for job %s", job.job_id)

    def _execute_job(self, job: DownloadJob) -> None:
        try:
            if job.cancel_event.is_set():
                self._mark_cancelled(job)
                return

            with job.lock:
                job.state_machine.transition(DownloadState.VALIDATING)
            self._notify(job)

            validation: MediaValidationResult = self._validator.validate(job.url)

            if job.cancel_event.is_set():
                self._mark_cancelled(job)
                return

            with job.lock:
                job.total_bytes = validation.content_length or 0
                job.state_machine.transition(DownloadState.DOWNLOADING)
            self._notify(job)

            self._stream_to_disk(job, validation)

            if job.cancel_event.is_set():
                self._cleanup_temp(job)
                self._mark_cancelled(job)
                return

            self._verify_and_finalize(job, validation)
            with job.lock:
                job.percentage = 100.0
                job.speed_bps = 0.0
                job.eta_seconds = 0
                job.state_machine.transition(DownloadState.COMPLETED)
                job.finished_at = time.time()
            self._notify(job)

        except DownloadEngineError as exc:
            self._cleanup_temp(job)
            self._mark_failed(job, exc.code, exc.user_message)
        except Exception as exc:
            self._cleanup_temp(job)
            logger.exception("Unexpected error in download job %s", job.job_id)
            self._mark_failed(job, DownloadErrorCode.RESOURCE_UNAVAILABLE, str(exc))

    def _stream_to_disk(self, job: DownloadJob, validation: MediaValidationResult) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(job.filepath)), exist_ok=True)
        temp_path = job.temp_filepath
        start_time = time.monotonic()

        try:
            resp = self._session.get(
                validation.final_url,
                stream=True,
                timeout=self.DEFAULT_TIMEOUT,
                headers={"User-Agent": "INFOJOY-Downloader/2.0"},
            )
        except requests.Timeout as exc:
            raise DownloadEngineError(
                DownloadErrorCode.NETWORK_TIMEOUT,
                "Connection timed out during download.",
                http_status=504,
            ) from exc
        except requests.RequestException as exc:
            raise DownloadEngineError(
                DownloadErrorCode.RESOURCE_UNAVAILABLE,
                f"Download interrupted: {exc}",
                http_status=502,
            ) from exc

        try:
            if resp.status_code >= 400:
                raise DownloadEngineError(
                    DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    f"Server returned HTTP {resp.status_code} during download.",
                    http_status=502,
                )

            with open(temp_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                    if job.cancel_event.is_set():
                        return
                    if not chunk:
                        continue
                    fh.write(chunk)
                    elapsed = max(0.001, time.monotonic() - start_time)
                    with job.lock:
                        job.downloaded_bytes += len(chunk)
                        job.speed_bps = job.downloaded_bytes / elapsed
                        if job.total_bytes > 0:
                            # Never report 100% before verification completes
                            pct = (job.downloaded_bytes / job.total_bytes) * 100.0
                            job.percentage = min(99.9, round(pct, 2))
                            remaining = max(0, job.total_bytes - job.downloaded_bytes)
                            job.eta_seconds = int(remaining / job.speed_bps) if job.speed_bps > 0 else None
        except OSError as exc:
            raise DownloadEngineError(
                DownloadErrorCode.STORAGE_ERROR,
                f"Failed to write file to disk: {exc}",
                http_status=500,
            ) from exc
        finally:
            resp.close()

    def _verify_and_finalize(self, job: DownloadJob, validation: MediaValidationResult) -> None:
        temp_path = job.temp_filepath
        if not os.path.exists(temp_path):
            raise DownloadEngineError(
                DownloadErrorCode.FILE_VERIFICATION_FAILED,
                "Downloaded temporary file is missing.",
                http_status=500,
            )

        actual_size = os.path.getsize(temp_path)
        if actual_size <= 0:
            raise DownloadEngineError(
                DownloadErrorCode.FILE_VERIFICATION_FAILED,
                "Downloaded file is empty.",
                http_status=500,
            )

        if validation.content_length is not None and actual_size != validation.content_length:
            raise DownloadEngineError(
                DownloadErrorCode.FILE_VERIFICATION_FAILED,
                f"File size mismatch: expected {validation.content_length} bytes, got {actual_size} bytes.",
                http_status=500,
            )

        try:
            os.replace(temp_path, job.filepath)
        except OSError as exc:
            raise DownloadEngineError(
                DownloadErrorCode.STORAGE_ERROR,
                f"Failed to finalize downloaded file: {exc}",
                http_status=500,
            ) from exc

    @staticmethod
    def _cleanup_temp(job: DownloadJob) -> None:
        try:
            if os.path.exists(job.temp_filepath):
                os.remove(job.temp_filepath)
        except OSError:
            pass

    def _mark_cancelled(self, job: DownloadJob) -> None:
        with job.lock:
            if not job.state_machine.is_terminal:
                job.state_machine.transition(DownloadState.CANCELLED)
            job.error_code = DownloadErrorCode.DOWNLOAD_CANCELLED.value
            job.error_message = "Download cancelled."
            job.speed_bps = 0.0
            job.eta_seconds = None
            job.finished_at = time.time()
        self._notify(job)

    def _mark_failed(self, job: DownloadJob, code: DownloadErrorCode, message: str) -> None:
        with job.lock:
            if not job.state_machine.is_terminal:
                job.state_machine.transition(DownloadState.FAILED)
            job.error_code = code.value
            job.error_message = message
            job.speed_bps = 0.0
            job.eta_seconds = None
            job.finished_at = time.time()
        self._notify(job)
