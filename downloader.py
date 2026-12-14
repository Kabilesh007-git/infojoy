import os
import time
import requests

from urllib.parse import urlparse


class MovieDownloader:

    def __init__(self, movie_data):

        self.data = movie_data

        # =====================================================
        # FINAL DOWNLOAD URL
        # =====================================================

        self.url = getattr(
            movie_data,
            "f_link",
            None
        )

        if self.url:
            self.url = str(self.url).strip()

        # =====================================================
        # MOVIE NAME
        # =====================================================

        self.movie_name = str(
            getattr(
                movie_data,
                "movie_name",
                "movie"
            )
        ).strip()

        if not self.movie_name:
            self.movie_name = "movie"

        # =====================================================
        # DETECT VERCEL
        # =====================================================

        self.is_vercel = (
            os.getenv("VERCEL") == "1"
            or os.getenv("VERCEL_ENV") is not None
        )

        # =====================================================
        # DOWNLOAD FOLDER
        # =====================================================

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

        # =====================================================
        # SAFE FILE NAME
        # =====================================================

        filename = self.movie_name

        invalid_chars = '<>:"/\\|?*'

        for char in invalid_chars:
            filename = filename.replace(
                char,
                "_"
            )

        filename = filename.strip()

        if not filename:
            filename = "movie"

        # =====================================================
        # FILE PATH
        # =====================================================

        self.filepath = os.path.join(
            self.folder,
            filename + ".mp4"
        )

    # =========================================================
    # FORMAT TIME
    # =========================================================

    def format_time(self, seconds):

        try:
            seconds = max(0, int(seconds))
        except (TypeError, ValueError):
            seconds = 0

        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        seconds = seconds % 60

        if hours:
            return (
                f"{hours:02d}:"
                f"{minutes:02d}:"
                f"{seconds:02d}"
            )

        return f"{minutes:02d}:{seconds:02d}"

    # =========================================================
    # CREATE HEADERS
    # =========================================================

    def get_headers(self):

        return {
            "User-Agent": "INFOJOY Authorized File Downloader",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive"
        }

    # =========================================================
    # VALIDATE URL
    # =========================================================

    def validate_url(self):

        if not self.url:
            raise ValueError("Download URL is missing")

        parsed = urlparse(self.url)

        if parsed.scheme != "https" and parsed.scheme != "http":
            raise ValueError("Invalid URL scheme")

        allowed_hosts = {
            host.strip().lower()
            for host in os.getenv(
                "INFOJOY_ALLOWED_DOWNLOAD_HOSTS",
                "localhost,127.0.0.1"
            ).split(",")
            if host.strip()
        }

        hostname = (parsed.hostname or "").lower()

        if hostname not in allowed_hosts:
            raise ValueError(
                "Download host is not in the authorized server list"
            )

    # =========================================================
    # UPDATE STATUS
    # =========================================================

    def update_status(
        self,
        status,
        status_data,
        lock,
        **values
    ):

        with lock:
            status_data.update(values)
            status.update(values)

    # =========================================================
    # SET ERROR
    # =========================================================

    def set_error(
        self,
        status_data,
        lock,
        message,
        status=None
    ):

        values = {
            "status": "error",
            "running": False,
            "completed": False,
            "cancelled": False,
            "cancel_requested": False,
            "error": message,
            "message": message
        }

        if status is not None:
            self.update_status(
                status,
                status_data,
                lock,
                **values
            )
        else:
            with lock:
                status_data.update(values)

    # =========================================================
    # DOWNLOAD
    # =========================================================

    def download(
        self,
        status,
        status_data,
        lock
    ):

        response = None

        downloaded = 0
        total_size = 0

        start_time = time.time()

        # =====================================================
        # CHECK URL
        # =====================================================

        try:
            self.validate_url()

        except ValueError as e:

            self.set_error(
                status_data,
                lock,
                str(e),
                status
            )

            raise

        # =====================================================
        # INITIAL STATUS
        # =====================================================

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

            percentage=0,
            downloaded=0,
            total=0,
            speed=0,

            eta="00:00",
            elapsed="00:00",

            filename=self.filepath,

            error=None,

            message=f"Connecting to {self.movie_name}..."
        )

        print()
        print("=" * 60)
        print("DOWNLOAD START")
        print("=" * 60)

        print("Movie:", self.movie_name)
        print("File:", self.filepath)
        print("Environment:", "Vercel" if self.is_vercel else "Local")

        print("=" * 60)

        # =====================================================
        # CONNECT
        # =====================================================

        try:

            response = requests.get(
                self.url,
                headers=self.get_headers(),
                stream=True,
                timeout=(20, 120),
                allow_redirects=False
            )

            print("HTTP STATUS:", response.status_code)

            if response.is_redirect:
                raise ValueError(
                    "Redirect received. The destination must be "
                    "separately verified and authorized."
                )

            response.raise_for_status()

            content_type = response.headers.get(
                "Content-Type",
                ""
            ).lower()

            if "text/html" in content_type:
                raise ValueError(
                    "The server returned an HTML page instead of a file."
                )

            content_length = response.headers.get(
                "Content-Length"
            )

            if content_length:
                try:
                    total_size = int(content_length)
                except (TypeError, ValueError):
                    total_size = 0

            total_mb = total_size / (1024 * 1024)

            print("TOTAL SIZE:", total_size, "bytes")
            print("TOTAL MB:", round(total_mb, 2))

            # =================================================
            # START STATUS
            # =================================================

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

            # =================================================
            # DOWNLOAD
            # =================================================

            chunk_size = 1024 * 1024

            with open(self.filepath, "wb") as file:

                for chunk in response.iter_content(
                    chunk_size=chunk_size
                ):

                    if not chunk:
                        continue

                    # =========================================
                    # CHECK CANCELLATION
                    # =========================================

                    with lock:
                        cancel_requested = bool(
                            status_data.get(
                                "cancel_requested",
                                False
                            )
                        )

                    if cancel_requested:
                        break

                    # =========================================
                    # WRITE FILE
                    # =========================================

                    file.write(chunk)
                    downloaded += len(chunk)

                    # =========================================
                    # TIME
                    # =========================================

                    elapsed = max(
                        time.time() - start_time,
                        0.001
                    )

                    # =========================================
                    # SPEED
                    # =========================================

                    speed_bytes = downloaded / elapsed

                    speed_mb = (
                        speed_bytes / (1024 * 1024)
                    )

                    downloaded_mb = (
                        downloaded / (1024 * 1024)
                    )

                    # =========================================
                    # PERCENTAGE
                    # =========================================

                    if total_size > 0:

                        percentage = min(
                            (downloaded / total_size) * 100,
                            100
                        )

                    else:
                        percentage = 0

                    # =========================================
                    # ETA
                    # =========================================

                    if total_size > 0 and speed_bytes > 0:

                        remaining = max(
                            total_size - downloaded,
                            0
                        )

                        eta_seconds = remaining / speed_bytes

                    else:
                        eta_seconds = 0

                    # =========================================
                    # UPDATE STATUS
                    # =========================================

                    self.update_status(
                        status,
                        status_data,
                        lock,

                        status="downloading",
                        running=True,
                        completed=False,
                        cancelled=False,

                        movie_name=self.movie_name,

                        percentage=round(percentage, 2),

                        downloaded=round(downloaded_mb, 2),

                        total=round(total_mb, 2),

                        speed=round(speed_mb, 2),

                        eta=self.format_time(eta_seconds),

                        elapsed=self.format_time(elapsed),

                        filename=self.filepath,

                        error=None,

                        message=f"Downloading {self.movie_name}..."
                    )

            # =================================================
            # CHECK CANCELLATION
            # =================================================

            with lock:
                cancelled = bool(
                    status_data.get(
                        "cancel_requested",
                        False
                    )
                )

            if cancelled:

                if os.path.exists(self.filepath):
                    os.remove(self.filepath)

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
                    eta="00:00",

                    error=None,

                    message=f"{self.movie_name} download cancelled"
                )

                return

            # =================================================
            # VERIFY DOWNLOAD
            # =================================================

            if downloaded <= 0:
                raise ValueError(
                    "Download finished with zero bytes received."
                )

            if total_size > 0 and downloaded != total_size:
                raise ValueError(
                    "Downloaded file size does not match "
                    "the server's Content-Length."
                )

            # =================================================
            # FINAL STATISTICS
            # =================================================

            duration = max(
                time.time() - start_time,
                0.001
            )

            final_mb = downloaded / (1024 * 1024)

            average_speed = (
                downloaded / duration / (1024 * 1024)
            )

            # =================================================
            # COMPLETED
            # =================================================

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

                percentage=100,

                downloaded=round(final_mb, 2),

                total=round(total_mb, 2),

                speed=round(average_speed, 2),

                eta="00:00",

                elapsed=self.format_time(duration),

                filename=self.filepath,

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

        # =====================================================
        # ERROR HANDLING
        # =====================================================

        except requests.exceptions.Timeout as e:

            error = f"Connection timed out: {e}"

            self.set_error(
                status_data,
                lock,
                error,
                status
            )

            raise

        except requests.exceptions.ConnectionError as e:

            error = f"Connection error: {e}"

            self.set_error(
                status_data,
                lock,
                error,
                status
            )

            raise

        except requests.exceptions.HTTPError as e:

            error = f"HTTP error: {e}"

            self.set_error(
                status_data,
                lock,
                error,
                status
            )

            raise

        except (requests.RequestException, OSError, ValueError) as e:

            error = str(e)

            self.set_error(
                status_data,
                lock,
                error,
                status
            )

            raise

        except Exception as e:

            error = f"Download failed: {e}"

            self.set_error(
                status_data,
                lock,
                error,
                status
            )

            raise

        finally:

            if response is not None:
                response.close()