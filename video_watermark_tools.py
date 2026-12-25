"""INFOJOY Video Watermark Tools (standalone module for authorized video editing).

This module is intentionally decoupled from ``downloader.py``. It NEVER modifies
downloaded videos automatically and ALWAYS preserves the original input file by
writing outputs to a separate destination path.

Legal / Authorization Notice:
    Use this module only on videos you own or have explicit permission to edit.
    Do NOT use watermark removal to strip copyright, ownership, or attribution
    marks from third-party content without authorization.

Dependencies:
    Uses the system ``ffmpeg`` binary when available (no extra Python packages
    required). If ``ffmpeg`` is not installed, functions raise
    ``FFmpegUnavailableError`` with clear installation instructions.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("infojoy.watermark")

SUPPORTED_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"})


class WatermarkToolError(RuntimeError):
    """Base error for video watermark processing failures."""


class FFmpegUnavailableError(WatermarkToolError):
    """Raised when the ffmpeg executable is not installed on the host."""


class UnsupportedFormatError(WatermarkToolError):
    """Raised when the input or output video container is not supported."""


class AuthorizationRequiredError(WatermarkToolError):
    """Raised when watermark removal is invoked without explicit authorization."""


@dataclass(frozen=True)
class WatermarkResult:
    """Result metadata for a completed watermark operation."""

    input_path: str
    output_path: str
    operation: str
    original_preserved: bool
    bytes_written: int


def is_ffmpeg_available() -> bool:
    """Return True if ``ffmpeg`` is available on PATH."""
    return shutil.which("ffmpeg") is not None


def _get_ffmpeg_bin() -> str:
    binary = shutil.which("ffmpeg")
    if not binary:
        raise FFmpegUnavailableError(
            "ffmpeg is not installed or not on PATH. Install ffmpeg to enable "
            "video watermark processing (e.g., 'winget install Gyan.FFmpeg' on "
            "Windows, 'brew install ffmpeg' on macOS, or 'apt install ffmpeg' on Linux)."
        )
    return binary


def _validate_paths(input_path: str, output_path: str) -> tuple[Path, Path]:
    src = Path(input_path).expanduser().resolve()
    dst = Path(output_path).expanduser().resolve()

    if not src.is_file():
        raise FileNotFoundError(f"Input video not found: {src}")

    if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise UnsupportedFormatError(
            f"Unsupported input format '{src.suffix}'. "
            f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    if dst.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise UnsupportedFormatError(
            f"Unsupported output format '{dst.suffix}'. "
            f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    if src == dst:
        raise ValueError("Output path must differ from input path to preserve the original video.")

    dst.parent.mkdir(parents=True, exist_ok=True)
    return src, dst


def _escape_drawtext(text: str) -> str:
    """Escape characters special to ffmpeg's drawtext filter."""
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def _run_ffmpeg_to_output(cmd: list[str], tmp_output: Path, final_output: Path) -> int:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or "").strip().splitlines()[-3:]
            detail = " | ".join(err_tail) if err_tail else f"exit code {proc.returncode}"
            logger.warning("ffmpeg failed: %s", detail)
            raise WatermarkToolError(f"Video processing failed: {detail}")

        if not tmp_output.is_file() or tmp_output.stat().st_size == 0:
            raise WatermarkToolError("Video processing produced an empty output file.")

        os.replace(tmp_output, final_output)
        return final_output.stat().st_size
    except subprocess.TimeoutExpired as exc:
        raise WatermarkToolError("Video processing timed out.") from exc
    finally:
        if tmp_output.exists():
            try:
                tmp_output.unlink()
            except OSError:
                pass


def add_infojoy_watermark(
    input_path: str,
    output_path: str,
    *,
    text: str = "INFOJOY",
    position: str = "bottom_right",
    opacity: float = 0.65,
    font_size: int = 28,
    margin: int = 24,
) -> WatermarkResult:
    """Add a custom text watermark (default: 'INFOJOY') to a user-owned video.

    Always preserves ``input_path`` and writes atomically to ``output_path``.
    """
    src, dst = _validate_paths(input_path, output_path)
    ffmpeg_bin = _get_ffmpeg_bin()

    clean_text = (text or "INFOJOY").strip()
    if not clean_text:
        raise ValueError("Watermark text cannot be empty.")

    opacity = max(0.05, min(1.0, float(opacity)))
    font_size = max(10, min(120, int(font_size)))
    margin = max(0, min(200, int(margin)))

    positions = {
        "top_left": f"x={margin}:y={margin}",
        "top_right": f"x=w-tw-{margin}:y={margin}",
        "bottom_left": f"x={margin}:y=h-th-{margin}",
        "bottom_right": f"x=w-tw-{margin}:y=h-th-{margin}",
        "center": "x=(w-tw)/2:y=(h-th)/2",
    }
    if position not in positions:
        raise ValueError(f"Invalid position '{position}'. Choose from: {', '.join(positions)}")

    escaped = _escape_drawtext(clean_text)
    drawtext_filter = (
        f"drawtext=text='{escaped}':fontcolor=white@{opacity:.2f}:"
        f"fontsize={font_size}:{positions[position]}:"
        "shadowcolor=black@0.45:shadowx=2:shadowy=2"
    )

    fd, tmp_name = tempfile.mkstemp(suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src),
        "-vf",
        drawtext_filter,
        "-c:a",
        "copy",
        str(tmp_path),
    ]

    logger.info("Adding '%s' watermark (%s) -> %s", clean_text, position, dst.name)
    size = _run_ffmpeg_to_output(cmd, tmp_path, dst)
    return WatermarkResult(
        input_path=str(src),
        output_path=str(dst),
        operation="add_text_watermark",
        original_preserved=True,
        bytes_written=size,
    )


def remove_authorized_watermark(
    input_path: str,
    output_path: str,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    authorized: bool = False,
    ownership_note: Optional[str] = None,
) -> WatermarkResult:
    """Remove a watermark region from a video you explicitly own or may edit.

    This workflow requires ``authorized=True`` as an explicit confirmation that
    the caller owns the video or holds permission to edit it. It uses ffmpeg's
    ``delogo`` filter, never modifies ``input_path``, and writes atomically to
    ``output_path``.
    """
    if not authorized:
        raise AuthorizationRequiredError(
            "Watermark removal requires explicit authorization (authorized=True) "
            "confirming you own the video or have permission to edit it."
        )

    src, dst = _validate_paths(input_path, output_path)
    ffmpeg_bin = _get_ffmpeg_bin()

    x, y, width, height = int(x), int(y), int(width), int(height)
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError("Bounding box coordinates must satisfy x>=0, y>=0, width>0, height>0.")

    delogo_filter = f"delogo=x={x}:y={y}:w={width}:h={height}"

    fd, tmp_name = tempfile.mkstemp(suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src),
        "-vf",
        delogo_filter,
        "-c:a",
        "copy",
        str(tmp_path),
    ]

    logger.info(
        "Applying authorized delogo region (%d,%d %dx%d) note=%r -> %s",
        x, y, width, height, (ownership_note or ""), dst.name,
    )
    size = _run_ffmpeg_to_output(cmd, tmp_path, dst)
    return WatermarkResult(
        input_path=str(src),
        output_path=str(dst),
        operation="remove_authorized_watermark",
        original_preserved=True,
        bytes_written=size,
    )
