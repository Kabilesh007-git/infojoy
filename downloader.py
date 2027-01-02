import hashlib
import json
import logging
import os
import queue
import random
import socket
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
import urllib3.exceptions

from download_engine.errors import DownloadErrorCode
from download_engine.fair_scheduler import get_fair_connection_budget
from logging_utils import (
    format_bytes,
    get_logger,
    get_progress_log_interval,
    log_error,
    log_event,
    sanitize_url_for_log,
)
from security import assert_safe_url, safe_session_request

logger = get_logger("infojoy.downloader")
_FINALIZE_LOCK = threading.Lock()
_FOLDER_CACHE_LOCK = threading.Lock()
_FOLDER_CACHE: dict[tuple[str, bool], tuple[float, str]] = {}
_FOLDER_CACHE_TTL = 30.0
_ACTIVE_DOWNLOAD_LOCK = threading.Lock()
_ACTIVE_DOWNLOAD_COUNT = 0
_PERSISTENT_THREAD_LOCAL = threading.local()


def get_active_download_count() -> int:
    with _ACTIVE_DOWNLOAD_LOCK:
        return _ACTIVE_DOWNLOAD_COUNT


def classify_download_error(exc: Exception) -> tuple[str, str]:
    """Map an exception to a canonical (DownloadErrorCode.value, user_message)."""
    msg = str(exc or "").strip()
    lower = msg.lower()

    if isinstance(exc, requests.exceptions.Timeout):
        return DownloadErrorCode.NETWORK_TIMEOUT.value, "Connection timed out while downloading from media server."

    if isinstance(exc, requests.exceptions.HTTPError):
        sc = exc.response.status_code if getattr(exc, "response", None) is not None else 0
        if sc == 403:
            return DownloadErrorCode.UPSTREAM_FORBIDDEN.value, "Media server denied access (HTTP 403). Search again to refresh the link."
        if sc == 404:
            return DownloadErrorCode.PAGE_NOT_FOUND.value, "Media file was not found on the server (HTTP 404)."
        if sc == 429:
            return DownloadErrorCode.RATE_LIMITED.value, "Media server is rate-limiting requests (HTTP 429). Please retry shortly."
        if 500 <= sc < 600:
            return DownloadErrorCode.UPSTREAM_SERVER_ERROR.value, f"Media server returned an upstream error (HTTP {sc})."
        return DownloadErrorCode.RESOURCE_UNAVAILABLE.value, f"Media server rejected the download request (HTTP {sc or 'error'})."

    if isinstance(exc, requests.exceptions.ConnectionError):
        if "nameresolutionerror" in lower or "getaddrinfo" in lower or "failed to resolve" in lower or "name or service not known" in lower:
            return DownloadErrorCode.DNS_FAILURE.value, "Could not resolve the media server hostname (DNS failure)."
        return DownloadErrorCode.RESOURCE_UNAVAILABLE.value, "Could not connect to the media server."

    if isinstance(exc, ValueError):
        if "incomplete download" in lower or "zero bytes" in lower:
            return DownloadErrorCode.FILE_VERIFICATION_FAILED.value, msg
        return DownloadErrorCode.RESOURCE_UNAVAILABLE.value, msg or "Invalid download state."

    if isinstance(exc, OSError):
        if "incomplete" in lower or "stream ended prematurely" in lower:
            return DownloadErrorCode.FILE_VERIFICATION_FAILED.value, msg
        return DownloadErrorCode.STORAGE_ERROR.value, "A local storage error occurred while saving the file."

    return DownloadErrorCode.RESOURCE_UNAVAILABLE.value, "Download failed due to a network or server error."


class _RangeNotSupportedError(Exception):
    """Raised when a server ignores Range headers and responds with 200 OK."""


class _DownloadCancelledError(Exception):
    """Raised internally when a download is cancelled mid-flight."""


