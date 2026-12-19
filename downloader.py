import os
import socket
import tempfile
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection


class _RangeIgnoredError(Exception):
    """Raised when a server ignores Range headers and returns HTTP 200 for a partial request."""


def _build_socket_options():
    """Enable TCP_NODELAY and a larger receive buffer for high-throughput downloads."""
    options = list(HTTPConnection.default_socket_options)
    options.append((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1))
    if hasattr(socket, "SO_RCVBUF"):
        options.append((socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024))
    return options


class _TurboHTTPAdapter(HTTPAdapter):
    """HTTPAdapter tuned with larger socket receive buffers and TCP_NODELAY."""

    def __init__(self, *args, use_turbo_sockets=True, **kwargs):
        self._use_turbo_sockets = use_turbo_sockets
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        if self._use_turbo_sockets:
            pool_kwargs["socket_options"] = _build_socket_options()
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def _create_tuned_session(pool_size=4):
    session = requests.Session()
    try:
        adapter = _TurboHTTPAdapter(
            pool_connections=pool_size,
            pool_maxsize=pool_size,
            use_turbo_sockets=True,
        )
    except Exception:
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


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


def default_download_headers(url):
    parsed = urlparse(url or "")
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


def validate_download_url(url):
    if not url:
        raise ValueError("Download URL is missing")

    parsed = urlparse(url)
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


def probe_download_url(url, session=None, timeout=(6, 10)):
    """
    Fast single-round-trip probe using Range: bytes=0-0 (HEAD fallback).
    Returns (final_url, total_size, supports_ranges, content_type, cors_origin).
    """
    validate_download_url(url)
    own_session = session is None
    sess = session or _create_tuned_session(pool_size=2)
    final_url = url
    total_size = 0
    supports_ranges = False
    content_type = ""
    cors_origin = ""

    try:
        # 1) Single-trip Range GET probe (works even when servers block HEAD)
        probe_headers = default_download_headers(url)
        probe_headers["Range"] = "bytes=0-0"
        try:
            with sess.get(
                url,
                headers=probe_headers,
                stream=True,
                allow_redirects=True,
                timeout=timeout,
            ) as resp:
                final_url = resp.url or url
                content_type = resp.headers.get("Content-Type", "").lower()
                cors_origin = resp.headers.get("Access-Control-Allow-Origin", "")
                if "text/html" in content_type:
                    raise ValueError("The server returned an HTML page instead of a video file.")

                if resp.status_code == 206:
                    supports_ranges = True
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        total_part = cr.rsplit("/", 1)[-1].strip()
                        if total_part.isdigit():
                            total_size = int(total_part)
                elif resp.status_code == 200:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        total_size = int(cl)
                    accept_ranges = resp.headers.get("Accept-Ranges", "").lower()
                    supports_ranges = "bytes" in accept_ranges
                elif resp.status_code == 416:
                    # Empty file or range rejected; inspect via HEAD below
                    pass
                else:
                    resp.raise_for_status()
        except ValueError:
            raise
        except requests.RequestException:
            pass

        # 2) HEAD fallback only if Range probe didn't yield size
        if total_size <= 0:
            try:
                head_resp = sess.head(
                    final_url,
                    headers=default_download_headers(final_url),
                    allow_redirects=True,
                    timeout=timeout,
                )
                try:
                    final_url = head_resp.url or final_url
                    content_type = head_resp.headers.get("Content-Type", content_type).lower()
                    cors_origin = head_resp.headers.get("Access-Control-Allow-Origin", cors_origin)
                    if "text/html" in content_type:
                        raise ValueError("The server returned an HTML page instead of a video file.")
                    if head_resp.status_code < 400:
                        cl = head_resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            total_size = int(cl)
                        if not supports_ranges:
                            accept_ranges = head_resp.headers.get("Accept-Ranges", "").lower()
                            supports_ranges = "bytes" in accept_ranges
                finally:
                    head_resp.close()
            except ValueError:
                raise
            except requests.RequestException:
                pass

        if "text/html" in content_type:
            raise ValueError("The server returned an HTML page instead of a video file.")

        return final_url, total_size, supports_ranges, content_type, cors_origin
    finally:
        if own_session:
            sess.close()


