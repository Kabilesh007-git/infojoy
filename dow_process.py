import asyncio
import datetime
import re
import time

import aiohttp


# Pre-compiled patterns for fast scanning across dozens of pages
_RE_TAGS = re.compile(r"<[^>]+>")
_RE_SPACES = re.compile(r"\s+")
_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

_DATE_PATTERNS = [
    re.compile(r"last\s*updated\s*[:\-]?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})", re.IGNORECASE),
    re.compile(r"updated\s*[:\-]?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})", re.IGNORECASE),
    re.compile(r"last\s*updated\s*[:\-]?\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})", re.IGNORECASE),
    re.compile(r"last\s*updated\s*[:\-]?\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})", re.IGNORECASE),
    re.compile(r"updated\s*[:\-]?\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})", re.IGNORECASE),
    re.compile(r"updated\s*[:\-]?\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})", re.IGNORECASE),
]

_DATE_FORMATS = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%d %B %Y",
    "%d %b %Y",
    "%B %d, %Y",
    "%b %d, %Y",
)

_TAILS = (
    "-movie/",
    "-tamil-movie/",
    "-tamil-movie-moviesda/",
)

# Wait briefly after first valid hit to still catch newer editions/remakes
_GRACE_AFTER_FIRST_MATCH = 0.9
_MAX_CONNECTIONS = 60
_FIRST_READ_BYTES = 16384
_MAX_READ_BYTES = 81920


