"""INFOJOY Video Watermark Tools (standalone module for authorized video editing).

This module is intentionally decoupled from ``downloader.py``. It NEVER modifies
downloaded videos automatically and ALWAYS preserves the original input file by
writing outputs to a separate destination path.

Legal / Authorization Notice:
    Use this module only on videos you own or have explicit permission to edit.
    Do NOT use watermark removal to strip copyright, ownership, or attribution
    marks from third-party content without authorization.

Dependencies:
    Uses the system ``ffmpeg`` / ``ffprobe`` binaries (or optional
    ``imageio-ffmpeg``) when available. If ``ffmpeg`` is not installed,
    functions raise ``FFmpegUnavailableError`` with clear instructions.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

logger = logging.getLogger("infojoy.watermark")

SUPPORTED_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"})
REMOVAL_MODES = frozenset({"delogo", "smooth_blur", "box_blur"})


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
    regions_applied: int = 1
    mode: str = "delogo"


@dataclass(frozen=True)
class VideoProbeInfo:
    """Basic stream metadata probed from a video file."""

    width: int
    height: int
    duration: float
    fps: float
    has_audio: bool
    codec: str = ""


@dataclass(frozen=True)
class WatermarkRegion:
    """Normalized bounding box (and optional time window) for watermark removal."""

    x: int
    y: int
    width: int
    height: int
    start_time: Optional[float] = None
    end_time: Optional[float] = None


def _resolve_ffmpeg_bin() -> Optional[str]:
    env_bin = (os.getenv("INFOJOY_FFMPEG_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    which_bin = shutil.which("ffmpeg")
    if which_bin:
        return which_bin
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    return None


def _resolve_ffprobe_bin() -> Optional[str]:
    env_bin = (os.getenv("INFOJOY_FFPROBE_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    return shutil.which("ffprobe")


def is_ffmpeg_available() -> bool:
    """Return True if ``ffmpeg`` is available."""
    return _resolve_ffmpeg_bin() is not None


def _get_ffmpeg_bin() -> str:
    binary = _resolve_ffmpeg_bin()
    if not binary:
        raise FFmpegUnavailableError(
            "ffmpeg is not installed or not on PATH. Install ffmpeg to enable "
            "server-side video watermark processing (e.g., 'winget install Gyan.FFmpeg' on "
            "Windows, 'brew install ffmpeg' on macOS, or 'apt install ffmpeg' on Linux), "
            "or use the built-in browser Watermark Studio."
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


def probe_video(input_path: str) -> Optional[VideoProbeInfo]:
    """Probe video dimensions, duration, fps, and audio presence via ffprobe/ffmpeg."""
    src = Path(input_path).expanduser().resolve()
    if not src.is_file():
        return None

    ffprobe_bin = _resolve_ffprobe_bin()
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type,codec_name,width,height,r_frame_rate:format=duration",
                    "-of",
                    "json",
                    str(src),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                streams = data.get("streams") or []
                v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
                has_audio = any(s.get("codec_type") == "audio" for s in streams)
                if v_stream and v_stream.get("width") and v_stream.get("height"):
                    fps = 30.0
                    rate_raw = str(v_stream.get("r_frame_rate") or "")
                    if "/" in rate_raw:
                        num, den = rate_raw.split("/", 1)
                        if num.isdigit() and den.isdigit() and int(den) > 0:
                            fps = round(int(num) / int(den), 3)
                    duration = float((data.get("format") or {}).get("duration") or 0.0)
                    return VideoProbeInfo(
                        width=int(v_stream["width"]),
                        height=int(v_stream["height"]),
                        duration=max(0.0, duration),
                        fps=max(1.0, fps),
                        has_audio=has_audio,
                        codec=str(v_stream.get("codec_name") or ""),
                    )
        except Exception as exc:
            logger.debug("ffprobe failed for %s: %s", src.name, exc)

    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        return None

    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-i", str(src)],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        stderr = proc.stderr or ""
        dim_m = re.search(r"Video:\s*([^\s,]+).*?,\s*(\d{2,5})x(\d{2,5})\b", stderr)
        dur_m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
        fps_m = re.search(r"(\d+(?:\.\d+)?)\s*fps\b", stderr)
        has_audio = "Audio:" in stderr
        if dim_m:
            dur = 0.0
            if dur_m:
                dur = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))
            return VideoProbeInfo(
                width=int(dim_m.group(2)),
                height=int(dim_m.group(3)),
                duration=dur,
                fps=float(fps_m.group(1)) if fps_m else 30.0,
                has_audio=has_audio,
                codec=dim_m.group(1),
            )
    except Exception as exc:
        logger.debug("ffmpeg probe fallback failed for %s: %s", src.name, exc)

    return None


def clamp_delogo_region(
    x: int,
    y: int,
    width: int,
    height: int,
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
) -> tuple[int, int, int, int]:
    """Clamp a watermark bounding box so ffmpeg's ``delogo`` filter never goes out of bounds.

    FFmpeg's ``delogo`` samples a 1px border outside the box, so it requires:
    ``x >= 1``, ``y >= 1``, ``x + width <= frame_width - 1``, ``y + height <= frame_height - 1``.
    """
    x, y, width, height = int(x), int(y), int(width), int(height)
    if width <= 0 or height <= 0:
        raise ValueError("Bounding box dimensions must satisfy width>0 and height>0.")
    if x < 0 or y < 0:
        raise ValueError("Bounding box coordinates must satisfy x>=0 and y>=0.")

    if frame_width and frame_width >= 6:
        x = max(1, min(x, frame_width - 3))
        max_w = max(2, frame_width - x - 1)
        width = max(2, min(width, max_w))
    else:
        x = max(1, x)
        width = max(2, width)

    if frame_height and frame_height >= 6:
        y = max(1, min(y, frame_height - 3))
        max_h = max(2, frame_height - y - 1)
        height = max(2, min(height, max_h))
    else:
        y = max(1, y)
        height = max(2, height)

    return x, y, width, height


def normalize_regions(
    *,
    x: Optional[int] = None,
    y: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    regions: Optional[Sequence[dict]] = None,
    frame_width: Optional[int] = None,
    frame_height: Optional[int] = None,
) -> list[WatermarkRegion]:
    """Validate and normalize single or multiple watermark removal regions."""
    raw_items: list[dict] = []
    if regions:
        for item in regions:
            if not isinstance(item, dict):
                raise ValueError("Each region entry must be an object with x, y, width, height.")
            raw_items.append(item)
    elif x is not None and y is not None and width is not None and height is not None:
        raw_items.append({"x": x, "y": y, "width": width, "height": height})
    else:
        raise ValueError("At least one watermark region (x, y, width, height) is required.")

    normalized: list[WatermarkRegion] = []
    for item in raw_items[:12]:
        rx = int(item.get("x", 0))
        ry = int(item.get("y", 0))
        rw = int(item.get("width", item.get("w", 0)))
        rh = int(item.get("height", item.get("h", 0)))
        cx, cy, cw, ch = clamp_delogo_region(
            rx, ry, rw, rh, frame_width=frame_width, frame_height=frame_height
        )
        start_raw = item.get("start_time")
        end_raw = item.get("end_time")
        st = float(start_raw) if start_raw not in (None, "") else None
        et = float(end_raw) if end_raw not in (None, "") else None
        if st is not None and st < 0:
            st = 0.0
        if et is not None and st is not None and et <= st:
            raise ValueError("Region end_time must be greater than start_time.")
        normalized.append(
            WatermarkRegion(x=cx, y=cy, width=cw, height=ch, start_time=st, end_time=et)
        )
    return normalized


def _enable_expr(region: WatermarkRegion) -> str:
    if region.start_time is not None and region.end_time is not None:
        return f":enable='between(t,{region.start_time:.3f},{region.end_time:.3f})'"
    if region.start_time is not None:
        return f":enable='gte(t,{region.start_time:.3f})'"
    if region.end_time is not None:
        return f":enable='lte(t,{region.end_time:.3f})'"
    return ""


def build_removal_filter(
    regions: Sequence[WatermarkRegion],
    *,
    mode: str = "delogo",
    strength: int = 5,
) -> tuple[str, bool]:
    """Build an ffmpeg video filter string. Returns (filter_spec, is_complex_graph)."""
    clean_mode = (mode or "delogo").strip().lower()
    if clean_mode not in REMOVAL_MODES:
        raise ValueError(f"Unsupported removal mode '{mode}'. Choose from: {', '.join(sorted(REMOVAL_MODES))}")

    strength = max(1, min(10, int(strength)))

    if clean_mode == "delogo":
        chain = [
            f"delogo=x={r.x}:y={r.y}:w={r.width}:h={r.height}{_enable_expr(r)}"
            for r in regions
        ]
        return ",".join(chain), False

    # Complex filtergraph for smooth_blur (delogo + feathered blur pass) or box_blur
    blur_radius = max(4, min(28, strength * 2 + 2))
    steps: list[str] = []
    cur_label = "0:v"

    if clean_mode == "smooth_blur":
        delogo_chain = ",".join(
            f"delogo=x={r.x}:y={r.y}:w={r.width}:h={r.height}{_enable_expr(r)}"
            for r in regions
        )
        steps.append(f"[{cur_label}]{delogo_chain}[dl0]")
        cur_label = "dl0"
        blur_radius = max(2, min(14, strength + 2))

    for idx, r in enumerate(regions):
        main_lbl = f"m{idx}"
        crop_src = f"csrc{idx}"
        blurred_lbl = f"blr{idx}"
        out_lbl = f"vout{idx}"
        enable_opt = _enable_expr(r)
        steps.append(f"[{cur_label}]split=2[{main_lbl}][{crop_src}]")
        steps.append(
            f"[{crop_src}]crop={r.width}:{r.height}:{r.x}:{r.y},"
            f"boxblur=luma_radius={blur_radius}:luma_power=2[{blurred_lbl}]"
        )
        steps.append(f"[{main_lbl}][{blurred_lbl}]overlay={r.x}:{r.y}{enable_opt}[{out_lbl}]")
        cur_label = out_lbl

    return ";".join(steps), True


def _escape_drawtext(text: str) -> str:
    """Escape characters special to ffmpeg's drawtext filter."""
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def _encoding_args_for_output(dst: Path) -> list[str]:
    ext = dst.suffix.lower()
    if ext in {".mp4", ".m4v", ".mov"}:
        return [
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-c:a", "copy",
        ]
    if ext == ".webm":
        return ["-c:v", "libvpx-vp9", "-crf", "28", "-b:v", "0", "-c:a", "libopus"]
    return ["-c:a", "copy"]


