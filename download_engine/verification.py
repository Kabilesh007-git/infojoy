"""File verification helper for INFOJOY downloads."""

from __future__ import annotations

import os
from dataclasses import dataclass

from download_engine.errors import DownloadEngineError, DownloadErrorCode


@dataclass
class VerificationResult:
    filepath: str
    actual_size: int
    expected_size: int | None
    verified: bool


def verify_downloaded_file(
    filepath: str,
    *,
    expected_size: int | None = None,
) -> VerificationResult:
    """Verify that a downloaded file exists, is non-empty, and matches expected size."""
    if not filepath or not os.path.exists(filepath):
        raise DownloadEngineError(
            DownloadErrorCode.FILE_VERIFICATION_FAILED,
            "Downloaded file is missing.",
            http_status=500,
        )

    actual_size = os.path.getsize(filepath)
    if actual_size <= 0:
        raise DownloadEngineError(
            DownloadErrorCode.FILE_VERIFICATION_FAILED,
            "Downloaded file is empty.",
            http_status=500,
        )

    if expected_size is not None and expected_size > 0 and actual_size != expected_size:
        raise DownloadEngineError(
            DownloadErrorCode.FILE_VERIFICATION_FAILED,
            f"File size mismatch: expected {expected_size} bytes, got {actual_size} bytes.",
            http_status=500,
            details={"expected_size": expected_size, "actual_size": actual_size},
        )

    return VerificationResult(
        filepath=filepath,
        actual_size=actual_size,
        expected_size=expected_size,
        verified=True,
    )