class RequestGenerator:

    def __init__(self, movie_name, url):
        raw_name = str(movie_name).lower().strip()
        self.movie_name = _RE_NON_ALNUM.sub("-", raw_name).strip("-")
        self.search_name = _RE_NON_ALNUM.sub(" ", raw_name).strip()

        self.url = url

        self.result = None
        self.result_url = None
        self.result_url1 = None
        self.result_url2 = None
        self.result_url3 = None
        self.year = None
        self.results = []

    # ==================================================
    # LAST UPDATED
    # ==================================================

    def get_last_updated(self, html):
        text = _RE_TAGS.sub(" ", html)
        text = text.replace("&nbsp;", " ")
        text = _RE_SPACES.sub(" ", text).strip()

        for pattern in _DATE_PATTERNS:
            match = pattern.search(text)
            if not match:
                continue

            date_text = match.group(1).strip()
            for date_format in _DATE_FORMATS:
                try:
                    return datetime.datetime.strptime(date_text, date_format)
                except ValueError:
                    pass

        return None

    # ==================================================
    # CHECK ONE URL (early-exit partial body read)
    # ==================================================

    async def check_url(self, session, url, year, semaphore):
        if not self.search_name:
            return None

        async with semaphore:
            try:
                timeout = aiohttp.ClientTimeout(
                    total=3.0,
                    connect=1.2,
                    sock_read=1.8,
                )

                async with session.get(
                    url,
                    timeout=timeout,
                    allow_redirects=True,
                ) as response:
                    if response.status != 200:
                        return None

                    # Read head slice first so non-matching pages bail out immediately
                    first_chunk = await response.content.read(_FIRST_READ_BYTES)
                    if not first_chunk:
                        return None

                    html = first_chunk.decode("utf-8", errors="ignore")
                    title_match = _RE_TITLE.search(html)

                    # If <title> wasn't closed yet, pull the rest up to _MAX_READ_BYTES
                    if not title_match:
                        more_chunk = await response.content.read(_MAX_READ_BYTES - len(first_chunk))
                        if more_chunk:
                            html += more_chunk.decode("utf-8", errors="ignore")
                            title_match = _RE_TITLE.search(html)

                    if not title_match:
                        return None

                    raw_title = _RE_TAGS.sub(" ", title_match.group(1))
                    norm_title = _RE_NON_ALNUM.sub(" ", raw_title.lower()).strip()

                    if self.search_name not in norm_title:
                        return None

                    # Matched! Grab remaining bytes (bounded) so "Last Updated" is included
                    last_updated = self.get_last_updated(html)
                    if last_updated is None and len(first_chunk) >= _FIRST_READ_BYTES:
                        remaining = _MAX_READ_BYTES - len(html.encode("utf-8", errors="ignore"))
                        if remaining > 0:
                            more_chunk = await response.content.read(remaining)
                            if more_chunk:
                                html += more_chunk.decode("utf-8", errors="ignore")
                                last_updated = self.get_last_updated(html)

                    print(f"FOUND [{year}]: {url}")
                    print(f"UPDATED: {last_updated}")

                    return {
                        "url": url,
                        "year": year,
                        "updated": last_updated,
                    }

            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError):
                return None
            except Exception:
                return None

    # ==================================================
    # SEARCH
    # ==================================================

    async def search(self):
        start_time = time.perf_counter()

        if not self.movie_name or not self.search_name:
            return None

        current_year = datetime.datetime.now().year
        urls = [
            (f"{self.url}{self.movie_name}-{year}{tail}", year)
            for year in range(current_year, 1999, -1)
            for tail in _TAILS
        ]

        print()
        print("TOTAL URLS:", len(urls))

        semaphore = asyncio.Semaphore(_MAX_CONNECTIONS)
        connector = aiohttp.TCPConnector(
            limit=_MAX_CONNECTIONS,
            limit_per_host=_MAX_CONNECTIONS,
            ttl_dns_cache=600,
            keepalive_timeout=30,
            enable_cleanup_closed=True,
        )

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/142.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with aiohttp.ClientSession(
            connector=connector,
            headers=headers,
        ) as session:
            tasks = {
                asyncio.create_task(self.check_url(session, url, year, semaphore))
                for url, year in urls
            }

            pending = set(tasks)
            first_match_deadline = None
            loop = asyncio.get_running_loop()

            try:
                while pending:
                    wait_timeout = None
                    if first_match_deadline is not None:
                        wait_timeout = max(0.0, first_match_deadline - loop.time())
                        if wait_timeout <= 0.0:
                            break

                    done, pending = await asyncio.wait(
                        pending,
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if not done:
                        # Grace window elapsed after first valid hit
                        break

                    for task in done:
                        try:
                            res = task.result()
                            if res:
                                self.results.append(res)
                                if first_match_deadline is None:
                                    first_match_deadline = loop.time() + _GRACE_AFTER_FIRST_MATCH
                        except (asyncio.CancelledError, Exception):
                            continue
            finally:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        if not self.results:
            print()
            print("=" * 60)
            print("MOVIE NOT FOUND")
            print("=" * 60)
            elapsed = time.perf_counter() - start_time
            print(f"SEARCH TIME: {elapsed:.2f} seconds")
            return None

        print()
        print("=" * 60)
        print("ALL MATCHING PAGES")
        print("=" * 60)

        for item in self.results:
            print("YEAR    :", item["year"])
            print("URL     :", item["url"])
            print("UPDATED :", item["updated"])
            print("-" * 60)

        dated_results = [item for item in self.results if item["updated"] is not None]
        if dated_results:
            dated_results.sort(key=lambda item: (item["updated"], item["year"]), reverse=True)
            sorted_results = dated_results
        else:
            self.results.sort(key=lambda item: item["year"], reverse=True)
            sorted_results = self.results

        if len(sorted_results) >= 1:
            self.result_url1 = sorted_results[0]["url"]
        if len(sorted_results) >= 2:
            self.result_url2 = sorted_results[1]["url"]
        if len(sorted_results) >= 3:
            self.result_url3 = sorted_results[2]["url"]

        selected = sorted_results[0]
        self.result_url = selected["url"]
        self.year = selected["year"]
        self.result = self.result_url

        print()
        print("=" * 60)
        print("FINAL RESULT")
        print("=" * 60)
        print("RESULT URL :", self.result_url)
        print("RESULT URL1:", self.result_url1)
        print("RESULT URL2:", self.result_url2)
        print("RESULT URL3:", self.result_url3)
        print("YEAR       :", self.year)
        print("UPDATED    :", selected["updated"])

        elapsed = time.perf_counter() - start_time
        print()
        print(f"SEARCH TIME: {elapsed:.2f} seconds")

        return self.result

    # ==================================================
    # START
    # ==================================================

    def start(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.result = asyncio.run(self.search())
            return self.result

        # Fallback if called inside an already-running event loop
        loop = asyncio.new_event_loop()
        try:
            self.result = loop.run_until_complete(self.search())
        finally:
            loop.close()
        return self.result


down = RequestGenerator
rg = RequestGenerator


if __name__ == "__main__":
    process = RequestGenerator("Pudhupettai", "https://moviesda37.com/")
    process.start()
    print()
    print("=" * 60)
    print("FINAL URL :", process.result_url)
    print("URL 1     :", process.result_url1)
    print("URL 2     :", process.result_url2)
    print("URL 3     :", process.result_url3)
    print("YEAR      :", process.year)