def get_download_folder():
    """Return a writable INFOJOY download directory with safe fallbacks."""
    custom_dir = os.getenv("INFOJOY_DOWNLOAD_DIR") or ""
    is_vercel = (
        os.getenv("VERCEL") == "1"
        or os.getenv("VERCEL_ENV") is not None
    )
    cache_key = (custom_dir, is_vercel)
    now = time.monotonic()
    with _FOLDER_CACHE_LOCK:
        cached = _FOLDER_CACHE.get(cache_key)
        if cached and now < cached[0] and os.path.isdir(cached[1]):
            return cached[1]

    candidates = []
    if custom_dir:
        candidates.append(custom_dir)
    if is_vercel:
        candidates.append("/tmp/Infojoy")
    else:
        candidates.append(os.path.join(os.path.expanduser("~"), "Downloads", "Infojoy"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads"))
        candidates.append(os.path.join(os.environ.get("TEMP", "/tmp"), "Infojoy"))

    for folder in candidates:
        try:
            os.makedirs(folder, exist_ok=True)
            test_probe = os.path.join(folder, f".write_test_{os.getpid()}_{uuid.uuid4().hex[:8]}")
            with open(test_probe, "wb") as f:
                f.write(b"")
            os.remove(test_probe)
            with _FOLDER_CACHE_LOCK:
                _FOLDER_CACHE[cache_key] = (now + _FOLDER_CACHE_TTL, folder)
            return folder
        except OSError:
            continue

    raise PermissionError("No writable download directory available")


class MovieDownloader:
    """Adaptive multi-connection movie downloader with resume, integrity checks, and fast cancel."""

    DEFAULT_WORKERS = int(os.getenv("INFOJOY_DOWNLOAD_WORKERS", "12") or "12")
    CONNECT_TIMEOUT = max(2.0, float(os.getenv("INFOJOY_CONNECT_TIMEOUT", "8.0") or "8.0"))
    READ_TIMEOUT = max(5.0, float(os.getenv("INFOJOY_READ_TIMEOUT", "20.0") or "20.0"))
    GLOBAL_STREAM_BUDGET = max(8, int(os.getenv("INFOJOY_GLOBAL_STREAM_BUDGET", "24") or "24"))
    READ_CHUNK_SIZE = 256 * 1024           # 256 KB network read for low RAM + fast cancel + backpressure
    WRITE_BUFFER_SIZE = 512 * 1024         # 512 KB buffered disk writes (8x lower per-worker RAM)
    MIN_MULTIPART_SIZE = 2 * 1024 * 1024   # 2 MB threshold for parallel ranges
    SEGMENT_TARGET_SIZE = 4 * 1024 * 1024  # Default target; scaled adaptively by file size
    MAX_SEGMENTS = 256                     # Dynamic work-stealing queue cap
    PROGRESS_FLUSH_BYTES = 512 * 1024      # Batch lock updates every 512 KB
    META_SAVE_INTERVAL = 0.75              # Throttle resume meta disk writes to avoid NTFS/fsync stalls
    STATUS_INTERVAL = 0.2                  # Smooth live progress updates
    SPEED_TARGET_MBPS = 3.0                # Sustained throughput target (MB/s)

    def __init__(self, movie_data, max_workers=DEFAULT_WORKERS, owner_id=None, job_id=None, session_dir=None, temp_filepath=None):
        self.data = movie_data
        self.max_workers = max(1, min(16, int(max_workers)))
        self.owner_id = str(owner_id or "")
        self.job_id = str(job_id or "")
        self._budget_job_id = self.job_id or f"dl_{id(self)}_{uuid.uuid4().hex[:8]}"
        self._budget_owner_id = self.owner_id or f"anon_{self._budget_job_id}"

        self.url = getattr(movie_data, "f_link", None)
        if self.url:
            self.url = str(self.url).strip()

        raw_name = (
            getattr(movie_data, "details", {}).get("Movie")
            if isinstance(getattr(movie_data, "details", None), dict)
            else None
        ) or getattr(movie_data, "movie_name", "movie")

        self.movie_name = str(raw_name).strip() or "movie"
        self.quality = str(getattr(movie_data, "quality", "") or "").strip()

        self.is_vercel = (
            os.getenv("VERCEL") == "1"
            or os.getenv("VERCEL_ENV") is not None
        )

        if session_dir:
            self.folder = os.path.realpath(str(session_dir))
            os.makedirs(self.folder, exist_ok=True)
        else:
            base_folder = get_download_folder()
            if self.owner_id:
                owner_dir_tag = hashlib.sha256(self.owner_id.encode("utf-8")).hexdigest()[:16]
                self.folder = os.path.join(base_folder, f"u_{owner_dir_tag}")
                os.makedirs(self.folder, exist_ok=True)
            else:
                self.folder = base_folder

        explicit_filename = str(getattr(movie_data, "filename", "") or "").strip()
        if explicit_filename:
            filename = explicit_filename
            if filename.lower().endswith(".mp4"):
                filename = filename[:-4]
        else:
            filename = self.movie_name
            if self.quality and self.quality.lower() not in filename.lower():
                filename = f"{filename} ({self.quality})"

        for char in '<>:"/\\|?*':
            filename = filename.replace(char, "_")

        filename = " ".join(filename.split()).strip(" .")
        if not filename:
            filename = "movie"

        self.basename = f"{filename}.mp4"
        self.filepath = os.path.join(self.folder, self.basename)

        # Isolate partial files per session or user so concurrent downloads never collide,
        # while allowing the same user to resume on Retry.
        if temp_filepath:
            self.temp_filepath = os.path.realpath(str(temp_filepath))
            os.makedirs(os.path.dirname(self.temp_filepath), exist_ok=True)
        elif self.owner_id:
            owner_tag = hashlib.sha256(self.owner_id.encode("utf-8")).hexdigest()[:10]
            self.temp_filepath = f"{self.filepath}.{owner_tag}.part"
        else:
            self.temp_filepath = f"{self.filepath}.part"
        self.meta_filepath = f"{self.temp_filepath}.meta.json"

        self._thread_local = _PERSISTENT_THREAD_LOCAL
        self._sessions_lock = threading.Lock()
        self._all_sessions = []
        self._session = self._get_worker_session()

        self._resp_lock = threading.Lock()
        self._active_responses = set()
        self._cancel_event = threading.Event()

    @staticmethod
    def _create_session():
        session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=32,
            pool_maxsize=32,
            max_retries=0,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _get_worker_session(self):
        """Per-thread persistent keep-alive session reused across downloads."""
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = self._create_session()
            self._thread_local.session = session
        return session

    def _reset_worker_session(self):
        old = getattr(self._thread_local, "session", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        session = self._create_session()
        self._thread_local.session = session
        return session

    def _close_all_sessions(self):
        # Persistent thread-local sessions are reused across downloads; only close
        # any job-scoped sessions explicitly tracked in _all_sessions.
        with self._sessions_lock:
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass

    def _register_response(self, resp):
        with self._resp_lock:
            self._active_responses.add(resp)

    def _unregister_response(self, resp):
        with self._resp_lock:
            self._active_responses.discard(resp)

    @staticmethod
    def _force_close_response(resp):
        """Force-shutdown the underlying socket so blocked recv() calls unblock immediately."""
        try:
            raw = getattr(resp, "raw", None)
            conn = getattr(raw, "_connection", None)
            sock = getattr(conn, "sock", None)
            if sock is None:
                fp = getattr(raw, "_fp", None)
                fp_raw = getattr(getattr(fp, "fp", None), "raw", None)
                sock = getattr(fp_raw, "_sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass

    def cancel(self):
        """Immediately signal cancellation and force-close any in-flight HTTP sockets."""
        self._cancel_event.set()
        with self._resp_lock:
            responses = list(self._active_responses)
        for resp in responses:
            self._force_close_response(resp)

    @staticmethod
    def format_time(seconds):
        try:
            seconds = max(0, int(seconds))
        except (TypeError, ValueError):
            seconds = 0

        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60

        if hours:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def get_headers(self, url=None):
        target = url or self.url or ""
        parsed = urlparse(target)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/142.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        }
        if parsed.scheme and parsed.netloc:
            headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
        return headers

    def validate_url(self):
        assert_safe_url(self.url)

    @staticmethod
    def update_status(target_status, status_data, lock, /, **values):
        with lock:
            status_data.update(values)
            if target_status is not None and target_status is not status_data:
                target_status.update(values)

    def set_error(self, status_data, lock, message, status=None, error_code=None):
        values = {
            "status": "error",
            "running": False,
            "completed": False,
            "cancelled": False,
            "cancel_requested": False,
            "error_code": error_code or DownloadErrorCode.RESOURCE_UNAVAILABLE.value,
            "error": message,
            "message": message,
        }
        self.update_status(status, status_data, lock, **values)

    def _log_progress(self, status_label: str, metrics: dict, downloaded_bytes: int, total_bytes: int) -> None:
        now = time.monotonic()
        interval = get_progress_log_interval()
        last = getattr(self, "_last_progress_log_ts", 0.0)
        if (now - last) < interval:
            return
        self._last_progress_log_ts = now
        log_event(
            logger,
            logging.INFO,
            "DOWNLOADER",
            "PROGRESS",
            "Movie=%s | Quality=%s | Status=%s | %.1f%% | %s / %s | Speed=%.2f MB/s | ETA=%s",
            self.movie_name,
            self.quality or "Unknown",
            status_label,
            float(metrics.get("percentage", 0)),
            format_bytes(downloaded_bytes),
            format_bytes(total_bytes) if total_bytes > 0 else "Unknown",
            float(metrics.get("speed", 0)),
            metrics.get("eta", "Unknown"),
        )

    def _safe_request(self, session, method, url, *, extra_headers=None, cancel_check=None, **kwargs):
        def _hdrs(target_url):
            h = self.get_headers(target_url)
            if extra_headers:
                h.update(extra_headers)
            return h

        return safe_session_request(
            session,
            method,
            url,
            headers_factory=_hdrs,
            cancel_check=cancel_check,
            **kwargs,
        )

    def _probe_url(self, cancel_check):
        """
        Inspect final URL (after validated redirects), Content-Length, Range support, and ETag.
        Returns (final_url, total_size, supports_ranges, content_type, etag, last_modified).
        """
        pre = getattr(self.data, "pre_validated", None)
        if pre is not None and getattr(pre, "final_url", None) and (getattr(pre, "content_length", None) or 0) > 0:
            return (
                pre.final_url,
                int(pre.content_length),
                bool(getattr(pre, "supports_range", getattr(pre, "accept_ranges", False))),
                str(getattr(pre, "content_type", "") or "").lower(),
                str(getattr(pre, "etag", "") or "").strip(),
                "",
            )

        final_url = self.url
        total_size = 0
        supports_ranges = False
        content_type = ""
        etag = ""
        last_modified = ""

        # Fast HEAD probe first
        try:
            if get_fair_connection_budget().acquire_stream(
                self._budget_owner_id,
                self._budget_job_id,
                cancel_check=cancel_check,
                timeout=max(8.0, self.CONNECT_TIMEOUT),
            ):
                try:
                    head_resp = self._safe_request(
                        self._session,
                        "HEAD",
                        self.url,
                        timeout=(5, 8),
                        cancel_check=cancel_check,
                    )
                    self._register_response(head_resp)
                    try:
                        final_url = head_resp.url or self.url
                        content_type = (head_resp.headers.get("Content-Type") or "").lower()
                        etag = (head_resp.headers.get("ETag") or "").strip()
                        last_modified = (head_resp.headers.get("Last-Modified") or "").strip()

                        if head_resp.status_code < 400:
                            cl = head_resp.headers.get("Content-Length")
                            if cl and cl.strip().isdigit():
                                total_size = int(cl.strip())
                            accept_ranges = (head_resp.headers.get("Accept-Ranges") or "").lower()
                            supports_ranges = "bytes" in accept_ranges
                    finally:
                        self._unregister_response(head_resp)
                        head_resp.close()
                finally:
                    get_fair_connection_budget().release_stream(self._budget_owner_id, self._budget_job_id)
        except requests.RequestException:
            pass

        if cancel_check():
            raise _DownloadCancelledError()

        # If HEAD didn't give both size and Range confirmation, probe with 1-byte Range GET
        if total_size <= 0 or not supports_ranges:
            try:
                if get_fair_connection_budget().acquire_stream(
                    self._budget_owner_id,
                    self._budget_job_id,
                    cancel_check=cancel_check,
                    timeout=max(8.0, self.CONNECT_TIMEOUT),
                ):
                    try:
                        probe_resp = self._safe_request(
                            self._session,
                            "GET",
                            final_url,
                            extra_headers={"Range": "bytes=0-0"},
                            stream=True,
                            timeout=(6, 10),
                            cancel_check=cancel_check,
                        )
                        self._register_response(probe_resp)
                        try:
                            final_url = probe_resp.url or final_url
                            content_type = (probe_resp.headers.get("Content-Type") or content_type).lower()
                            if not etag:
                                etag = (probe_resp.headers.get("ETag") or "").strip()
                            if not last_modified:
                                last_modified = (probe_resp.headers.get("Last-Modified") or "").strip()

                            if "text/html" in content_type:
                                raise ValueError("The server returned an HTML page instead of a video file.")

                            probe_resp.raise_for_status()

                            if probe_resp.status_code == 206:
                                supports_ranges = True
                                cr = probe_resp.headers.get("Content-Range") or ""
                                if "/" in cr:
                                    total_part = cr.rsplit("/", 1)[-1].strip()
                                    if total_part.isdigit():
                                        total_size = int(total_part)
                            elif probe_resp.status_code == 200:
                                supports_ranges = False
                                cl = probe_resp.headers.get("Content-Length")
                                if cl and cl.strip().isdigit():
                                    total_size = int(cl.strip())
                                accept_ranges = (probe_resp.headers.get("Accept-Ranges") or "").lower()
                                if "bytes" in accept_ranges:
                                    supports_ranges = True
                        finally:
                            self._unregister_response(probe_resp)
                            probe_resp.close()
                    finally:
                        get_fair_connection_budget().release_stream(self._budget_owner_id, self._budget_job_id)
            except ValueError:
                raise
            except requests.HTTPError as exc:
                sc = exc.response.status_code if exc.response is not None else 0
                if 400 <= sc < 500 and sc != 429:
                    raise
            except requests.RequestException:
                pass

        if "text/html" in content_type:
            raise ValueError("The server returned an HTML page instead of a video file.")

        return final_url, total_size, supports_ranges, content_type, etag, last_modified

    def _evaluate_speed_diagnostic(self, speed_mb: float, supports_ranges: bool, connections: int, elapsed: float) -> str:
        """Return an honest diagnostic note if sustained speed is below 3 MB/s."""
        if elapsed < 1.0:
            return ""
        if speed_mb >= self.SPEED_TARGET_MBPS:
            return "Optimal throughput (>3 MB/s)"
        if not supports_ranges:
            return "Single-stream source (HTTP Range unsupported)"
        if connections <= 1:
            return "Small file single-stream transfer"
        return "Throughput limited by upstream server or network"

    def _compute_metrics(self, downloaded, total_size, start_time, samples, *, supports_ranges=True, connections=1):
        now = time.monotonic()
        elapsed = max(now - start_time, 0.001)

        samples.append((now, downloaded))
        cutoff = now - 2.0
        while len(samples) > 2 and samples[0][0] < cutoff:
            if isinstance(samples, deque):
                samples.popleft()
            else:
                samples.pop(0)

        if len(samples) >= 2 and (now - samples[0][0]) >= 0.15:
            dt = now - samples[0][0]
            db = downloaded - samples[0][1]
            speed_bytes = max(0.0, db / dt)
        else:
            speed_bytes = downloaded / elapsed

        speed_mb = speed_bytes / (1024 * 1024)
        downloaded_mb = downloaded / (1024 * 1024)
        total_mb = total_size / (1024 * 1024) if total_size > 0 else 0

        if total_size > 0:
            percentage = min((downloaded / total_size) * 100, 100.0)
        else:
            percentage = 0.0

        if total_size > 0 and speed_bytes > 0:
            remaining = max(total_size - downloaded, 0)
            eta_seconds = remaining / speed_bytes
        else:
            eta_seconds = 0

        return {
            "percentage": round(percentage, 2),
            "downloaded": round(downloaded_mb, 2),
            "total": round(total_mb, 2),
            "speed": round(speed_mb, 2),
            "eta": self.format_time(eta_seconds),
            "elapsed": self.format_time(elapsed),
            "speed_diagnostic": self._evaluate_speed_diagnostic(speed_mb, supports_ranges, connections, elapsed),
        }

    def _is_cancelled(self, status_data, lock, cancel_event):
        if self._cancel_event.is_set() or cancel_event.is_set():
            self._cancel_event.set()
            cancel_event.set()
            return True
        with lock:
            if status_data.get("cancel_requested", False):
                self._cancel_event.set()
                cancel_event.set()
                return True
        return False

    def _iter_response_chunks(self, resp, chunk_size, abort_event, cancel_event=None):
        """Fast raw stream reading with immediate cancellation checks."""
        def _stopped():
            return (
                abort_event.is_set()
                or self._cancel_event.is_set()
                or (cancel_event is not None and cancel_event.is_set())
            )

        encoding = (resp.headers.get("Content-Encoding") or "").lower().strip()
        if not encoding or encoding == "identity":
            resp.raw.decode_content = False
            while not _stopped():
                chunk = resp.raw.read(chunk_size, decode_content=False)
                if not chunk:
                    break
                yield chunk
        else:
            for chunk in resp.iter_content(chunk_size=chunk_size):
                if _stopped():
                    break
                if chunk:
                    yield chunk

    def _choose_worker_count(self, total_size):
        """Select optimal stream count for file size and per-user fair connection budget."""
        if total_size < 4 * 1024 * 1024:
            base = min(self.max_workers, 4)
        elif total_size < 16 * 1024 * 1024:
            base = min(self.max_workers, 6)
        elif total_size < 64 * 1024 * 1024:
            base = min(self.max_workers, 8)
        else:
            base = min(self.max_workers, 12)

        return get_fair_connection_budget().recommended_workers(self._budget_owner_id, base)

    def _choose_segment_size(self, total_size):
        """Choose segment size so medium files saturate workers and large files avoid overhead."""
        if total_size < 32 * 1024 * 1024:
            return 2 * 1024 * 1024
        if total_size < 256 * 1024 * 1024:
            return self.SEGMENT_TARGET_SIZE
        return 8 * 1024 * 1024

    def _load_resume_meta(self, total_size, etag, last_modified):
        if not os.path.isfile(self.temp_filepath) or not os.path.isfile(self.meta_filepath):
            return None
        try:
            with open(self.meta_filepath, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if not isinstance(meta, dict):
                return None
            if meta.get("url") != self.url:
                return None
            if total_size > 0 and meta.get("total_size") != total_size:
                return None
            if etag and meta.get("etag") and meta.get("etag") != etag:
                return None
            if last_modified and meta.get("last_modified") and meta.get("last_modified") != last_modified:
                return None
            return meta
        except (OSError, ValueError):
            return None

    def _save_resume_meta(self, meta):
        if self._cancel_event.is_set():
            return
        tmp_meta = f"{self.meta_filepath}.tmp"
        try:
            with open(tmp_meta, "w", encoding="utf-8") as f:
                json.dump(meta, f, separators=(",", ":"))
            if self._cancel_event.is_set():
                try:
                    os.remove(tmp_meta)
                except OSError:
                    pass
                return
            os.replace(tmp_meta, self.meta_filepath)
        except OSError:
            pass

    @staticmethod
    def _retry_delay(attempt, resp=None):
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra and ra.strip().isdigit():
                return min(5.0, max(0.3, float(ra.strip())))
        return min(4.0, (0.35 * (2 ** (attempt - 1))) + random.uniform(0.05, 0.25))

    def _download_multipart(
        self,
        final_url,
        total_size,
        etag,
        last_modified,
        status,
        status_data,
        lock,
        start_time,
        cancel_event,
    ):
        """Download using concurrent HTTP Range workers with dynamic work-stealing and resume."""
        desired_workers = self._choose_worker_count(total_size)
        target_seg_size = self._choose_segment_size(total_size)
        raw_segments = (total_size + target_seg_size - 1) // target_seg_size
        # Avoid unbalanced 2nd wave where a couple of leftover segments leave most workers idle
        if desired_workers < raw_segments <= int(desired_workers * 1.5):
            raw_segments = desired_workers
        num_segments = max(desired_workers, min(self.MAX_SEGMENTS, raw_segments))
        worker_count = min(desired_workers, num_segments)

        seg_size = total_size // num_segments
        segments = []
        offset = 0
        for idx in range(num_segments):
            end = total_size - 1 if idx == num_segments - 1 else (offset + seg_size - 1)
            segments.append((idx, offset, end))
            offset = end + 1

        completed_indices = set()
        resumed_bytes = 0
        existing_meta = self._load_resume_meta(total_size, etag, last_modified)
        if (
            existing_meta
            and existing_meta.get("mode") == "multipart"
            and existing_meta.get("num_segments") == num_segments
            and os.path.getsize(self.temp_filepath) == total_size
        ):
            for idx in existing_meta.get("completed", []):
                if isinstance(idx, int) and 0 <= idx < num_segments:
                    completed_indices.add(idx)
            resumed_bytes = sum((segments[idx][2] - segments[idx][1] + 1) for idx in completed_indices)
        else:
            with open(self.temp_filepath, "wb") as f:
                f.truncate(total_size)

        meta_state = {
            "mode": "multipart",
            "url": self.url,
            "total_size": total_size,
            "etag": etag,
            "last_modified": last_modified,
            "num_segments": num_segments,
            "completed": sorted(completed_indices),
        }
        self._save_resume_meta(meta_state)

        work_queue = queue.Queue()
        for idx, seg_start, seg_end in segments:
            if idx not in completed_indices:
                work_queue.put((idx, seg_start, seg_end))

        if work_queue.empty():
            return total_size

        bytes_lock = threading.Lock()
        meta_lock = threading.Lock()
        shared = {"downloaded": resumed_bytes, "last_meta_save": time.monotonic()}
        errors = []
        range_rejected = threading.Event()
        abort_event = threading.Event()
        cancel_check = lambda: self._is_cancelled(status_data, lock, cancel_event)

        def _maybe_save_meta(force=False):
            now_m = time.monotonic()
            with meta_lock:
                if not force and (now_m - shared["last_meta_save"]) < self.META_SAVE_INTERVAL:
                    return
                if cancel_event.is_set() or self._cancel_event.is_set():
                    return
                meta_state["completed"] = sorted(completed_indices)
                self._save_resume_meta(meta_state)
                shared["last_meta_save"] = now_m

        def worker():
            session = self._get_worker_session()

            with open(self.temp_filepath, "r+b", buffering=self.WRITE_BUFFER_SIZE) as fh:
                while not cancel_event.is_set() and not self._cancel_event.is_set() and not abort_event.is_set() and not range_rejected.is_set():
                    try:
                        seg_idx, seg_start, seg_end = work_queue.get_nowait()
                    except queue.Empty:
                        return

                    cursor = seg_start
                    attempts = 0
                    pending_bytes = 0
                    last_flush = time.monotonic()

                    def flush_bytes():
                        nonlocal pending_bytes, last_flush
                        if pending_bytes > 0:
                            with bytes_lock:
                                shared["downloaded"] += pending_bytes
                            pending_bytes = 0
                            last_flush = time.monotonic()

                    try:
                        while (
                            cursor <= seg_end
                            and not cancel_event.is_set()
                            and not self._cancel_event.is_set()
                            and not abort_event.is_set()
                            and not range_rejected.is_set()
                        ):
                            resp = None
                            slot_acquired = get_fair_connection_budget().acquire_stream(
                                self._budget_owner_id,
                                self._budget_job_id,
                                cancel_check=cancel_check,
                                timeout=max(10.0, self.CONNECT_TIMEOUT + self.READ_TIMEOUT),
                            )
                            if not slot_acquired:
                                if cancel_check():
                                    return
                                raise requests.exceptions.Timeout("Timed out waiting for fair connection slot")
                            try:
                                resp = self._safe_request(
                                    session,
                                    "GET",
                                    final_url,
                                    extra_headers={"Range": f"bytes={cursor}-{seg_end}"},
                                    stream=True,
                                    timeout=(self.CONNECT_TIMEOUT, self.READ_TIMEOUT),
                                    cancel_check=cancel_check,
                                )
                                self._register_response(resp)

                                if resp.status_code == 200 and (cursor > 0 or seg_idx > 0):
                                    range_rejected.set()
                                    abort_event.set()
                                    return

                                if resp.status_code in (429, 503):
                                    delay = self._retry_delay(attempts + 1, resp)
                                    self._unregister_response(resp)
                                    resp.close()
                                    resp = None
                                    attempts += 1
                                    if attempts >= 5:
                                        raise requests.HTTPError("HTTP rate-limited after retries")
                                    if abort_event.wait(delay) or cancel_event.is_set() or self._cancel_event.is_set():
                                        return
                                    continue

                                if resp.status_code not in (200, 206):
                                    resp.raise_for_status()

                                fh.seek(cursor)
                                for chunk in self._iter_response_chunks(resp, self.READ_CHUNK_SIZE, abort_event, cancel_event):
                                    if cancel_event.is_set() or self._cancel_event.is_set() or abort_event.is_set() or range_rejected.is_set():
                                        return

                                    remaining_in_seg = (seg_end - cursor) + 1
                                    if len(chunk) > remaining_in_seg:
                                        chunk = chunk[:remaining_in_seg]

                                    fh.write(chunk)
                                    written = len(chunk)
                                    cursor += written
                                    pending_bytes += written

                                    now_m = time.monotonic()
                                    if (
                                        pending_bytes >= self.PROGRESS_FLUSH_BYTES
                                        or now_m - last_flush >= 0.12
                                    ):
                                        flush_bytes()

                                    if cursor > seg_end:
                                        break

                                flush_bytes()

                                if cursor > seg_end:
                                    with meta_lock:
                                        completed_indices.add(seg_idx)
                                    _maybe_save_meta(force=False)
                                elif not cancel_event.is_set() and not self._cancel_event.is_set() and not abort_event.is_set() and not range_rejected.is_set():
                                    raise IOError("Incomplete segment stream")

                            except Exception as exc:
                                flush_bytes()
                                if cancel_event.is_set() or self._cancel_event.is_set() or abort_event.is_set() or range_rejected.is_set():
                                    return
                                attempts += 1
                                if attempts >= 4:
                                    errors.append(exc)
                                    abort_event.set()
                                    return
                                session = self._reset_worker_session()
                                if abort_event.wait(self._retry_delay(attempts)) or cancel_event.is_set() or self._cancel_event.is_set():
                                    return
                            finally:
                                get_fair_connection_budget().release_stream(self._budget_owner_id, self._budget_job_id)
                                if resp is not None:
                                    self._unregister_response(resp)
                                    try:
                                        resp.close()
                                    except Exception:
                                        pass
                    finally:
                        flush_bytes()
                        work_queue.task_done()

        threads = [
            threading.Thread(target=worker, daemon=True)
            for _ in range(worker_count)
        ]

        resumed_note = " (resumed)" if resumed_bytes > 0 else ""
        mode_label = f"Turbo ({worker_count}x streams){resumed_note}"
        self.update_status(
            status,
            status_data,
            lock,
            status="downloading",
            running=True,
            quality=self.quality,
            connections=worker_count,
            mode=mode_label,
            message=f"Downloading {self.movie_name} ({worker_count} parallel streams)...",
        )

        for t in threads:
            t.start()

        samples = deque([(start_time, resumed_bytes)])
        last_update = 0.0

        while any(t.is_alive() for t in threads):
            if self._is_cancelled(status_data, lock, cancel_event):
                abort_event.set()
                self.cancel()
                break

            now = time.time()
            if now - last_update >= self.STATUS_INTERVAL:
                with bytes_lock:
                    current_bytes = shared["downloaded"]
                metrics = self._compute_metrics(
                    current_bytes,
                    total_size,
                    start_time,
                    samples,
                    supports_ranges=True,
                    connections=worker_count,
                )
                with lock:
                    if cancel_event.is_set() or self._cancel_event.is_set() or status_data.get("cancel_requested"):
                        abort_event.set()
                        self.cancel()
                        break
                    update_vals = dict(
                        status="downloading",
                        running=True,
                        completed=False,
                        cancelled=False,
                        movie_name=self.movie_name,
                        quality=self.quality,
                        connections=worker_count,
                        mode=mode_label,
                        filename=self.filepath,
                        file_basename=self.basename,
                        error=None,
                        message=f"Downloading {self.movie_name}...",
                        **metrics,
                    )
                    status_data.update(update_vals)
                    if status is not None and status is not status_data:
                        status.update(update_vals)
                self._log_progress("downloading", metrics, current_bytes, total_size)
                last_update = now

            cancel_event.wait(0.03)

        # Wait for worker threads cleanly with bounded timeout after cancel
        if cancel_event.is_set() or self._cancel_event.is_set():
            self.cancel()
        join_timeout = 3.0 if (cancel_event.is_set() or self._cancel_event.is_set()) else None
        for t in threads:
            t.join(timeout=join_timeout)

        with lock:
            cancel_requested = bool(status_data.get("cancel_requested", False))

        if range_rejected.is_set() and not cancel_requested and not self._cancel_event.is_set():
            raise _RangeNotSupportedError("Server ignored Range header")

        if errors and not cancel_requested and not self._cancel_event.is_set():
            _maybe_save_meta(force=True)
            # Clear internal worker-stop signal so download() reports 'error', not 'cancelled'
            cancel_event.clear()
            raise errors[0]

        if not cancel_requested and not self._cancel_event.is_set() and not cancel_event.is_set():
            if len(completed_indices) != num_segments:
                _maybe_save_meta(force=True)
                raise IOError(f"Incomplete multipart download ({len(completed_indices)}/{num_segments} segments)")

        return shared["downloaded"]

    def _download_single(
        self,
        final_url,
        total_size,
        supports_ranges,
        etag,
        last_modified,
        status,
        status_data,
        lock,
        start_time,
        cancel_event,
    ):
        """Resilient single-stream downloader with retry and Range-based resume."""
        downloaded = 0
        file_mode = "wb"
        existing_meta = self._load_resume_meta(total_size, etag, last_modified)
        if (
            supports_ranges
            and existing_meta
            and existing_meta.get("mode") == "single"
            and os.path.isfile(self.temp_filepath)
        ):
            existing_size = os.path.getsize(self.temp_filepath)
            if 0 < existing_size < total_size:
                downloaded = existing_size
                file_mode = "ab"

        if file_mode == "wb":
            self._save_resume_meta({
                "mode": "single",
                "url": self.url,
                "total_size": total_size,
                "etag": etag,
                "last_modified": last_modified,
            })

        samples = deque([(start_time, downloaded)])
        last_update = 0.0
        attempts = 0
        cancel_check = lambda: self._is_cancelled(status_data, lock, cancel_event)

        while True:
            extra_headers = {}
            if downloaded > 0 and supports_ranges:
                extra_headers["Range"] = f"bytes={downloaded}-"

            resp = None
            slot_acquired = get_fair_connection_budget().acquire_stream(
                self._budget_owner_id,
                self._budget_job_id,
                cancel_check=cancel_check,
                timeout=max(10.0, self.CONNECT_TIMEOUT + self.READ_TIMEOUT),
            )
            if not slot_acquired:
                if cancel_check():
                    return downloaded, total_size
                raise requests.exceptions.Timeout("Timed out waiting for fair connection slot")
            try:
                resp = self._safe_request(
                    self._session,
                    "GET",
                    final_url,
                    extra_headers=extra_headers,
                    stream=True,
                    timeout=(10, 30),
                    cancel_check=cancel_check,
                )
                self._register_response(resp)

                if resp.status_code == 200 and downloaded > 0:
                    # Server ignored Range; restart from 0 cleanly
                    downloaded = 0
                    file_mode = "wb"
                elif resp.status_code not in (200, 206):
                    resp.raise_for_status()

                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    raise ValueError("The server returned an HTML page instead of a file.")

                if total_size <= 0 and resp.status_code == 200:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.strip().isdigit():
                        total_size = int(cl.strip())

                mode_label = "Direct Stream (resumed)" if downloaded > 0 else "Direct Stream"
                self.update_status(
                    status,
                    status_data,
                    lock,
                    status="downloading",
                    running=True,
                    quality=self.quality,
                    connections=1,
                    mode=mode_label,
                    total=round(total_size / (1024 * 1024), 2) if total_size else 0,
                    message=f"Downloading {self.movie_name}...",
                )

                with open(self.temp_filepath, file_mode, buffering=self.WRITE_BUFFER_SIZE) as file:
                    for chunk in self._iter_response_chunks(resp, self.READ_CHUNK_SIZE, self._cancel_event, cancel_event):
                        if self._is_cancelled(status_data, lock, cancel_event):
                            self.cancel()
                            return downloaded, total_size

                        file.write(chunk)
                        downloaded += len(chunk)

                        now = time.time()
                        if now - last_update >= self.STATUS_INTERVAL:
                            metrics = self._compute_metrics(
                                downloaded,
                                total_size,
                                start_time,
                                samples,
                                supports_ranges=supports_ranges,
                                connections=1,
                            )
                            with lock:
                                if cancel_event.is_set() or self._cancel_event.is_set() or status_data.get("cancel_requested"):
                                    self.cancel()
                                    return downloaded, total_size
                                update_vals = dict(
                                    status="downloading",
                                    running=True,
                                    completed=False,
                                    cancelled=False,
                                    movie_name=self.movie_name,
                                    quality=self.quality,
                                    connections=1,
                                    mode=mode_label,
                                    filename=self.filepath,
                                    file_basename=self.basename,
                                    error=None,
                                    message=f"Downloading {self.movie_name}...",
                                    **metrics,
                                )
                                status_data.update(update_vals)
                                if status is not None and status is not status_data:
                                    status.update(update_vals)
                            self._log_progress("downloading", metrics, downloaded, total_size)
                            last_update = now

                if total_size > 0 and downloaded < total_size and not cancel_check():
                    raise IOError(f"Stream ended prematurely ({downloaded}/{total_size} bytes)")

                return downloaded, total_size

            except (requests.RequestException, urllib3.exceptions.HTTPError, IOError, OSError) as exc:
                if cancel_check():
                    return downloaded, total_size
                if isinstance(exc, requests.HTTPError):
                    sc = exc.response.status_code if exc.response is not None else 0
                    if 400 <= sc < 500 and sc != 429:
                        raise exc
                attempts += 1
                if attempts >= 3 or (downloaded > 0 and not supports_ranges):
                    raise exc
                file_mode = "ab" if (downloaded > 0 and supports_ranges) else "wb"
                if file_mode == "wb":
                    downloaded = 0
                if cancel_event.wait(self._retry_delay(attempts)) or cancel_check():
                    return downloaded, total_size
            finally:
                get_fair_connection_budget().release_stream(self._budget_owner_id, self._budget_job_id)
                if resp is not None:
                    self._unregister_response(resp)
                    try:
                        resp.close()
                    except Exception:
                        pass

    def _cleanup_part_file(self, remove_meta=True):
        paths = [self.temp_filepath]
        if remove_meta:
            paths.append(self.meta_filepath)
            paths.append(f"{self.meta_filepath}.tmp")
        for path in paths:
            if not path:
                continue
            for attempt in range(3):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                    break
                except OSError:
                    if attempt < 2:
                        time.sleep(0.05)

    def _finalize_file(self):
        """Atomically move completed .part file to final destination without overwriting concurrent files."""
        with _FINALIZE_LOCK:
            target = self.filepath
            if os.path.exists(target):
                base, ext = os.path.splitext(self.filepath)
                for idx in range(2, 200):
                    candidate = f"{base} ({idx}){ext}"
                    if not os.path.exists(candidate):
                        target = candidate
                        break
                else:
                    target = f"{base}_{uuid.uuid4().hex[:8]}{ext}"

            try:
                os.replace(self.temp_filepath, target)
                self.filepath = target
                self.basename = os.path.basename(target)
            except PermissionError:
                base, ext = os.path.splitext(self.filepath)
                for idx in range(2, 200):
                    candidate = f"{base} ({idx}){ext}"
                    if not os.path.exists(candidate):
                        os.replace(self.temp_filepath, candidate)
                        self.filepath = candidate
                        self.basename = os.path.basename(candidate)
                        break
                else:
                    raise

        try:
            if os.path.exists(self.meta_filepath):
                os.remove(self.meta_filepath)
        except OSError:
            pass

    def download(self, status_or_data, status_data_or_lock, lock=None, cancel_event=None):
        """
        Execute download.
        Supports both:
          - download(status_data, lock, cancel_event=None)
          - download(status, status_data, lock, cancel_event=None)
        """
        if lock is None:
            status = None
            status_data = status_or_data
            lock = status_data_or_lock
        else:
            status = status_or_data
            status_data = status_data_or_lock

        if cancel_event is None:
            cancel_event = threading.Event()

        start_time = time.monotonic()
        downloaded = 0
        total_size = 0
        global _ACTIVE_DOWNLOAD_COUNT
        with _ACTIVE_DOWNLOAD_LOCK:
            _ACTIVE_DOWNLOAD_COUNT += 1
        get_fair_connection_budget().register_job(self._budget_owner_id, self._budget_job_id)

        def _mark_cancelled():
            self._cleanup_part_file(remove_meta=True)
            log_event(
                logger,
                logging.INFO,
                "DOWNLOADER",
                "CANCELLED",
                "Download cancelled | movie=%s | quality=%s | source=%s",
                self.movie_name,
                self.quality or "Unknown",
                sanitize_url_for_log(self.url, is_private_download=True),
            )
            self.update_status(
                status,
                status_data,
                lock,
                status="cancelled",
                running=False,
                completed=False,
                cancelled=True,
                cancel_requested=False,
                percentage=0,
                downloaded=0,
                speed=0,
                connections=0,
                eta="00:00",
                error=None,
                message=f"{self.movie_name} download cancelled",
            )

        try:
            if self._is_cancelled(status_data, lock, cancel_event):
                _mark_cancelled()
                return

            try:
                self.validate_url()
            except ValueError as e:
                self.set_error(status_data, lock, str(e), status)
                raise

            with lock:
                if self._cancel_event.is_set() or cancel_event.is_set() or status_data.get("cancel_requested", False):
                    self._cancel_event.set()
                    cancel_event.set()
                    init_cancelled = True
                else:
                    init_cancelled = False
                    init_values = {
                        "status": "connecting",
                        "running": True,
                        "completed": False,
                        "cancelled": False,
                        "movie_name": self.movie_name,
                        "quality": self.quality,
                        "percentage": 0,
                        "downloaded": 0,
                        "total": 0,
                        "speed": 0,
                        "connections": 0,
                        "mode": "Probing server...",
                        "eta": "00:00",
                        "elapsed": "00:00",
                        "filename": self.filepath,
                        "file_basename": self.basename,
                        "error": None,
                        "message": f"Connecting to {self.movie_name}...",
                    }
                    status_data.update(init_values)
                    if status is not None and status is not status_data:
                        status.update(init_values)

            if init_cancelled:
                _mark_cancelled()
                return

            log_event(
                logger,
                logging.INFO,
                "DOWNLOADER",
                "START",
                "Download starting | movie=%s | quality=%s | source=%s | env=%s",
                self.movie_name,
                self.quality or "Unknown",
                sanitize_url_for_log(self.url, is_private_download=True),
                "vercel" if self.is_vercel else "local",
            )

            cancel_check = lambda: self._is_cancelled(status_data, lock, cancel_event)
            final_url, total_size, supports_ranges, _, etag, last_modified = self._probe_url(cancel_check)
            total_mb = total_size / (1024 * 1024) if total_size > 0 else 0
            log_event(
                logger,
                logging.INFO,
                "DOWNLOADER",
                "PROBE",
                "Probe complete | movie=%s | size=%s | range=%s | final_url=%s",
                self.movie_name,
                format_bytes(total_size) if total_size > 0 else "Unknown",
                supports_ranges,
                sanitize_url_for_log(final_url, is_private_download=True),
            )

            if self._is_cancelled(status_data, lock, cancel_event):
                _mark_cancelled()
                return

            self.update_status(
                status,
                status_data,
                lock,
                status="starting",
                running=True,
                completed=False,
                cancelled=False,
                quality=self.quality,
                total=round(total_mb, 2),
                percentage=0,
                downloaded=0,
                speed=0,
                eta="00:00",
                elapsed="00:00",
                message=f"Starting {self.movie_name}...",
            )

            if supports_ranges and total_size >= self.MIN_MULTIPART_SIZE:
                try:
                    downloaded = self._download_multipart(
                        final_url,
                        total_size,
                        etag,
                        last_modified,
                        status,
                        status_data,
                        lock,
                        start_time,
                        cancel_event,
                    )
                except _RangeNotSupportedError:
                    logger.info("Server rejected Range requests; switching to single stream.")
                    self._cleanup_part_file(remove_meta=True)
                    downloaded, total_size = self._download_single(
                        final_url,
                        total_size,
                        False,
                        etag,
                        last_modified,
                        status,
                        status_data,
                        lock,
                        start_time,
                        cancel_event,
                    )
                    total_mb = total_size / (1024 * 1024) if total_size > 0 else 0
            else:
                downloaded, total_size = self._download_single(
                    final_url,
                    total_size,
                    supports_ranges,
                    etag,
                    last_modified,
                    status,
                    status_data,
                    lock,
                    start_time,
                    cancel_event,
                )
                total_mb = total_size / (1024 * 1024) if total_size > 0 else 0

            if self._is_cancelled(status_data, lock, cancel_event):
                _mark_cancelled()
                return

            if downloaded <= 0:
                raise ValueError("Download finished with zero bytes received.")

            actual_size = os.path.getsize(self.temp_filepath) if os.path.exists(self.temp_filepath) else 0
            if total_size > 0 and (downloaded != total_size or actual_size != total_size):
                raise ValueError(
                    f"Incomplete download: received {actual_size} of {total_size} bytes."
                )

            # Atomic cancel-vs-finalize check: once finalizing starts under lock, cancel cannot delete a completed file
            with lock:
                if self._cancel_event.is_set() or cancel_event.is_set() or status_data.get("cancel_requested", False):
                    self._cancel_event.set()
                    cancel_event.set()
                    cancelled_before_finalize = True
                else:
                    cancelled_before_finalize = False
                    status_data["status"] = "finalizing"
                    status_data["message"] = "Finalizing file..."
                    if status is not None and status is not status_data:
                        status["status"] = "finalizing"
                        status["message"] = "Finalizing file..."

            if cancelled_before_finalize:
                _mark_cancelled()
                return

            self._finalize_file()

            duration = max(time.monotonic() - start_time, 0.001)
            final_mb = actual_size / (1024 * 1024)
            average_speed = actual_size / duration / (1024 * 1024)

            with lock:
                done_vals = dict(
                    status="completed",
                    running=False,
                    completed=True,
                    cancelled=False,
                    cancel_requested=False,
                    error=None,
                    movie_name=self.movie_name,
                    quality=self.quality,
                    percentage=100,
                    downloaded=round(final_mb, 2),
                    total=round(total_mb or final_mb, 2),
                    speed=round(average_speed, 2),
                    eta="00:00",
                    elapsed=self.format_time(duration),
                    filename=self.filepath,
                    file_basename=self.basename,
                    message=f"{self.movie_name} download completed",
                )
                status_data.update(done_vals)
                if status is not None and status is not status_data:
                    status.update(done_vals)
            log_event(
                logger,
                logging.INFO,
                "DOWNLOADER",
                "COMPLETED",
                "Download finished | movie=%s | quality=%s | file=%s | size=%.2f MB | speed=%.2f MB/s | elapsed=%s",
                self.movie_name,
                self.quality or "Unknown",
                self.basename,
                final_mb,
                average_speed,
                self.format_time(duration),
            )

        except _DownloadCancelledError:
            _mark_cancelled()
            return
        except (requests.RequestException, OSError, ValueError) as e:
            if self._is_cancelled(status_data, lock, cancel_event):
                _mark_cancelled()
                return
            err_code, user_msg = classify_download_error(e)
            log_error(logger, "DOWNLOADER", "ERROR", e, message=f"Download failed [{err_code}] for {self.movie_name}", url=self.url, is_private=True)
            if isinstance(e, (OSError, ValueError)) or total_size <= 0:
                self._cleanup_part_file(remove_meta=True)
            self.set_error(status_data, lock, user_msg, status, error_code=err_code)
            raise
        except Exception as e:
            if self._is_cancelled(status_data, lock, cancel_event):
                _mark_cancelled()
                return
            log_error(logger, "DOWNLOADER", "ERROR", e, message=f"Unexpected download failure for {self.movie_name}", url=self.url, is_private=True)
            self._cleanup_part_file(remove_meta=True)
            self.set_error(status_data, lock, f"Download failed: {e}", status, error_code=DownloadErrorCode.RESOURCE_UNAVAILABLE.value)
            raise
        finally:
            get_fair_connection_budget().unregister_job(self._budget_owner_id, self._budget_job_id)
            with _ACTIVE_DOWNLOAD_LOCK:
                _ACTIVE_DOWNLOAD_COUNT = max(0, _ACTIVE_DOWNLOAD_COUNT - 1)
            self._close_all_sessions()