class MovieDownloader:
    """High-speed adaptive multi-connection movie downloader with dynamic work-stealing."""

    DEFAULT_WORKERS = max(1, min(32, int(os.getenv("INFOJOY_DOWNLOAD_WORKERS", "16"))))
    CHUNK_SIZE = 1024 * 1024                 # 1 MB read chunk size
    FILE_BUFFER_SIZE = 2 * 1024 * 1024       # 2 MB buffered write per worker
    MIN_MULTIPART_SIZE = 2 * 1024 * 1024     # 2 MB threshold for parallel ranges
    MIN_STEAL_BYTES = 4 * 1024 * 1024        # Steal half of a range if >= 4 MB remains
    PROGRESS_FLUSH_BYTES = 512 * 1024        # Flush thread-local byte delta every 512 KB
    STATUS_INTERVAL = 0.15                   # Throttle status dict updates (seconds)

    def __init__(self, movie_data, max_workers=None):
        self.data = movie_data
        workers = self.DEFAULT_WORKERS if max_workers is None else int(max_workers)
        self.max_workers = max(1, min(32, workers))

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

        self._thread_local = threading.local()

    def _get_worker_session(self):
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = _create_tuned_session(pool_size=2)
            self._thread_local.session = session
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
        return default_download_headers(url or self.url or "")

    def validate_url(self):
        validate_download_url(self.url)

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

    def _choose_worker_count(self, total_size):
        if total_size < 4 * 1024 * 1024:
            return min(self.max_workers, 4)
        if total_size < 32 * 1024 * 1024:
            return min(self.max_workers, 8)
        return self.max_workers

    def _probe_url(self):
        """Returns (final_url, total_size, supports_ranges, content_type)."""
        final_url, total_size, supports_ranges, content_type, _ = probe_download_url(
            self.url,
            session=self._get_worker_session(),
            timeout=(6, 10),
        )
        return final_url, total_size, supports_ranges, content_type

    def _compute_metrics(self, downloaded, total_size, start_time, samples):
        now = time.time()
        elapsed = max(now - start_time, 0.001)

        samples.append((now, downloaded))
        cutoff = now - 2.0
        while len(samples) > 2 and samples[0][0] < cutoff:
            samples.pop(0)

        if len(samples) >= 2 and (now - samples[0][0]) >= 0.12:
            dt = now - samples[0][0]
            db = downloaded - samples[0][1]
            speed_bytes = max(0.0, db / dt)
        else:
            speed_bytes = downloaded / elapsed

        speed_mb = speed_bytes / (1024 * 1024)
        downloaded_mb = downloaded / (1024 * 1024)
        total_mb = total_size / (1024 * 1024) if total_size > 0 else 0

        percentage = min((downloaded / total_size) * 100, 100.0) if total_size > 0 else 0.0
        eta_seconds = (
            max(total_size - downloaded, 0) / speed_bytes
            if total_size > 0 and speed_bytes > 0
            else 0
        )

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
        """
        IDM/aria2-style concurrent HTTP Range downloader with contiguous initial ranges
        and dynamic work-stealing to eliminate slow-tail stalls without extra round-trips.
        """
        worker_count = self._choose_worker_count(total_size)
        base_size = total_size // worker_count

        # Shared mutable range slots protected by state_lock
        slots = []
        offset = 0
        for idx in range(worker_count):
            end = total_size - 1 if idx == worker_count - 1 else (offset + base_size - 1)
            slots.append({"cursor": offset, "end": end, "active": True})
            offset = end + 1

        # Pre-allocate temporary file
        with open(self.temp_filepath, "wb") as f:
            f.truncate(total_size)

        state_lock = threading.Lock()
        shared = {"downloaded": 0}
        errors = []
        cancel_event = threading.Event()

        def try_steal_range(slot_idx):
            """Split the largest remaining active range in half for zero slow-tail stalls."""
            with state_lock:
                best_idx = -1
                best_remaining = self.MIN_STEAL_BYTES - 1
                for i, s in enumerate(slots):
                    if not s["active"]:
                        continue
                    rem = s["end"] - s["cursor"] + 1
                    if rem > best_remaining:
                        best_remaining = rem
                        best_idx = i

                if best_idx == -1:
                    slots[slot_idx]["active"] = False
                    return False

                victim = slots[best_idx]
                remaining = victim["end"] - victim["cursor"] + 1
                split_point = victim["cursor"] + (remaining // 2)
                stolen_end = victim["end"]
                victim["end"] = split_point - 1

                slots[slot_idx]["cursor"] = split_point
                slots[slot_idx]["end"] = stolen_end
                slots[slot_idx]["active"] = True
                return True

        def flush_local_bytes(delta):
            if delta > 0:
                with state_lock:
                    shared["downloaded"] += delta

        def worker(slot_idx):
            session = _create_tuned_session(pool_size=2)
            headers_base = self.get_headers(final_url)
            local_pending = 0
            try:
                with open(self.temp_filepath, "r+b", buffering=self.FILE_BUFFER_SIZE) as fh:
                    file_pos = -1

                    while not cancel_event.is_set():
                        with state_lock:
                            slot = slots[slot_idx]
                            req_start = slot["cursor"]
                            req_end = slot["end"]

                        if req_start > req_end:
                            if not try_steal_range(slot_idx):
                                return
                            continue

                        attempts = 0
                        while not cancel_event.is_set():
                            with state_lock:
                                req_start = slots[slot_idx]["cursor"]
                                req_end = slots[slot_idx]["end"]

                            if req_start > req_end:
                                break

                            try:
                                req_headers = dict(headers_base)
                                req_headers["Range"] = f"bytes={req_start}-{req_end}"
                                with session.get(
                                    final_url,
                                    headers=req_headers,
                                    stream=True,
                                    allow_redirects=True,
                                    timeout=(15, 45),
                                ) as resp:
                                    # Guard against server ignoring Range header on non-zero offset
                                    if req_start > 0 and resp.status_code == 200:
                                        raise _RangeIgnoredError(
                                            "Server ignored HTTP Range header and returned full content."
                                        )
                                    if resp.status_code not in (200, 206):
                                        resp.raise_for_status()

                                    for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                                        if not chunk:
                                            continue
                                        if cancel_event.is_set():
                                            return

                                        with state_lock:
                                            slot = slots[slot_idx]
                                            remaining = slot["end"] - slot["cursor"] + 1
                                            if remaining <= 0:
                                                break
                                            write_pos = slot["cursor"]
                                            to_write = len(chunk) if len(chunk) <= remaining else remaining
                                            slot["cursor"] += to_write

                                        if file_pos != write_pos:
                                            fh.seek(write_pos)
                                        if to_write == len(chunk):
                                            fh.write(chunk)
                                        else:
                                            fh.write(chunk[:to_write])
                                        file_pos = write_pos + to_write

                                        local_pending += to_write
                                        if local_pending >= self.PROGRESS_FLUSH_BYTES:
                                            flush_local_bytes(local_pending)
                                            local_pending = 0

                                        if to_write >= remaining:
                                            break

                                with state_lock:
                                    done_with_slot = slots[slot_idx]["cursor"] > slots[slot_idx]["end"]
                                if done_with_slot:
                                    break
                                raise IOError("Incomplete segment stream")

                            except _RangeIgnoredError as exc:
                                errors.append(exc)
                                cancel_event.set()
                                return
                            except Exception as exc:
                                if cancel_event.is_set():
                                    return
                                attempts += 1
                                if attempts >= 4:
                                    errors.append(exc)
                                    cancel_event.set()
                                    return
                                time.sleep(0.35 * attempts)
            finally:
                flush_local_bytes(local_pending)
                with state_lock:
                    slots[slot_idx]["active"] = False
                session.close()

        threads = [
            threading.Thread(target=worker, args=(idx,), daemon=True)
            for idx in range(worker_count)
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
                with state_lock:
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

            time.sleep(0.08)

        for t in threads:
            t.join()

        if errors and not status_data.get("cancel_requested", False):
            raise errors[0]

        return shared["downloaded"]

    def _download_single(self, final_url, total_size, status, status_data, lock, start_time):
        """High-buffer single-stream download with tuned sockets and 1 MB chunks."""
        session = _create_tuned_session(pool_size=2)
        downloaded = 0
        samples = [(start_time, 0)]
        last_update = 0.0
        cancel_event = threading.Event()

        try:
            with session.get(
                final_url,
                headers=self.get_headers(final_url),
                stream=True,
                allow_redirects=True,
                timeout=(15, 120),
            ) as response:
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
                    mode="Direct Stream (Turbo Buffer)",
                    total=round(total_size / (1024 * 1024), 2) if total_size else 0,
                    message=f"Downloading {self.movie_name}...",
                )

                with open(self.temp_filepath, "wb", buffering=self.FILE_BUFFER_SIZE) as file:
                    for chunk in response.iter_content(chunk_size=self.CHUNK_SIZE):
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
                                mode="Direct Stream (Turbo Buffer)",
                                filename=self.filepath,
                                file_basename=self.basename,
                                error=None,
                                message=f"Downloading {self.movie_name}...",
                                **metrics,
                            )
                            last_update = now
        finally:
            session.close()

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
            final_url, total_size, supports_ranges, _ = self._probe_url()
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
                    print("Server ignored Range requests; falling back to single-stream download.")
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
                )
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
            print("Time:", round(duration, 2), "s")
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
