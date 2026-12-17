import os
import time
import queue
import tempfile
import threading
import requests
from requests.adapters import HTTPAdapter
from urllib.parse import urlparse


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


class MovieDownloader:
    """High-speed multi-connection movie downloader with progress and cancellation."""

    DEFAULT_WORKERS = 8
    CHUNK_SIZE = 512 * 1024          # 512 KB read/write buffer
    MIN_MULTIPART_SIZE = 2 * 1024 * 1024  # 2 MB threshold for parallel ranges
    SEGMENT_TARGET_SIZE = 8 * 1024 * 1024 # 8 MB work segments for balanced workers
    STATUS_INTERVAL = 0.15           # Throttle status dict updates (seconds)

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

        self._session = self._create_session()

    def _create_session(self):
        session = requests.Session()
        pool_size = max(16, self.max_workers * 2)
        adapter = HTTPAdapter(
            pool_connections=pool_size,
            pool_maxsize=pool_size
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
            "Connection": "keep-alive"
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
            "metadata.goog"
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
            "message": message
        }
        self.update_status(status, status_data, lock, **values)

    def _probe_url(self):
        """
        Inspect final URL (after redirects), Content-Length, and Range support.
        Returns (final_url, total_size, supports_ranges, content_type).
        """
        headers = self.get_headers(self.url)
        final_url = self.url
        total_size = 0
        supports_ranges = False
        content_type = ""

        try:
            head_resp = self._session.head(
                self.url,
                headers=headers,
                allow_redirects=True,
                timeout=(15, 30)
            )
            final_url = head_resp.url or self.url
            content_type = head_resp.headers.get("Content-Type", "").lower()

            if head_resp.status_code < 400:
                cl = head_resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_size = int(cl)
                accept_ranges = head_resp.headers.get("Accept-Ranges", "").lower()
                supports_ranges = "bytes" in accept_ranges
            head_resp.close()
        except requests.RequestException:
            pass

        # If HEAD didn't give size or range confirmation, probe with 1-byte Range GET
        if total_size <= 0 or not supports_ranges:
            probe_headers = self.get_headers(final_url)
            probe_headers["Range"] = "bytes=0-0"
            try:
                with self._session.get(
                    final_url,
                    headers=probe_headers,
                    stream=True,
                    allow_redirects=True,
                    timeout=(15, 30)
                ) as probe_resp:
                    final_url = probe_resp.url or final_url
                    content_type = probe_resp.headers.get("Content-Type", content_type).lower()
                    if "text/html" in content_type:
                        raise ValueError("The server returned an HTML page instead of a video file.")

                    probe_resp.raise_for_status()

                    if probe_resp.status_code == 206:
                        supports_ranges = True
                        cr = probe_resp.headers.get("Content-Range", "")
                        if "/" in cr:
                            total_part = cr.rsplit("/", 1)[-1].strip()
                            if total_part.isdigit():
                                total_size = int(total_part)
                    elif probe_resp.status_code == 200:
                        cl = probe_resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            total_size = int(cl)
                        accept_ranges = probe_resp.headers.get("Accept-Ranges", "").lower()
                        if "bytes" in accept_ranges:
                            supports_ranges = True
            except ValueError:
                raise
            except requests.RequestException:
                # Let the main GET handle or raise a clear connection error
                pass

        if "text/html" in content_type:
            raise ValueError("The server returned an HTML page instead of a video file.")

        return final_url, total_size, supports_ranges, content_type

    def _compute_metrics(self, downloaded, total_size, start_time, samples):
        now = time.time()
        elapsed = max(now - start_time, 0.001)

        samples.append((now, downloaded))
        cutoff = now - 1.5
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
            "elapsed": self.format_time(elapsed)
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
        """Download using concurrent HTTP Range workers for maximum throughput."""
        num_segments = max(
            self.max_workers,
            min(32, (total_size + self.SEGMENT_TARGET_SIZE - 1) // self.SEGMENT_TARGET_SIZE)
        )
        worker_count = min(self.max_workers, num_segments)

        seg_size = total_size // num_segments
        work_queue = queue.Queue()
        offset = 0
        for idx in range(num_segments):
            end = total_size - 1 if idx == num_segments - 1 else (offset + seg_size - 1)
            work_queue.put((offset, end))
            offset = end + 1

        # Pre-allocate temporary file
        with open(self.temp_filepath, "wb") as f:
            f.truncate(total_size)

        bytes_lock = threading.Lock()
        shared = {"downloaded": 0}
        errors = []
        cancel_event = threading.Event()

        def worker():
            headers_base = self.get_headers(final_url)
            with open(self.temp_filepath, "r+b") as fh:
                while not cancel_event.is_set():
                    try:
                        seg_start, seg_end = work_queue.get_nowait()
                    except queue.Empty:
                        return

                    cursor = seg_start
                    attempts = 0
                    try:
                        while cursor <= seg_end and not cancel_event.is_set():
                            try:
                                req_headers = dict(headers_base)
                                req_headers["Range"] = f"bytes={cursor}-{seg_end}"
                                with self._session.get(
                                    final_url,
                                    headers=req_headers,
                                    stream=True,
                                    allow_redirects=True,
                                    timeout=(20, 60)
                                ) as resp:
                                    if resp.status_code not in (200, 206):
                                        resp.raise_for_status()

                                    fh.seek(cursor)
                                    for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                                        if not chunk:
                                            continue
                                        if cancel_event.is_set():
                                            return

                                        # Guard against server ignoring Range and returning whole file
                                        remaining_in_seg = (seg_end - cursor) + 1
                                        if len(chunk) > remaining_in_seg:
                                            chunk = chunk[:remaining_in_seg]

                                        fh.write(chunk)
                                        written = len(chunk)
                                        cursor += written

                                        with bytes_lock:
                                            shared["downloaded"] += written

                                        if cursor > seg_end:
                                            break

                                if cursor <= seg_end and not cancel_event.is_set():
                                    raise IOError("Incomplete segment stream")

                            except Exception as exc:
                                if cancel_event.is_set():
                                    return
                                attempts += 1
                                if attempts >= 3:
                                    errors.append(exc)
                                    cancel_event.set()
                                    return
                                time.sleep(0.4 * attempts)
                    finally:
                        work_queue.task_done()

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
            message=f"Downloading {self.movie_name} ({worker_count} parallel streams)..."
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
                    **metrics
                )
                last_update = now

            time.sleep(0.08)

        for t in threads:
            t.join()

        if errors and not cancel_event.is_set():
            raise errors[0]
        if errors and cancel_event.is_set() and not status_data.get("cancel_requested", False):
            raise errors[0]

        return shared["downloaded"]

    def _download_single(self, final_url, total_size, status, status_data, lock, start_time):
        """High-buffer single-stream fallback when server lacks Range support."""
        downloaded = 0
        samples = [(start_time, 0)]
        last_update = 0.0
        cancel_event = threading.Event()

        with self._session.get(
            final_url,
            headers=self.get_headers(final_url),
            stream=True,
            allow_redirects=True,
            timeout=(20, 120)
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
                mode="Direct Stream",
                total=round(total_size / (1024 * 1024), 2) if total_size else 0,
                message=f"Downloading {self.movie_name}..."
            )

            with open(self.temp_filepath, "wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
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
                            **metrics
                        )
                        last_update = now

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
            message=f"Connecting to {self.movie_name}..."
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
                message=f"Starting {self.movie_name}..."
            )

            if supports_ranges and total_size >= self.MIN_MULTIPART_SIZE:
                downloaded = self._download_multipart(
                    final_url,
                    total_size,
                    status,
                    status_data,
                    lock,
                    start_time
                )
            else:
                downloaded, total_size = self._download_single(
                    final_url,
                    total_size,
                    status,
                    status_data,
                    lock,
                    start_time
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
                    message=f"{self.movie_name} download cancelled"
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
                message=f"{self.movie_name} download completed"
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
