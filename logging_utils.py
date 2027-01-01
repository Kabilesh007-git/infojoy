"""Centralized debugging and console logging system for INFOJOY.

Provides:
- Consistent log format: [TIMESTAMP] [LEVEL] [MODULE] [STAGE] Message
- Environment-variable configuration (INFOJOY_LOG_LEVEL, INFOJOY_LOG_ENABLED, etc.)
- Automatic redaction of tokens, cookies, auth headers, credentials, and private URLs
- Helpers for HTTP request/response/redirect logging, URL extraction, function tracing,
  download progress logging, and structured error/traceback reporting
"""

from __future__ import annotations

import functools
import inspect
import logging
import os
import re
import sys
import time
import traceback
from typing import Any, Callable
from urllib.parse import urlparse

_SENSITIVE_PARAM_RE = re.compile(
    r"([?&](?:token|t|sig|signature|auth|authorization|cookie|key|secret|password|"
    r"api_key|apikey|access_token|refresh_token|session|sid|expires|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|hdnea|hdnts)=)[^&\s]+",
    re.IGNORECASE,
)

_URL_CREDENTIALS_RE = re.compile(r"(https?://)([^/@\s]+@)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_COOKIE_HEADER_RE = re.compile(r"((?:set-)?cookie\s*[:=]\s*)[^\r\n;]+", re.IGNORECASE)

_SENSITIVE_KEY_NAMES = frozenset({
    "password",
    "pass",
    "passwd",
    "secret",
    "token",
    "details_token",
    "stage1_token",
    "csrf_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "cookies",
    "session",
    "session_id",
    "access_token",
    "refresh_token",
    "signature",
    "sig",
})

_LOGGER_MODULE_MAP = {
    "infojoy.web": "API",
    "infojoy.pipeline": "PIPELINE",
    "infojoy.pipeline.manager": "PIPELINE",
    "infojoy.processor": "PROCESSOR",
    "infojoy.discovery": "DISCOVERY",
    "infojoy.downloader": "DOWNLOADER",
    "infojoy.download_manager": "DOWNLOADER",
    "infojoy.media_validator": "VALIDATOR",
    "infojoy.metadata_resolver": "METADATA",
    "infojoy.tmdb": "METADATA",
    "infojoy.security": "SECURITY",
    "infojoy.http": "HTTP",
    "infojoy.storage": "STORAGE",
    "infojoy.job_store": "JOB_STORE",
    "infojoy.watermark": "WATERMARK",
}


def is_production_env() -> bool:
    """Return True when running in a production / Vercel environment."""
    return (
        os.getenv("VERCEL") == "1"
        or os.getenv("VERCEL_ENV", "").lower() == "production"
        or os.getenv("INFOJOY_ENV", "").lower() == "production"
        or os.getenv("FLASK_ENV", "").lower() == "production"
    )


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def get_log_level() -> int:
    """Resolve configured log level from INFOJOY_LOG_LEVEL."""
    if not _env_bool("INFOJOY_LOG_ENABLED", True):
        return logging.CRITICAL + 10
    default_level = "WARNING" if is_production_env() else "INFO"
    level_name = os.getenv("INFOJOY_LOG_LEVEL", default_level).strip().upper()
    return getattr(logging, level_name, logging.INFO)


def should_log_traceback() -> bool:
    """Return True if full tracebacks should be printed (enabled by default in local dev)."""
    return _env_bool("INFOJOY_LOG_TRACEBACK", not is_production_env())


def should_log_private_urls() -> bool:
    """Return True if full private/signed download URLs may be logged (disabled in production)."""
    return _env_bool("INFOJOY_LOG_PRIVATE_URLS", not is_production_env())


def get_progress_log_interval() -> float:
    """Minimum seconds between download progress log lines."""
    try:
        return max(0.25, float(os.getenv("INFOJOY_LOG_PROGRESS_INTERVAL", "2.0") or "2.0"))
    except ValueError:
        return 2.0


def redact_sensitive(text: Any) -> str:
    """Redact tokens, cookies, auth headers, URL credentials, and sensitive query parameters."""
    if text is None:
        return ""
    cleaned = str(text)
    if not cleaned:
        return ""
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _SENSITIVE_PARAM_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _COOKIE_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def sanitize_url_for_log(url: Any, *, is_private_download: bool = False) -> str:
    """Sanitize a URL for safe console logging, hiding private/signed URLs in production."""
    if not url:
        return ""
    raw = str(url).strip()
    if not raw:
        return ""
    redacted = redact_sensitive(raw)
    if is_private_download and not should_log_private_urls():
        parsed = urlparse(redacted)
        host = parsed.netloc or "unknown-host"
        scheme = parsed.scheme or "https"
        return f"{scheme}://{host}/[REDACTED_PRIVATE_URL]"
    return redacted


def redact_dict(data: Any, *, max_len: int = 160) -> dict[str, Any]:
    """Return a shallow copy of a mapping with sensitive values redacted and long strings truncated."""
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in data.items():
        key_str = str(k)
        if key_str.lower() in _SENSITIVE_KEY_NAMES:
            out[key_str] = "[REDACTED]"
        elif isinstance(v, dict):
            out[key_str] = redact_dict(v, max_len=max_len)
        elif isinstance(v, str):
            val = redact_sensitive(v)
            if len(val) > max_len:
                val = val[:max_len] + "..."
            out[key_str] = val
        else:
            out[key_str] = v
    return out


def _format_arg_value(name: str, val: Any) -> str:
    if name.lower() in _SENSITIVE_KEY_NAMES:
        return "[REDACTED]"
    if isinstance(val, dict):
        return repr(redact_dict(val))
    if isinstance(val, str):
        cleaned = redact_sensitive(val)
        if len(cleaned) > 120:
            cleaned = cleaned[:120] + "..."
        return repr(cleaned)
    rep = redact_sensitive(repr(val))
    if len(rep) > 120:
        rep = rep[:120] + "..."
    return rep


def format_bytes(num_bytes: int | float | None) -> str:
    """Format a byte count into a human-readable string."""
    if num_bytes is None:
        return "Unknown"
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


def format_eta(seconds: int | float | None) -> str:
    """Format remaining seconds as HH:MM:SS or MM:SS."""
    if seconds is None or seconds < 0:
        return "Unknown"
    sec = int(seconds)
    mins, s = divmod(sec, 60)
    hrs, m = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class InfojoyFormatter(logging.Formatter):
    """Consistent INFOJOY formatter: [TIMESTAMP] [LEVEL] [MODULE] [STAGE] Message."""

    def __init__(self, datefmt: str = "%H:%M:%S") -> None:
        super().__init__(datefmt=datefmt)

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        level = record.levelname
        module_tag = getattr(record, "module_tag", None) or _LOGGER_MODULE_MAP.get(
            record.name,
            record.name.split(".")[-1].upper() if record.name else "APP",
        )
        stage_tag = getattr(record, "stage_tag", None) or "GENERAL"
        msg = redact_sensitive(record.getMessage())
        line = f"[{ts}] [{level}] [{module_tag}] [{stage_tag}] {msg}"
        if record.exc_info and should_log_traceback():
            tb_text = self.formatException(record.exc_info)
            line = f"{line}\n{redact_sensitive(tb_text)}"
        elif record.stack_info:
            line = f"{line}\n{self.formatStack(record.stack_info)}"
        return line


_CONFIGURED = False


def configure_logging(*, force: bool = False) -> logging.Logger:
    """Configure the INFOJOY logging hierarchy using environment variables."""
    global _CONFIGURED
    root_infojoy = logging.getLogger("infojoy")
    if _CONFIGURED and not force and root_infojoy.handlers:
        return root_infojoy

    level = get_log_level()
    root_infojoy.setLevel(level)

    formatter = InfojoyFormatter()
    if force:
        for h in list(root_infojoy.handlers):
            root_infojoy.removeHandler(h)

    if not root_infojoy.handlers:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(level)
        root_infojoy.addHandler(stream_handler)

        log_file = os.getenv("INFOJOY_LOG_FILE", "").strip()
        if log_file:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
                file_handler = logging.FileHandler(log_file, encoding="utf-8")
                file_handler.setFormatter(formatter)
                file_handler.setLevel(level)
                root_infojoy.addHandler(file_handler)
            except OSError:
                pass

    root_infojoy.propagate = False
    _CONFIGURED = True
    return root_infojoy


def get_logger(name: str) -> logging.Logger:
    """Return a configured INFOJOY logger."""
    configure_logging()
    return logging.getLogger(name)


def log_event(
    logger: logging.Logger,
    level: int,
    module_tag: str,
    stage_tag: str,
    message: str,
    *args: Any,
    exc_info: Any = None,
) -> None:
    """Emit a structured log record with explicit module and stage tags."""
    if not logger.isEnabledFor(level):
        return
    logger.log(
        level,
        message,
        *args,
        exc_info=exc_info,
        extra={"module_tag": module_tag, "stage_tag": stage_tag},
    )


def log_http_request(
    logger: logging.Logger,
    method: str,
    url: str,
    *,
    module_tag: str = "HTTP",
    stage_tag: str = "REQUEST",
    is_private: bool = False,
    level: int = logging.INFO,
) -> None:
    """Log an outgoing or incoming HTTP request with redacted URL."""
    safe_url = sanitize_url_for_log(url, is_private_download=is_private)
    log_event(logger, level, module_tag, stage_tag, "%s %s", str(method).upper(), safe_url)


def log_http_response(
    logger: logging.Logger,
    method: str,
    url: str,
    status_code: int,
    *,
    elapsed_ms: float | None = None,
    final_url: str | None = None,
    module_tag: str = "HTTP",
    stage_tag: str = "RESPONSE",
    is_private: bool = False,
    level: int = logging.INFO,
) -> None:
    """Log an HTTP response status code, timing, and optional final URL."""
    safe_url = sanitize_url_for_log(final_url or url, is_private_download=is_private)
    if elapsed_ms is not None:
        log_event(
            logger,
            level,
            module_tag,
            stage_tag,
            "Status: %s | %s %s (%.1f ms)",
            status_code,
            str(method).upper(),
            safe_url,
            elapsed_ms,
        )
    else:
        log_event(
            logger,
            level,
            module_tag,
            stage_tag,
            "Status: %s | %s %s",
            status_code,
            str(method).upper(),
            safe_url,
        )


def log_redirect(
    logger: logging.Logger,
    from_url: str,
    to_url: str,
    status_code: int,
    *,
    hop: int | None = None,
    module_tag: str = "HTTP",
    stage_tag: str = "REDIRECT",
    is_private: bool = False,
) -> None:
    """Log an HTTP redirect hop safely."""
    safe_from = sanitize_url_for_log(from_url, is_private_download=is_private)
    safe_to = sanitize_url_for_log(to_url, is_private_download=is_private)
    hop_txt = f"hop={hop} " if hop is not None else ""
    log_event(
        logger,
        logging.INFO,
        module_tag,
        stage_tag,
        "Redirect (%s%s): %s -> %s",
        hop_txt,
        status_code,
        safe_from,
        safe_to,
    )


def log_extracted_url(
    logger: logging.Logger,
    stage_tag: str,
    label: str,
    url: str | None,
    *,
    module_tag: str = "PIPELINE",
    is_private: bool = False,
) -> None:
    """Log an extracted URL or resource reference."""
    if not url:
        return
    safe_url = sanitize_url_for_log(url, is_private_download=is_private)
    log_event(logger, logging.INFO, module_tag, stage_tag, "Extracted %s: %s", label, safe_url)


def _extract_error_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return "unknown:0"
    frames = traceback.extract_tb(tb)
    if not frames:
        return "unknown:0"
    last = frames[-1]
    filename = os.path.basename(last.filename)
    return f"{filename}:{last.lineno} in {last.name}"


def log_error(
    logger: logging.Logger,
    module_tag: str,
    stage_tag: str,
    exc: BaseException,
    *,
    message: str | None = None,
    url: str | None = None,
    is_private: bool = False,
    level: int = logging.ERROR,
) -> None:
    """Log an exception with stage, exact file/line, original message, and optional traceback."""
    location = _extract_error_location(exc)
    exc_type = type(exc).__name__
    exc_msg = redact_sensitive(str(exc))
    prefix = f"{message} | " if message else ""
    url_part = f" | url={sanitize_url_for_log(url, is_private_download=is_private)}" if url else ""
    log_event(
        logger,
        level,
        module_tag,
        stage_tag,
        "%s%s at %s: %s%s",
        prefix,
        exc_type,
        location,
        exc_msg,
        url_part,
        exc_info=exc if should_log_traceback() else None,
    )


def log_function(
    module_tag: str,
    stage_tag: str,
    *,
    logger_name: str | None = None,
    redact_args: tuple[str, ...] = (),
    level: int = logging.INFO,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator that logs function entry (redacted params), completion, duration, status, and errors."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        fn_logger = get_logger(logger_name or f"infojoy.{module_tag.lower()}")
        sig = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if fn_logger.isEnabledFor(level):
                try:
                    bound = sig.bind_partial(*args, **kwargs)
                    params = []
                    for pname, pval in bound.arguments.items():
                        if pname in ("self", "cls"):
                            continue
                        if pname in redact_args or pname.lower() in _SENSITIVE_KEY_NAMES:
                            params.append(f"{pname}=[REDACTED]")
                        else:
                            params.append(f"{pname}={_format_arg_value(pname, pval)}")
                    param_str = ", ".join(params)
                except Exception:
                    param_str = ""
                log_event(
                    fn_logger,
                    level,
                    module_tag,
                    stage_tag,
                    "START %s(%s)",
                    func.__qualname__,
                    param_str,
                )

            t0 = time.perf_counter()
            try:
                result = func(*args, **kwargs)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if fn_logger.isEnabledFor(level):
                    status_repr = (
                        getattr(result, "status", None)
                        or (result.get("status") if isinstance(result, dict) else None)
                    )
                    if status_repr is None and isinstance(result, bool):
                        status_repr = "success" if result else "failed"
                    elif status_repr is None:
                        status_repr = "completed"
                    log_event(
                        fn_logger,
                        level,
                        module_tag,
                        stage_tag,
                        "DONE %s | status=%s | time=%.1fms",
                        func.__qualname__,
                        status_repr,
                        elapsed_ms,
                    )
                return result
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                log_error(
                    fn_logger,
                    module_tag,
                    stage_tag,
                    exc,
                    message=f"FAILED {func.__qualname__} after {elapsed_ms:.1f}ms",
                )
                raise

        return wrapper

    return decorator
