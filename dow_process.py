import asyncio
import aiohttp
import datetime
import time
import re


class RequestGenerator:

    # ============================================================
    # SETTINGS
    # ============================================================

    CONCURRENCY = 48

    CONNECT_TIMEOUT = 1.5
    TOTAL_TIMEOUT = 3.0

    # Stop after this many matching pages
    TARGET_RESULTS = 3

    # ============================================================
    # DATE PATTERNS
    # ============================================================

    DATE_PATTERNS = [
        re.compile(
            r"last\s*updated\s*[:\-]?\s*"
            r"(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
            re.I
        ),

        re.compile(
            r"last\s*updated\s*[:\-]?\s*"
            r"(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
            re.I
        ),

        re.compile(
            r"last\s*updated\s*[:\-]?\s*"
            r"([A-Za-z]+\s+\d{1,2},\s*\d{4})",
            re.I
        ),

        re.compile(
            r"updated\s*[:\-]?\s*"
            r"(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
            re.I
        ),

        re.compile(
            r"updated\s*[:\-]?\s*"
            r"(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
            re.I
        ),
    ]

    DATE_FORMATS = (
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d-%m-%y",
        "%d/%m/%y",
        "%d %B %Y",
        "%d %b %Y",
        "%B %d, %Y",
        "%b %d, %Y",
    )

    # ============================================================
    # INIT
    # ============================================================

    def __init__(self, movie_name, url):

        self.movie_name = (
            str(movie_name)
            .lower()
            .strip()
            .replace(" ", "-")
        )

        self.search_name = (
            str(movie_name)
            .lower()
            .strip()
        )

        self.url = str(url).strip()

        self.result = None

        self.result_url = None
        self.result_url1 = None
        self.result_url2 = None
        self.result_url3 = None

        self.year = None

        self.results = []

    # ============================================================
    # DATE
    # ============================================================

    @classmethod
    def get_last_updated(cls, html):

        for pattern in cls.DATE_PATTERNS:

            match = pattern.search(html)

            if not match:
                continue

            date_text = match.group(1)

            for fmt in cls.DATE_FORMATS:

                try:

                    return datetime.datetime.strptime(
                        date_text,
                        fmt
                    )

                except ValueError:
                    continue

        return None

    # ============================================================
    # LIGHTWEIGHT TITLE EXTRACTION
    # ============================================================

    @staticmethod
    def get_title(html):

        start = html.lower().find("<title")

        if start == -1:
            return ""

        start = html.find(">", start)

        if start == -1:
            return ""

        end = html.lower().find(
            "</title>",
            start
        )

        if end == -1:
            return ""

        title = html[start + 1:end]

        # Remove HTML tags if present
        title = re.sub(
            r"<[^>]+>",
            "",
            title
        )

        # Decode common HTML entities
        title = (
            title
            .replace("&amp;", "&")
            .replace("&quot;", '"')
            .replace("&#39;", "'")
            .replace("&nbsp;", " ")
        )

        return title.strip().lower()

    # ============================================================
    # CHECK URL
    # ============================================================

    async def check_url(
        self,
        session,
        url,
        year,
        semaphore,
        timeout
    ):

        async with semaphore:

            try:

                async with session.get(
                    url,
                    timeout=timeout,
                    allow_redirects=True
                ) as response:

                    if response.status != 200:
                        return None

                    # Read HTML once
                    html = await response.text(
                        encoding="utf-8",
                        errors="ignore"
                    )

                    # ------------------------------------------------
                    # TITLE
                    # ------------------------------------------------

                    title = self.get_title(html)

                    if not title:
                        return None

                    if self.search_name not in title:
                        return None

                    # ------------------------------------------------
                    # DATE
                    # ------------------------------------------------

                    updated = self.get_last_updated(
                        html
                    )

                    return {
                        "url": str(response.url),
                        "year": year,
                        "updated": updated
                    }

            except asyncio.CancelledError:
                raise

            except (
                asyncio.TimeoutError,
                aiohttp.ClientError,
                UnicodeError
            ):
                return None

            except Exception:
                return None

    # ============================================================
    # GENERATE URLS
    # ============================================================

    def generate_urls(self):

        # Replace these patterns with URL patterns
        # belonging to your own/authorized website.

        tails = (
            "-movie/",
            "-tamil-movie/",
            "-movie-page/",
        )

        current_year = datetime.datetime.now().year

        for year in range(
            current_year,
            1999,
            -1
        ):

            for tail in tails:

                yield (
                    f"{self.url}"
                    f"{self.movie_name}-"
                    f"{year}"
                    f"{tail}",
                    year
                )

    # ============================================================
    # SEARCH
    # ============================================================

    async def search(self):

        start_time = time.perf_counter()

        self.results.clear()

        # ------------------------------------------------------------
        # CREATE URL LIST
        # ------------------------------------------------------------

        urls = list(
            self.generate_urls()
        )

        # ------------------------------------------------------------
        # CONNECTION SETTINGS
        # ------------------------------------------------------------

        connector = aiohttp.TCPConnector(
            limit=self.CONCURRENCY,
            limit_per_host=self.CONCURRENCY,
            force_close=False,
            use_dns_cache=True,
            ttl_dns_cache=600,
            keepalive_timeout=30
        )

        headers = {
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/142.0.0.0 "
                "Safari/537.36"
            ),

            "Accept": (
                "text/html,"
                "application/xhtml+xml,"
                "application/xml;q=0.9,"
                "*/*;q=0.8"
            ),

            "Accept-Encoding": (
                "gzip, deflate, br"
            ),

            "Connection": "keep-alive",

            "Cache-Control": "no-cache",
        }

        semaphore = asyncio.Semaphore(
            self.CONCURRENCY
        )

        timeout = aiohttp.ClientTimeout(
            total=self.TOTAL_TIMEOUT,
            connect=self.CONNECT_TIMEOUT,
            sock_connect=self.CONNECT_TIMEOUT,
            sock_read=self.TOTAL_TIMEOUT
        )

        # ------------------------------------------------------------
        # SESSION
        # ------------------------------------------------------------

        async with aiohttp.ClientSession(
            connector=connector,
            headers=headers,
            timeout=timeout,
            auto_decompress=True
        ) as session:

            # --------------------------------------------------------
            # CREATE TASKS
            # --------------------------------------------------------

            tasks = [
                asyncio.create_task(
                    self.check_url(
                        session,
                        url,
                        year,
                        semaphore,
                        timeout
                    )
                )
                for url, year in urls
            ]

            try:

                # ----------------------------------------------------
                # PROCESS AS SOON AS A REQUEST FINISHES
                # ----------------------------------------------------

                for future in asyncio.as_completed(
                    tasks
                ):

                    try:

                        result = await future

                    except asyncio.CancelledError:
                        raise

                    except Exception:
                        continue

                    if result is None:
                        continue

                    self.results.append(
                        result
                    )

                    # ------------------------------------------------
                    # EARLY STOP
                    # ------------------------------------------------

                    if (
                        self.TARGET_RESULTS > 0
                        and
                        len(self.results)
                        >= self.TARGET_RESULTS
                    ):
                        break

            finally:

                # ----------------------------------------------------
                # CANCEL REMAINING REQUESTS
                # ----------------------------------------------------

                for task in tasks:

                    if not task.done():
                        task.cancel()

                await asyncio.gather(
                    *tasks,
                    return_exceptions=True
                )

        # ============================================================
        # NO RESULT
        # ============================================================

        if not self.results:

            elapsed = (
                time.perf_counter()
                - start_time
            )

            print(
                f"{elapsed:.2f}"
            )

            return None

        # ============================================================
        # SORT RESULTS
        # ============================================================

        valid_dates = [
            item
            for item in self.results
            if item["updated"] is not None
        ]

        if valid_dates:

            valid_dates.sort(
                key=lambda item: item["updated"],
                reverse=True
            )

            sorted_results = valid_dates

        else:

            sorted_results = sorted(
                self.results,
                key=lambda item: item["year"],
                reverse=True
            )

        # ============================================================
        # BEST RESULT
        # ============================================================

        selected = sorted_results[0]

        # ============================================================
        # STORE RESULTS
        # ============================================================

        self.result_url1 = (
            sorted_results[0]["url"]
            if len(sorted_results) >= 1
            else None
        )

        self.result_url2 = (
            sorted_results[1]["url"]
            if len(sorted_results) >= 2
            else None
        )

        self.result_url3 = (
            sorted_results[2]["url"]
            if len(sorted_results) >= 3
            else None
        )

        self.result_url = selected["url"]

        self.year = selected["year"]

        self.result = self.result_url

        # ============================================================
        # ONLY PRINT TIME
        # ============================================================

        elapsed = (
            time.perf_counter()
            - start_time
        )

        print(
            f"{elapsed:.2f}"
        )

        return self.result

    # ============================================================
    # START
    # ============================================================

    def start(self):

        self.result = asyncio.run(
            self.search()
        )

        return self.result


# ================================================================
# ALIASES
# ================================================================

down = RequestGenerator
rg = RequestGenerator