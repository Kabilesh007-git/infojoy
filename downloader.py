import os
import sys
import time
import queue
import tempfile
import threading
import requests
from requests.adapters import HTTPAdapter
from urllib.parse import urlparse


def _mark_file_sparse(file_obj):
    """Mark a newly created file sparse on Windows NTFS to avoid zero-fill stalls on random writes."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import msvcrt

        FSCTL_SET_SPARSE = 0x000900C4
        handle = msvcrt.get_osfhandle(file_obj.fileno())
        bytes_returned = ctypes.c_ulong(0)
        ctypes.windll.kernel32.DeviceIoControl(
            handle,
            FSCTL_SET_SPARSE,
            None,
            0,
            None,
            0,
            ctypes.byref(bytes_returned),
            None,
        )
    except Exception:
        pass


def get_download_folder():
    """Return a writable INFOJOY download directory with safe fallbacks."""
    custom_dir = os.getenv("INFOJOY_DOWNLOAD_DIR")
    is_vercel = (
        os.getenv("VERCEL") == "1"
        or os.getenv("VERCEL_ENV") is not None
    )

    candidates = []
    if custom_dir:
        candidates.append(custom_dir)
    if is_vercel:
        candidates.append("/tmp/Infojoy")
    else:
        candidates.append(os.path.join(os.path.expanduser("~"), "Downloads", "Infojoy"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads"))
        candidates.append(os.path.join(tempfile.gettempdir(), "Infojoy"))

    for folder in candidates:
        try:
            os.makedirs(folder, exist_ok=True)
            test_probe = os.path.join(folder, ".write_test")
            with open(test_probe, "wb") as f:
                f.write(b"")
            os.remove(test_probe)
            return folder
        except OSError:
            continue

    raise PermissionError("No writable download directory available")


class _RangeIgnoredError(Exception):
    """Raised when a server ignores HTTP Range requests during multipart download."""


class MovieDownloader:
    """High-speed multi-connection movie downloader with work-stealing, progress, and cancellation."""

    DEFAULT_WORKERS = 16
    CHUNK_SIZE = 1024 * 1024                # 1 MB read/write chunk
    SINGLE_CHUNK_SIZE = 2 * 1024 * 1024     # 2 MB chunk for single-stream fallback
    FILE_BUFFER_SIZE = 1024 * 1024          # 1 MB file write buffer
    MIN_MULTIPART_SIZE = 1 * 1024 * 1024    # 1 MB threshold for parallel ranges
    SEGMENT_TARGET_SIZE = 4 * 1024 * 1024   # 4 MB target segment size for balanced workers
    MAX_SEGMENTS = 256                      # Cap initial queue size for very large files
    MIN_STEAL_BYTES = 1 * 1024 * 1024       # Split remaining active segment if > 1 MB left
    STATUS_INTERVAL = 0.15                  # Throttle status dict updates (seconds)
    MAX_RETRIES = 5                         # Per-segment retry attempts before failing

    def __init__(self, movie_data, max_workers=DEFAULT_WORKERS):
        self.data = movie_data
        self.max_workers = max(1, int(max_workers))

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

        self.folder = get_download_folder()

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
        self.temp_filepath = f"{self.filepath}.part"

        self._session = self._create_session(pool_size=4)

    @staticmethod
    def _create_session(pool_size=4):
        session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=pool_size,
            pool_maxsize=pool_size,
            max_retries=0,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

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
        if not self.url:
            raise ValueError("Download URL is missing")

        parsed = urlparse(self.url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("Invalid download URL scheme")

        hostname = (parsed.hostname or "").strip().lower()
        if not hostname:
            raise ValueError("Download URL hostname is missing")

        blocked_hosts = {
            "169.254.169.254",
            "metadata.google.internal",
            "metadata.goog",
        }
        if hostname in blocked_hosts:
            raise ValueError("Download host is blocked")

    @staticmethod
    def update_status(target_status, status_data, lock, /, **values):
        with lock:
            status_data.update(values)
            if target_status is not None and target_status is not status_data:
                target_status.update(values)

    def set_error(self, status_data, lock, message, status=None):
        values = {
            "status": "error",
            "running": False,
            "completed": False,
            "cancelled": False,
            "cancel_requested": False,
            "error": message,
            "message": message,
        }
        self.update_status(status, status_data, lock, **values)

    def _probe_url(self):
        """
        Inspect final URL (after redirects), Content-Length, and Range support in 1 round-trip.
        Returns (final_url, total_size, supports_ranges, content_type, preopened_response).
        If the server returns 200 without Range support, preopened_response is kept open
        so single-stream download can start immediately without reconnecting.
        """
        final_url = self.url
        total_size = 0
        supports_ranges = False
        content_type = ""
        preopened = None

        probe_headers = self.get_headers(self.url)
        probe_headers["Range"] = "bytes=0-0"

        try:
            resp = self._session.get(
                self.url,
                headers=probe_headers,
                stream=True,
                allow_redirects=True,
                timeout=(5, 10),
            )
            final_url = resp.url or self.url
            content_type = resp.headers.get("Content-Type", "").lower()

            if "text/html" in content_type:
                resp.close()
                raise ValueError("The server returned an HTML page instead of a video file.")

            if resp.status_code == 206:
                supports_ranges = True
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    total_part = cr.rsplit("/", 1)[-1].strip()
                    if total_part.isdigit():
                        total_size = int(total_part)
                resp.close()
                return final_url, total_size, supports_ranges, content_type, None

            if resp.status_code == 200:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_size = int(cl)
                accept_ranges = resp.headers.get("Accept-Ranges", "").lower()
                if "bytes" in accept_ranges and total_size >= self.MIN_MULTIPART_SIZE:
                    supports_ranges = True
                    resp.close()
                    return final_url, total_size, supports_ranges, content_type, None
                # Server returned full 200 stream without Range support — reuse it!
                return final_url, total_size, False, content_type, resp

            resp.close()
        except ValueError:
            raise
        except requests.RequestException:
            pass

        # Fallback: try HEAD if the Range probe didn't succeed
        try:
            head_resp = self._session.head(
                final_url,
                headers=self.get_headers(final_url),
                allow_redirects=True,
                timeout=(5, 8),
            )
            final_url = head_resp.url or final_url
            content_type = head_resp.headers.get("Content-Type", content_type).lower()
            if "text/html" in content_type:
                head_resp.close()
                raise ValueError("The server returned an HTML page instead of a video file.")

            if head_resp.status_code < 400:
                cl = head_resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_size = int(cl)
                accept_ranges = head_resp.headers.get("Accept-Ranges", "").lower()
                supports_ranges = "bytes" in accept_ranges
            head_resp.close()
        except ValueError:
            raise
        except requests.RequestException:
            pass

        if "text/html" in content_type:
            raise ValueError("The server returned an HTML page instead of a video file.")

        return final_url, total_size, supports_ranges, content_type, preopened

    def _compute_metrics(self, downloaded, total_size, start_time, samples):
        now = time.time()
        elapsed = max(now - start_time, 0.001)

        samples.append((now, downloaded))
        cutoff = now - 2.0
        while len(samples) > 2 and samples[0][0] < cutoff:
            samples.pop(0)

        if len(samples) >= 2 and (now - samples[0][0]) >= 0.1:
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
        }

    def _is_cancelled(self, status_data, lock, cancel_event):
        if cancel_event.is_set():
            return True
        with lock:
            if status_data.get("cancel_requested", False):
                cancel_event.set()
                return True
        return False

    def _download_multipart(self, final_url, total_size, status, status_data, lock, start_time):
        """Download using concurrent HTTP Range workers with dynamic work-stealing."""
        num_segments = max(
            self.max_workers,
            min(
                self.MAX_SEGMENTS,
                (total_size + self.SEGMENT_TARGET_SIZE - 1) // self.SEGMENT_TARGET_SIZE,
            ),
        )
        worker_count = min(self.max_workers, num_segments)

        seg_size = total_size // num_segments
        work_queue = queue.Queue()
        offset = 0
        for idx in range(num_segments):
            end = total_size - 1 if idx == num_segments - 1 else (offset + seg_size - 1)
            work_queue.put((offset, end))
            offset = end + 1

        # Pre-allocate temporary file (mark sparse on Windows NTFS to prevent zero-fill stalls)
        with open(self.temp_filepath, "wb") as f:
            _mark_file_sparse(f)
            f.truncate(total_size)

        bytes_lock = threading.Lock()
        seg_lock = threading.Lock()
        shared = {"downloaded": 0}
        active_segments = {}  # seg_id -> {"cursor": int, "end": int}
        next_seg_id = [0]
        errors = []
        cancel_event = threading.Event()
        range_ignored = threading.Event()

        def acquire_segment():
            """Pop next segment from queue, or steal the second half of the largest active segment."""
            try:
                seg_start, seg_end = work_queue.get_nowait()
                with seg_lock:
                    seg_id = next_seg_id[0]
                    next_seg_id[0] += 1
                    seg = {"cursor": seg_start, "end": seg_end}
                    active_segments[seg_id] = seg
                return seg_id, seg, True
            except queue.Empty:
                pass

            # Work-stealing: split the active segment with the most remaining bytes
            with seg_lock:
                best_id = None
                best_remaining = 0
                for sid, s in active_segments.items():
                    rem = (s["end"] - s["cursor"]) + 1
                    if rem > best_remaining:
                        best_remaining = rem
                        best_id = sid

                if best_id is None or best_remaining < self.MIN_STEAL_BYTES:
                    return None, None, False

                victim = active_segments[best_id]
                mid = victim["cursor"] + (best_remaining // 2)
                stolen_end = victim["end"]
                victim["end"] = mid - 1

                seg_id = next_seg_id[0]
                next_seg_id[0] += 1
                seg = {"cursor": mid, "end": stolen_end}
                active_segments[seg_id] = seg
                return seg_id, seg, False

        def worker():
            # Each worker owns a dedicated keep-alive session (thread-safe, zero pool contention)
            session = self._create_session(pool_size=2)
            headers_base = self.get_headers(final_url)
            pending_bytes = 0
            last_flush = time.monotonic()

            def flush_bytes(force=False):
                nonlocal pending_bytes, last_flush
                if pending_bytes == 0:
                    return
                now_m = time.monotonic()
                if force or pending_bytes >= 262144 or (now_m - last_flush) >= 0.08:
                    with bytes_lock:
                        shared["downloaded"] += pending_bytes
                    pending_bytes = 0
                    last_flush = now_m

            try:
                with open(self.temp_filepath, "r+b", buffering=self.FILE_BUFFER_SIZE) as fh:
                    while not cancel_event.is_set():
                        seg_id, seg, from_queue = acquire_segment()
                        if seg is None:
                            flush_bytes(force=True)
                            return

                        attempts = 0
                        try:
                            while not cancel_event.is_set():
                                with seg_lock:
                                    cursor = seg["cursor"]
                                    seg_end = seg["end"]
                                if cursor > seg_end:
                                    break

                                try:
                                    req_headers = dict(headers_base)
                                    req_headers["Range"] = f"bytes={cursor}-{seg_end}"
                                    with session.get(
                                        final_url,
                                        headers=req_headers,
                                        stream=True,
                                        allow_redirects=True,
                                        timeout=(8, 15),
                                    ) as resp:
                                        if resp.status_code == 429 or resp.status_code == 503:
                                            raise requests.HTTPError(
                                                f"HTTP {resp.status_code} rate limit",
                                                response=resp,
                                            )
                                        if resp.status_code == 200 and cursor > 0:
                                            # Server ignored Range header — abort multipart cleanly
                                            range_ignored.set()
                                            cancel_event.set()
                                            return
                                        if resp.status_code not in (200, 206):
                                            resp.raise_for_status()

                                        fh.seek(cursor)
                                        for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                                            if not chunk:
                                                continue
                                            if cancel_event.is_set():
                                                return

                                            with seg_lock:
                                                current_end = seg["end"]
                                                remaining_in_seg = (current_end - cursor) + 1
                                                if remaining_in_seg <= 0:
                                                    break
                                                if len(chunk) > remaining_in_seg:
                                                    chunk = chunk[:remaining_in_seg]
                                                write_len = len(chunk)
                                                cursor += write_len
                                                seg["cursor"] = cursor

                                            fh.write(chunk)
                                            pending_bytes += write_len
                                            flush_bytes(force=False)

                                            if cursor > current_end:
                                                break

                                    with seg_lock:
                                        done_seg = seg["cursor"] > seg["end"]
                                    if not done_seg and not cancel_event.is_set():
                                        raise IOError("Incomplete segment stream")

                                    # Flush buffer so stolen boundary stays consistent on disk
                                    fh.flush()
                                    attempts = 0
                                    break

                                except Exception as exc:
                                    if cancel_event.is_set():
                                        return
                                    attempts += 1
                                    if attempts >= self.MAX_RETRIES:
                                        errors.append(exc)
                                        cancel_event.set()
                                        return
                                    backoff = min(2.0, 0.25 * attempts)
                                    time.sleep(backoff)
                        finally:
                            with seg_lock:
                                active_segments.pop(seg_id, None)
                            flush_bytes(force=True)
                            if from_queue:
                                work_queue.task_done()
            finally:
                flush_bytes(force=True)
                session.close()

        threads = [
            threading.Thread(target=worker, daemon=True)
            for _ in range(worker_count)
        ]

        self.update_status(
            status,
            status_data,
            lock,
            status="downloading",
            running=True,
            connections=worker_count,
            mode=f"Turbo ({worker_count}x streams)",
            message=f"Downloading {self.movie_name} ({worker_count} parallel streams)...",
        )

        for t in threads:
            t.start()

        samples = [(start_time, 0)]
        last_update = 0.0

        while any(t.is_alive() for t in threads):
            if self._is_cancelled(status_data, lock, cancel_event):
                break

            now = time.time()
            if now - last_update >= self.STATUS_INTERVAL:
                with bytes_lock:
                    current_bytes = shared["downloaded"]
                metrics = self._compute_metrics(current_bytes, total_size, start_time, samples)
                self.update_status(
                    status,
                    status_data,
                    lock,
                    status="downloading",
                    running=True,
                    completed=False,
                    cancelled=False,
                    movie_name=self.movie_name,
                    connections=worker_count,
                    mode=f"Turbo ({worker_count}x streams)",
                    filename=self.filepath,
                    file_basename=self.basename,
                    error=None,
                    message=f"Downloading {self.movie_name}...",
                    **metrics,
                )
                last_update = now

            time.sleep(0.05)

        for t in threads:
            t.join()

        if range_ignored.is_set():
            raise _RangeIgnoredError("Server ignored HTTP Range request")

        with lock:
            user_cancelled = bool(status_data.get("cancel_requested", False))

        if errors and not user_cancelled:
            raise errors[0]

        return shared["downloaded"]

    def _download_single(
        self,
        final_url,
        total_size,
        status,
        status_data,
        lock,
        start_time,
        preopened_response=None,
    ):
        """High-buffer single-stream fallback when server lacks Range support."""
        downloaded = 0
        samples = [(start_time, 0)]
        last_update = 0.0
        cancel_event = threading.Event()

        def _stream_from(response):
            nonlocal downloaded, total_size, last_update
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                raise ValueError("The server returned an HTML page instead of a file.")

            if total_size <= 0:
                cl = response.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_size = int(cl)

            self.update_status(
                status,
                status_data,
                lock,
                status="downloading",
                running=True,
                connections=1,
                mode="Direct Stream",
                total=round(total_size / (1024 * 1024), 2) if total_size else 0,
                message=f"Downloading {self.movie_name}...",
            )

            with open(self.temp_filepath, "wb", buffering=self.SINGLE_CHUNK_SIZE) as file:
                for chunk in response.iter_content(chunk_size=self.SINGLE_CHUNK_SIZE):
                    if not chunk:
                        continue

                    if self._is_cancelled(status_data, lock, cancel_event):
                        break

                    file.write(chunk)
                    downloaded += len(chunk)

                    now = time.time()
                    if now - last_update >= self.STATUS_INTERVAL:
                        metrics = self._compute_metrics(downloaded, total_size, start_time, samples)
                        self.update_status(
                            status,
                            status_data,
                            lock,
                            status="downloading",
                            running=True,
                            completed=False,
                            cancelled=False,
                            movie_name=self.movie_name,
                            connections=1,
                            mode="Direct Stream",
                            filename=self.filepath,
                            file_basename=self.basename,
                            error=None,
                            message=f"Downloading {self.movie_name}...",
                            **metrics,
                        )
                        last_update = now

        if preopened_response is not None:
            with preopened_response as response:
                _stream_from(response)
        else:
            with self._session.get(
                final_url,
                headers=self.get_headers(final_url),
                stream=True,
                allow_redirects=True,
                timeout=(10, 30),
            ) as response:
                _stream_from(response)

        return downloaded, total_size

    def _cleanup_part_file(self):
        try:
            if os.path.exists(self.temp_filepath):
                os.remove(self.temp_filepath)
        except OSError:
            pass

    def download(self, status_or_data, status_data_or_lock, lock=None):
        """
        Execute download.
        Supports both:
          - download(status_data, lock)
          - download(status, status_data, lock)
        """
        if lock is None:
            status = None
            status_data = status_or_data
            lock = status_data_or_lock
        else:
            status = status_or_data
            status_data = status_data_or_lock

        start_time = time.time()
        downloaded = 0
        total_size = 0
        preopened = None

        try:
            self.validate_url()
        except ValueError as e:
            self.set_error(status_data, lock, str(e), status)
            raise

        self.update_status(
            status,
            status_data,
            lock,
            status="connecting",
            running=True,
            completed=False,
            cancelled=False,
            cancel_requested=False,
            movie_name=self.movie_name,
            quality=self.quality,
            percentage=0,
            downloaded=0,
            total=0,
            speed=0,
            connections=0,
            mode="Probing server...",
            eta="00:00",
            elapsed="00:00",
            filename=self.filepath,
            file_basename=self.basename,
            error=None,
            message=f"Connecting to {self.movie_name}...",
        )

        print()
        print("=" * 60)
        print("DOWNLOAD START")
        print("=" * 60)
        print("Movie:", self.movie_name)
        print("URL:", self.url)
        print("File:", self.filepath)
        print("Environment:", "Vercel" if self.is_vercel else "Local")
        print("=" * 60)

        try:
            final_url, total_size, supports_ranges, _, preopened = self._probe_url()
            total_mb = total_size / (1024 * 1024) if total_size > 0 else 0

            self.update_status(
                status,
                status_data,
                lock,
                status="starting",
                running=True,
                completed=False,
                cancelled=False,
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
                        status,
                        status_data,
                        lock,
                        start_time,
                    )
                except _RangeIgnoredError:
                    # Server claimed Range support but returned 200 on offset > 0; fallback safely
                    self._cleanup_part_file()
                    downloaded, total_size = self._download_single(
                        final_url,
                        total_size,
                        status,
                        status_data,
                        lock,
                        start_time,
                    )
                    total_mb = total_size / (1024 * 1024) if total_size > 0 else 0
            else:
                downloaded, total_size = self._download_single(
                    final_url,
                    total_size,
                    status,
                    status_data,
                    lock,
                    start_time,
                    preopened_response=preopened,
                )
                preopened = None
                total_mb = total_size / (1024 * 1024) if total_size > 0 else 0

            with lock:
                cancelled = bool(status_data.get("cancel_requested", False))

            if cancelled:
                self._cleanup_part_file()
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
                return

            if downloaded <= 0:
                raise ValueError("Download finished with zero bytes received.")

            if total_size > 0 and downloaded != total_size:
                raise ValueError(
                    f"Incomplete download: received {downloaded} of {total_size} bytes."
                )

            os.replace(self.temp_filepath, self.filepath)

            duration = max(time.time() - start_time, 0.001)
            final_mb = downloaded / (1024 * 1024)
            average_speed = downloaded / duration / (1024 * 1024)

            self.update_status(
                status,
                status_data,
                lock,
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

            print()
            print("=" * 60)
            print("DOWNLOAD FINISHED")
            print("=" * 60)
            print("Movie:", self.movie_name)
            print("File:", self.filepath)
            print("Size:", round(final_mb, 2), "MB")
            print("Average speed:", round(average_speed, 2), "MB/s")
            print("=" * 60)

        except requests.exceptions.Timeout as e:
            self._cleanup_part_file()
            self.set_error(status_data, lock, f"Connection timed out: {e}", status)
            raise
        except requests.exceptions.ConnectionError as e:
            self._cleanup_part_file()
            self.set_error(status_data, lock, f"Connection error: {e}", status)
            raise
        except requests.exceptions.HTTPError as e:
            self._cleanup_part_file()
            self.set_error(status_data, lock, f"HTTP error: {e}", status)
            raise
        except (requests.RequestException, OSError, ValueError) as e:
            self._cleanup_part_file()
            self.set_error(status_data, lock, str(e), status)
            raise
        except Exception as e:
            self._cleanup_part_file()
            self.set_error(status_data, lock, f"Download failed: {e}", status)
            raise
        finally:
            if preopened is not None:
                try:
                    preopened.close()
                except Exception:
                    pass
            try:
                self._session.close()
            except Exception:
                pass
