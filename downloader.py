import os
import time
import threading
import requests

from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter


class MovieDownloader:

    # ============================================================
    # SPEED SETTINGS
    # ============================================================

    MAX_WORKERS = 12

    # 128 MB per HTTP range
    PART_SIZE = 128 * 1024 * 1024

    # 4 MB network reads
    CHUNK_SIZE = 4 * 1024 * 1024

    # File buffering
    FILE_BUFFER = 16 * 1024 * 1024

    CONNECT_TIMEOUT = 15
    READ_TIMEOUT = 120

    RETRIES = 4

    PROGRESS_INTERVAL = 0.5

    # ============================================================
    # INIT
    # ============================================================

    def __init__(self, movie_data):

        self.data = movie_data

        self.url = getattr(
            movie_data,
            "f_link",
            None
        )

        if self.url:
            self.url = str(self.url).strip()

        self.movie_name = str(
            getattr(
                movie_data,
                "movie_name",
                "movie"
            )
        ).strip()

        if not self.movie_name:
            self.movie_name = "movie"

        # ========================================================
        # FOLDER
        # ========================================================

        self.is_vercel = (
            os.getenv("VERCEL") == "1"
            or os.getenv("VERCEL_ENV") is not None
        )

        if self.is_vercel:
            self.folder = "/tmp/Infojoy"
        else:
            self.folder = os.path.join(
                os.path.expanduser("~"),
                "Downloads",
                "Infojoy"
            )

        os.makedirs(
            self.folder,
            exist_ok=True
        )

        # ========================================================
        # SAFE FILE NAME
        # ========================================================

        filename = self.movie_name

        for char in '<>:"/\\|?*':
            filename = filename.replace(
                char,
                "_"
            )

        filename = filename.strip()

        if not filename:
            filename = "movie"

        self.filepath = os.path.join(
            self.folder,
            filename + ".mp4"
        )

    # ============================================================
    # SESSION
    # ============================================================

    def create_session(self):

        session = requests.Session()

        session.headers.update(
            self.get_headers()
        )

        adapter = HTTPAdapter(
            pool_connections=self.MAX_WORKERS,
            pool_maxsize=self.MAX_WORKERS,
            max_retries=0,
            pool_block=False
        )

        session.mount(
            "http://",
            adapter
        )

        session.mount(
            "https://",
            adapter
        )

        return session

    # ============================================================
    # HEADERS
    # ============================================================

    def get_headers(self):

        return {
            "User-Agent":
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/142.0.0.0 "
                "Safari/537.36",

            "Accept": "*/*",

            # Prevent transparent compression for binary files.
            "Accept-Encoding": "identity",

            "Connection": "keep-alive"
        }

    # ============================================================
    # FORMAT SIZE
    # ============================================================

    @staticmethod
    def format_size(size):

        try:
            size = float(size)
        except Exception:
            return "0 B"

        if size < 1024:
            return f"{size:.0f} B"

        if size < 1024 ** 2:
            return f"{size / 1024:.2f} KB"

        if size < 1024 ** 3:
            return f"{size / 1024 ** 2:.2f} MB"

        return f"{size / 1024 ** 3:.2f} GB"

    # ============================================================
    # FORMAT TIME
    # ============================================================

    @staticmethod
    def format_time(seconds):

        try:
            seconds = int(max(0, seconds))
        except Exception:
            seconds = 0

        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60

        return (
            f"{hours:02d}:"
            f"{minutes:02d}:"
            f"{secs:02d}"
        )

    # ============================================================
    # STATUS UPDATE
    # ============================================================

    def update_status(
        self,
        status_data,
        lock,
        **values
    ):

        with lock:
            status_data.update(values)

    # ============================================================
    # CANCEL CHECK
    # ============================================================

    def cancelled(
        self,
        status_data,
        lock
    ):

        with lock:
            return bool(
                status_data.get(
                    "cancel_requested",
                    False
                )
            )

    # ============================================================
    # ERROR
    # ============================================================

    def error(
        self,
        status_data,
        lock,
        message
    ):

        self.update_status(
            status_data,
            lock,

            status="error",
            running=False,
            completed=False,
            cancelled=False,

            error=str(message),
            message=str(message)
        )

    # ============================================================
    # SERVER INFORMATION
    # ============================================================

    def get_server_info(self):

        session = self.create_session()

        response = None

        try:

            headers = self.get_headers()

            headers["Range"] = "bytes=0-0"

            response = session.get(
                self.url,
                headers=headers,
                stream=True,
                timeout=(
                    self.CONNECT_TIMEOUT,
                    self.READ_TIMEOUT
                ),
                allow_redirects=True
            )

            final_url = response.url

            # ====================================================
            # RANGE SUPPORTED
            # ====================================================

            if response.status_code == 206:

                content_range = response.headers.get(
                    "Content-Range",
                    ""
                )

                if "/" in content_range:

                    total = content_range.split(
                        "/"
                    )[-1].strip()

                    if total.isdigit():

                        return (
                            int(total),
                            True,
                            final_url
                        )

            # ====================================================
            # NORMAL RESPONSE
            # ====================================================

            if response.status_code == 200:

                content_length = response.headers.get(
                    "Content-Length"
                )

                total = 0

                if content_length:

                    try:
                        total = int(content_length)
                    except Exception:
                        total = 0

                return (
                    total,
                    False,
                    final_url
                )

            return (
                0,
                False,
                final_url
            )

        finally:

            if response:

                try:
                    response.close()
                except Exception:
                    pass

            session.close()

    # ============================================================
    # CREATE RANGES
    # ============================================================

    def create_ranges(
        self,
        total_size
    ):

        ranges = []

        start = 0
        index = 0

        while start < total_size:

            end = min(
                start + self.PART_SIZE - 1,
                total_size - 1
            )

            ranges.append(
                (
                    index,
                    start,
                    end
                )
            )

            index += 1
            start = end + 1

        return ranges

    # ============================================================
    # WORKER COUNT
    # ============================================================

    def get_worker_count(
        self,
        total_size
    ):

        parts = (
            total_size +
            self.PART_SIZE -
            1
        ) // self.PART_SIZE

        # Don't create more workers than ranges.
        workers = min(
            self.MAX_WORKERS,
            max(1, parts)
        )

        return int(workers)

    # ============================================================
    # RANGE WORKER
    # ============================================================

    def download_range(
        self,
        session,
        index,
        start,
        end,
        progress,
        cancel_event,
        file_lock
    ):

        expected = (
            end -
            start +
            1
        )

        received = 0

        attempt = 0

        while received < expected:

            if cancel_event.is_set():
                return False

            current_start = (
                start +
                received
            )

            headers = self.get_headers()

            headers["Range"] = (
                f"bytes={current_start}-{end}"
            )

            response = None

            attempt += 1

            try:

                response = session.get(
                    self.url,
                    headers=headers,
                    stream=True,
                    timeout=(
                        self.CONNECT_TIMEOUT,
                        self.READ_TIMEOUT
                    ),
                    allow_redirects=True
                )

                # ------------------------------------------------
                # RANGE MUST RETURN 206
                # ------------------------------------------------

                if response.status_code != 206:

                    raise RuntimeError(
                        f"HTTP {response.status_code}"
                    )

                # ------------------------------------------------
                # WRITE
                # ------------------------------------------------

                while True:

                    if cancel_event.is_set():
                        return False

                    chunk = response.raw.read(
                        self.CHUNK_SIZE
                    )

                    if not chunk:
                        break

                    remaining = (
                        expected -
                        received
                    )

                    if len(chunk) > remaining:

                        chunk = chunk[:remaining]

                    # ------------------------------------------------
                    # Each worker writes only to its own region.
                    # A lock is used only around the actual write.
                    # ------------------------------------------------

                    with file_lock:

                        with open(
                            self.filepath,
                            "r+b",
                            buffering=self.FILE_BUFFER
                        ) as file:

                            file.seek(
                                current_start
                            )

                            file.write(
                                chunk
                            )

                    received += len(chunk)

                    progress[index] = received

                    if received >= expected:
                        break

                # ------------------------------------------------
                # COMPLETE
                # ------------------------------------------------

                if received == expected:

                    return True

                raise RuntimeError(
                    "Connection ended early"
                )

            except Exception as exc:

                print(
                    f"Range {index} "
                    f"attempt {attempt}: "
                    f"{exc}"
                )

                if attempt >= self.RETRIES:

                    return False

                cancel_event.wait(
                    min(
                        attempt * 0.5,
                        3
                    )
                )

            finally:

                if response:

                    try:
                        response.close()
                    except Exception:
                        pass

        return True

    # ============================================================
    # PROGRESS LOOP
    # ============================================================

    def progress_loop(
        self,
        total_size,
        progress,
        status_data,
        lock,
        start_time,
        stop_event
    ):

        previous_bytes = 0
        previous_time = start_time

        speed = 0.0

        while not stop_event.wait(
            self.PROGRESS_INTERVAL
        ):

            downloaded = sum(progress)

            now = time.time()

            elapsed = max(
                now - start_time,
                0.001
            )

            delta_time = max(
                now - previous_time,
                0.001
            )

            delta_bytes = (
                downloaded -
                previous_bytes
            )

            instant_speed = (
                delta_bytes /
                delta_time
            )

            # ----------------------------------------------------
            # SMOOTH SPEED
            # ----------------------------------------------------

            if speed <= 0:

                speed = instant_speed

            else:

                speed = (
                    speed * 0.70 +
                    instant_speed * 0.30
                )

            percentage = 0
            eta = 0

            if total_size > 0:

                percentage = (
                    downloaded /
                    total_size *
                    100
                )

                remaining = (
                    total_size -
                    downloaded
                )

                if speed > 0:

                    eta = (
                        remaining /
                        speed
                    )

            self.update_status(
                status_data,
                lock,

                status="downloading",
                running=True,

                downloaded=downloaded,
                total=total_size,

                percentage=round(
                    percentage,
                    2
                ),

                speed=speed,

                eta=self.format_time(
                    eta
                ),

                elapsed=self.format_time(
                    elapsed
                ),

                message=(
                    f"Downloading "
                    f"{self.movie_name}..."
                )
            )

            previous_bytes = downloaded
            previous_time = now

    # ============================================================
    # SINGLE DOWNLOAD
    # ============================================================

    def single_download(
        self,
        total_size,
        status_data,
        lock,
        start_time
    ):

        session = self.create_session()

        response = None

        downloaded = 0

        try:

            response = session.get(
                self.url,
                stream=True,
                timeout=(
                    self.CONNECT_TIMEOUT,
                    self.READ_TIMEOUT
                ),
                allow_redirects=True
            )

            response.raise_for_status()

            with open(
                self.filepath,
                "wb",
                buffering=self.FILE_BUFFER
            ) as file:

                while True:

                    if self.cancelled(
                        status_data,
                        lock
                    ):

                        return False

                    chunk = response.raw.read(
                        self.CHUNK_SIZE
                    )

                    if not chunk:
                        break

                    file.write(chunk)

                    downloaded += len(chunk)

                    # Keep the UI useful even without
                    # the parallel progress thread.
                    elapsed = max(
                        time.time() - start_time,
                        0.001
                    )

                    speed = (
                        downloaded /
                        elapsed
                    )

                    percentage = 0

                    if total_size > 0:

                        percentage = (
                            downloaded /
                            total_size *
                            100
                        )

                    eta = 0

                    if (
                        total_size > 0
                        and speed > 0
                    ):

                        eta = (
                            total_size -
                            downloaded
                        ) / speed

                    self.update_status(
                        status_data,
                        lock,

                        status="downloading",
                        running=True,

                        downloaded=downloaded,
                        total=total_size,

                        percentage=round(
                            percentage,
                            2
                        ),

                        speed=speed,

                        eta=self.format_time(
                            eta
                        ),

                        elapsed=self.format_time(
                            elapsed
                        ),

                        message=(
                            f"Downloading "
                            f"{self.movie_name}..."
                        )
                    )

            if downloaded <= 0:
                return False

            if (
                total_size > 0
                and downloaded != total_size
            ):
                return False

            return True

        except Exception as exc:

            print(
                "Download error:",
                exc
            )

            return False

        finally:

            if response:

                try:
                    response.close()
                except Exception:
                    pass

            session.close()

    # ============================================================
    # PARALLEL DOWNLOAD
    # ============================================================

    def parallel_download(
        self,
        total_size,
        status_data,
        lock,
        start_time
    ):

        ranges = self.create_ranges(
            total_size
        )

        workers = min(
            self.get_worker_count(
                total_size
            ),
            len(ranges)
        )

        print()
        print("=" * 70)
        print("              FAST DOWNLOADER")
        print("=" * 70)

        print(
            "File size :",
            self.format_size(
                total_size
            )
        )

        print(
            "Workers   :",
            workers
        )

        print(
            "Part size :",
            self.format_size(
                self.PART_SIZE
            )
        )

        print(
            "Chunk     :",
            self.format_size(
                self.CHUNK_SIZE
            )
        )

        print("=" * 70)

        # ========================================================
        # PREALLOCATE
        # ========================================================

        try:

            with open(
                self.filepath,
                "wb"
            ) as file:

                file.truncate(
                    total_size
                )

        except Exception as exc:

            print(
                "Preallocation error:",
                exc
            )

            return False

        # ========================================================
        # PROGRESS
        # ========================================================

        progress = [
            0
            for _ in ranges
        ]

        cancel_event = threading.Event()
        stop_event = threading.Event()

        file_lock = threading.Lock()

        # ========================================================
        # CANCEL WATCHER
        # ========================================================

        def watch_cancel():

            while not stop_event.wait(0.2):

                if self.cancelled(
                    status_data,
                    lock
                ):

                    cancel_event.set()

                    return

        cancel_thread = threading.Thread(
            target=watch_cancel,
            daemon=True
        )

        cancel_thread.start()

        # ========================================================
        # PROGRESS THREAD
        # ========================================================

        progress_thread = threading.Thread(
            target=self.progress_loop,
            args=(
                total_size,
                progress,
                status_data,
                lock,
                start_time,
                stop_event
            ),
            daemon=True
        )

        progress_thread.start()

        failed = False

        # ========================================================
        # ONE SESSION PER WORKER
        # ========================================================

        worker_sessions = [
            self.create_session()
            for _ in range(workers)
        ]

        try:

            with ThreadPoolExecutor(
                max_workers=workers
            ) as executor:

                futures = []

                for position, (
                    index,
                    start,
                    end
                ) in enumerate(ranges):

                    session = worker_sessions[
                        position % workers
                    ]

                    future = executor.submit(
                        self.download_range,
                        session,
                        index,
                        start,
                        end,
                        progress,
                        cancel_event,
                        file_lock
                    )

                    futures.append(
                        future
                    )

                # ------------------------------------------------
                # WAIT FOR ALL WORKERS
                # ------------------------------------------------

                for future in as_completed(
                    futures
                ):

                    try:

                        result = future.result()

                        if not result:

                            failed = True

                            cancel_event.set()

                    except Exception as exc:

                        print(
                            "Worker error:",
                            exc
                        )

                        failed = True
                        cancel_event.set()

        finally:

            stop_event.set()
            cancel_event.set()

            # Close worker sessions.
            for session in worker_sessions:

                try:
                    session.close()
                except Exception:
                    pass

            progress_thread.join(
                timeout=2
            )

            cancel_thread.join(
                timeout=2
            )

        # ========================================================
        # CANCELLED
        # ========================================================

        if self.cancelled(
            status_data,
            lock
        ):

            try:

                if os.path.exists(
                    self.filepath
                ):

                    os.remove(
                        self.filepath
                    )

            except Exception:
                pass

            return False

        # ========================================================
        # FAILED
        # ========================================================

        if failed:

            try:

                if os.path.exists(
                    self.filepath
                ):

                    os.remove(
                        self.filepath
                    )

            except Exception:
                pass

            return False

        # ========================================================
        # VERIFY
        # ========================================================

        downloaded = sum(progress)

        if downloaded != total_size:

            print(
                "Verification failed"
            )

            print(
                "Expected:",
                self.format_size(
                    total_size
                )
            )

            print(
                "Received:",
                self.format_size(
                    downloaded
                )
            )

            return False

        # ========================================================
        # FILE SIZE
        # ========================================================

        try:

            final_size = os.path.getsize(
                self.filepath
            )

        except Exception:

            return False

        if final_size != total_size:

            return False

        # ========================================================
        # FINAL SPEED
        # ========================================================

        elapsed = max(
            time.time() -
            start_time,
            0.001
        )

        average_speed = (
            final_size /
            elapsed
        )

        self.update_status(
            status_data,
            lock,

            downloaded=final_size,
            total=total_size,

            percentage=100,

            speed=average_speed,

            eta="00:00:00",

            elapsed=self.format_time(
                elapsed
            )
        )

        return True

    # ============================================================
    # MAIN DOWNLOAD
    # ============================================================

    def download(
        self,
        status_data,
        lock
    ):

        if not self.url:

            self.error(
                status_data,
                lock,
                "Final download link not found"
            )

            return

        start_time = time.time()

        # ========================================================
        # INITIAL STATUS
        # ========================================================

        self.update_status(
            status_data,
            lock,

            status="connecting",
            running=True,
            completed=False,
            cancelled=False,

            cancel_requested=False,

            movie_name=self.movie_name,

            percentage=0,
            downloaded=0,
            total=0,

            speed=0,

            eta="00:00:00",

            elapsed="00:00:00",

            filename=self.filepath,

            error=None,

            message=(
                f"Connecting to "
                f"{self.movie_name}..."
            )
        )

        # ========================================================
        # SERVER TEST
        # ========================================================

        try:

            (
                total_size,
                range_supported,
                final_url
            ) = self.get_server_info()

        except Exception as exc:

            self.error(
                status_data,
                lock,
                f"Server check failed: {exc}"
            )

            return

        print()
        print(
            "Final URL:",
            final_url
        )

        print(
            "File size:",
            self.format_size(
                total_size
            )
        )

        print(
            "Range:",
            range_supported
        )

        # ========================================================
        # DOWNLOAD
        # ========================================================

        if (
            total_size > 0
            and range_supported
        ):

            success = self.parallel_download(
                total_size,
                status_data,
                lock,
                start_time
            )

        else:

            success = self.single_download(
                total_size,
                status_data,
                lock,
                start_time
            )

        # ========================================================
        # CANCELLED
        # ========================================================

        if self.cancelled(
            status_data,
            lock
        ):

            try:

                if os.path.exists(
                    self.filepath
                ):

                    os.remove(
                        self.filepath
                    )

            except Exception:
                pass

            elapsed = (
                time.time() -
                start_time
            )

            self.update_status(
                status_data,
                lock,

                status="cancelled",
                running=False,
                completed=False,
                cancelled=True,

                cancel_requested=True,

                percentage=0,
                downloaded=0,

                speed=0,

                eta="00:00:00",

                elapsed=self.format_time(
                    elapsed
                ),

                message=(
                    f"{self.movie_name} "
                    f"download cancelled"
                )
            )

            return

        # ========================================================
        # FAILED
        # ========================================================

        if not success:

            self.error(
                status_data,
                lock,
                "Download failed or was interrupted"
            )

            return

        # ========================================================
        # FINAL FILE CHECK
        # ========================================================

        if not os.path.exists(
            self.filepath
        ):

            self.error(
                status_data,
                lock,
                "Downloaded file was not created"
            )

            return

        final_size = os.path.getsize(
            self.filepath
        )

        if final_size <= 0:

            self.error(
                status_data,
                lock,
                "Downloaded file is empty"
            )

            return

        # ========================================================
        # FINAL SPEED
        # ========================================================

        elapsed = max(
            time.time() -
            start_time,
            0.001
        )

        average_speed = (
            final_size /
            elapsed
        )

        # ========================================================
        # COMPLETED
        # ========================================================

        self.update_status(
            status_data,
            lock,

            status="completed",

            running=False,
            completed=True,
            cancelled=False,

            cancel_requested=False,

            movie_name=self.movie_name,

            percentage=100,

            downloaded=final_size,

            total=(
                total_size
                if total_size > 0
                else final_size
            ),

            speed=average_speed,

            eta="00:00:00",

            elapsed=self.format_time(
                elapsed
            ),

            filename=self.filepath,

            error=None,

            message=(
                f"{self.movie_name} "
                f"download completed"
            )
        )

        # ========================================================
        # CONSOLE
        # ========================================================

        print()
        print("=" * 70)
        print("                    COMPLETE")
        print("=" * 70)

        print(
            "Movie:",
            self.movie_name
        )

        print(
            "File:",
            self.filepath
        )

        print(
            "Size:",
            self.format_size(
                final_size
            )
        )

        print(
            "Average:",
            self.format_size(
                average_speed
            ),
            "/s"
        )

        print(
            "Time:",
            self.format_time(
                elapsed
            )
        )

        print("=" * 70)