def _run_ffmpeg_to_output(
    cmd: list[str],
    tmp_output: Path,
    final_output: Path,
    *,
    duration: float = 0.0,
    on_progress: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> int:
    try:
        if on_progress is None and cancel_event is None:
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
        else:
            progress_cmd = [cmd[0], "-progress", "pipe:1", "-nostats"] + cmd[1:]
            proc = subprocess.Popen(
                progress_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            stderr_lines: list[str] = []

            def _drain_stderr():
                assert proc.stderr is not None
                for line in proc.stderr:
                    stderr_lines.append(line.rstrip())
                    if len(stderr_lines) > 30:
                        stderr_lines.pop(0)

            stderr_t = threading.Thread(target=_drain_stderr, daemon=True)
            stderr_t.start()

            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if cancel_event is not None and cancel_event.is_set():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        raise WatermarkToolError("Video processing cancelled.")
                    stripped = line.strip()
                    if stripped.startswith("out_time_us=") and duration > 0 and on_progress:
                        try:
                            us = int(stripped.split("=", 1)[1])
                            pct = max(0.0, min(99.0, (us / 1_000_000.0) / duration * 100.0))
                            on_progress(round(pct, 1), "Processing video frames...")
                        except ValueError:
                            pass
                rc = proc.wait(timeout=600)
                stderr_t.join(timeout=2)
                if cancel_event is not None and cancel_event.is_set():
                    raise WatermarkToolError("Video processing cancelled.")
                if rc != 0:
                    err_tail = stderr_lines[-3:]
                    detail = " | ".join(err_tail) if err_tail else f"exit code {rc}"
                    logger.warning("ffmpeg failed: %s", detail)
                    raise WatermarkToolError(f"Video processing failed: {detail}")
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                raise WatermarkToolError("Video processing timed out.") from exc

        if not tmp_output.is_file() or tmp_output.stat().st_size == 0:
            raise WatermarkToolError("Video processing produced an empty output file.")

        os.replace(tmp_output, final_output)
        if on_progress:
            on_progress(100.0, "Completed")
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
        *_encoding_args_for_output(dst),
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
        mode="drawtext",
    )


def remove_authorized_watermark(
    input_path: str,
    output_path: str,
    *,
    x: Optional[int] = None,
    y: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    regions: Optional[Sequence[dict]] = None,
    mode: str = "delogo",
    strength: int = 5,
    authorized: bool = False,
    ownership_note: Optional[str] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> WatermarkResult:
    """Remove one or more watermark regions from a video you explicitly own or may edit.

    This workflow requires ``authorized=True`` as an explicit confirmation that
    the caller owns the video or holds permission to edit it. It clamps boxes
    inside frame boundaries, supports multi-region & timed removal, never modifies
    ``input_path``, and writes atomically to ``output_path``.
    """
    if not authorized:
        raise AuthorizationRequiredError(
            "Watermark removal requires explicit authorization (authorized=True) "
            "confirming you own the video or have permission to edit it."
        )

    src, dst = _validate_paths(input_path, output_path)
    ffmpeg_bin = _get_ffmpeg_bin()
    probe = probe_video(str(src))

    norm_regions = normalize_regions(
        x=x,
        y=y,
        width=width,
        height=height,
        regions=regions,
        frame_width=probe.width if probe else None,
        frame_height=probe.height if probe else None,
    )
    filter_spec, is_complex = build_removal_filter(
        norm_regions, mode=mode, strength=strength
    )

    fd, tmp_name = tempfile.mkstemp(suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd = [ffmpeg_bin, "-y", "-i", str(src)]
    if is_complex:
        final_label = f"vout{len(norm_regions) - 1}"
        cmd.extend(["-filter_complex", filter_spec, "-map", f"[{final_label}]"])
        if probe is None or probe.has_audio:
            cmd.extend(["-map", "0:a?"])
    else:
        cmd.extend(["-vf", filter_spec])

    cmd.extend(_encoding_args_for_output(dst))
    cmd.append(str(tmp_path))

    logger.info(
        "Applying authorized %s on %d region(s) note=%r -> %s",
        mode,
        len(norm_regions),
        (ownership_note or ""),
        dst.name,
    )
    size = _run_ffmpeg_to_output(
        cmd,
        tmp_path,
        dst,
        duration=probe.duration if probe else 0.0,
        on_progress=on_progress,
        cancel_event=cancel_event,
    )
    return WatermarkResult(
        input_path=str(src),
        output_path=str(dst),
        operation="remove_authorized_watermark",
        original_preserved=True,
        bytes_written=size,
        regions_applied=len(norm_regions),
        mode=(mode or "delogo").strip().lower(),
    )
