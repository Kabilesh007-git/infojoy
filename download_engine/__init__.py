"""Modular download engine for INFOJOY.

Provides:
- Structured error codes and exceptions (``errors``)
- Validated download state machine (``states``)
- Page metadata resolver (``metadata_resolver``)
- Media validation engine (``media_validator``)
- Thread-safe download manager (``manager``)
"""

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.states import DownloadState, DownloadStateMachine, InvalidStateTransitionError
from download_engine.metadata_resolver import PageMetadataResolver, ResolvedMediaMetadata
from download_engine.media_validator import MediaValidationEngine, MediaValidationResult
from download_engine.progress_manager import ProgressManager, ProgressSnapshot
from download_engine.verification import VerificationResult, verify_downloaded_file
from download_engine.manager import DownloadManager, DownloadJob
from download_engine.pipeline import PipelineExecutionResult, PipelineManager

__all__ = [
    "DownloadEngineError",
    "DownloadErrorCode",
    "DownloadState",
    "DownloadStateMachine",
    "InvalidStateTransitionError",
    "PageMetadataResolver",
    "ResolvedMediaMetadata",
    "MediaValidationEngine",
    "MediaValidationResult",
    "ProgressManager",
    "ProgressSnapshot",
    "VerificationResult",
    "verify_downloaded_file",
    "DownloadManager",
    "DownloadJob",
    "PipelineManager",
    "PipelineExecutionResult",
]
