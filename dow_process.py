import asyncio
import datetime
import re
import threading
import time
import aiohttp


# Pre-compiled patterns for fast URL discovery and HTML parsing
_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_TAGS = re.compile(r"<[^>]+>")
_RE_SPACES = re.compile(r"\s+")
_RE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_RE_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_RE_UPDATED_HINT = re.compile(r"updated", re.IGNORECASE)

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

# Short-lived TTL cache for repeated searches (url_base, slug) -> (expires_at, result_dict)
_SEARCH_CACHE_TTL = 300.0  # 5 minutes
_SEARCH_CACHE_MAX = 128
_search_cache = {}
_cache_lock = threading.Lock()


class RequestGenerator:
    MAX_CONNECTIONS = 60
    MAX_BODY_BYTES = 65536  # 64 KB is more than enough for <title> and "Last Updated"

    def __init__(self, movie_name, url):
        raw_name = str(movie_name).lower().strip()
        self.movie_name = _RE_NON_ALNUM.sub("-", raw_name).strip("-")
        self.search_name = _RE_NON_ALNUM.sub(" ", raw_name).strip()

        year_match = _RE_YEAR.search(raw_name)
        self.hint_year = int(year_match.group(1)) if year_match else None

        self.url = url

        self.result = None
        self.result_url = None
        self.result_url1 = None
        self.result_url2 = None
        self.result_url3 = None
        self.year = None
        self.results = []

    # ==================================================
    # LAST UPDATED (fast targeted slice)
    # ==================================================

    def get_last_updated(self, html):
        hint = _RE_UPDATED_HINT.search(html)
        if not hint:
            return None

        start = max(0, hint.start() - 32)
        end = min(len(html), hint.end() + 128)
        snippet = html[start:end].replace("&nbsp;", " ")
        text = _RE_SPACES.sub(" ", _RE_TAGS.sub(" ", snippet)).strip()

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
    # CHECK ONE URL
    # ==================================================

    async def check_url(self, session, url, year, semaphore, timeout):
        async with semaphore:
            try:
                async with session.get(
                    url,
                    timeout=timeout,
                    allow_redirects=True,
                ) as response:
                    if response.status != 200:
                        return None

                    raw_bytes = await response.content.read(self.MAX_BODY_BYTES)
                    html = raw_bytes.decode("utf-8", errors="ignore")

                    title_match = _RE_TITLE.search(html)
                    if not title_match:
                        return None

                    title = _RE_TAGS.sub(" ", title_match.group(1))
                    title = _RE_NON_ALNUM.sub(" ", title.lower()).strip()

                    if not self.search_name or self.search_name not in title:
                        return None

                    # Only fetch more bytes if we matched the title and didn't see "updated" yet
                    last_updated = self.get_last_updated(html)
                    if last_updated is None and not response.content.at_eof():
                        extra = await response.content.read(self.MAX_BODY_BYTES)
                        if extra:
                            last_updated = self.get_last_updated(
                                html[-256:] + extra.decode("utf-8", errors="ignore")
                            )

                    print(f"FOUND [{year}]: {url} (updated: {last_updated})")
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
    # CACHE HELPERS
    # ==================================================

    def _cache_key(self):
        return (self.url.rstrip("/"), self.movie_name)

    def _apply_sorted_results(self, sorted_results):
        self.results = list(sorted_results)
        self.result_url1 = sorted_results[0]["url"] if len(sorted_results) >= 1 else None
        self.result_url2 = sorted_results[1]["url"] if len(sorted_results) >= 2 else None
        self.result_url3 = sorted_results[2]["url"] if len(sorted_results) >= 3 else None

        selected = sorted_results[0]
        self.result_url = selected["url"]
        self.year = selected["year"]
        self.result = self.result_url
        return self.result

    def _get_cached(self):
        key = self._cache_key()
        now = time.monotonic()
        with _cache_lock:
            entry = _search_cache.get(key)
            if not entry:
                return None
            expires_at, cached_results = entry
            if now >= expires_at:
                _search_cache.pop(key, None)
                return None
            return list(cached_results)

    def _set_cached(self, sorted_results):
        key = self._cache_key()
        now = time.monotonic()
        with _cache_lock:
            if len(_search_cache) >= _SEARCH_CACHE_MAX:
                oldest_key = min(_search_cache, key=lambda k: _search_cache[k][0])
                _search_cache.pop(oldest_key, None)
            _search_cache[key] = (now + _SEARCH_CACHE_TTL, list(sorted_results))

    # ==================================================
    # SEARCH
    # ==================================================

    async def search(self):
        start_time = time.perf_counter()

        cached = self._get_cached()
        if cached:
            print(f"CACHE HIT: {self.movie_name} -> {cached[0]['url']}")
            return self._apply_sorted_results(cached)

        tails = (
            "-movie/",
            "-tamil-movie/",
            "-tamil-movie-moviesda/",
        )

        current_year = datetime.datetime.now().year
        years = list(range(current_year, 1999, -1))
        if self.hint_year and self.hint_year in years:
            years.remove(self.hint_year)
            years.insert(0, self.hint_year)

        urls = [
            (f"{self.url}{self.movie_name}-{year}{tail}", year)
            for year in years
            for tail in tails
        ]

        print(f"\nTOTAL URLS: {len(urls)}")

        # Fast-path: if the user included an explicit year, probe those 3 URLs first
        semaphore = asyncio.Semaphore(self.MAX_CONNECTIONS)
        timeout = aiohttp.ClientTimeout(total=2.5, connect=1.0, sock_read=1.5)
        connector = aiohttp.TCPConnector(
            limit=self.MAX_CONNECTIONS,
            limit_per_host=self.MAX_CONNECTIONS,
            ttl_dns_cache=600,
            enable_cleanup_closed=True,
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with aiohttp.ClientSession(connector=connector, headers=headers) as session:
            if self.hint_year and 1999 < self.hint_year <= current_year:
                priority_urls = urls[:len(tails)]
                remaining_urls = urls[len(tails):]
                priority_results = await asyncio.gather(
                    *(self.check_url(session, u, y, semaphore, timeout) for u, y in priority_urls),
                    return_exceptions=True,
                )
                self.results = [r for r in priority_results if isinstance(r, dict)]
                if not self.results:
                    rest = await asyncio.gather(
                        *(self.check_url(session, u, y, semaphore, timeout) for u, y in remaining_urls),
                        return_exceptions=True,
                    )
                    self.results = [r for r in rest if isinstance(r, dict)]
            else:
                gathered = await asyncio.gather(
                    *(self.check_url(session, u, y, semaphore, timeout) for u, y in urls),
                    return_exceptions=True,
                )
                self.results = [r for r in gathered if isinstance(r, dict)]

        elapsed = time.perf_counter() - start_time

        if not self.results:
            print(f"MOVIE NOT FOUND ({elapsed:.2f}s)")
            return None

        dated_results = [item for item in self.results if item["updated"] is not None]
        if dated_results:
            dated_results.sort(key=lambda item: item["updated"], reverse=True)
            sorted_results = dated_results
        else:
            self.results.sort(key=lambda item: item["year"], reverse=True)
            sorted_results = self.results

        self._set_cached(sorted_results)
        self._apply_sorted_results(sorted_results)

        print(f"RESULT URL : {self.result_url} (year={self.year}, search={elapsed:.2f}s)")
        return self.result

    # ==================================================
    # START
    # ==================================================

    def start(self):
        self.result = asyncio.run(self.search())
        return self.result


# ======================================================
# ALIASES
# ======================================================

down = RequestGenerator
rg = RequestGenerator


if __name__ == "__main__":
    process = RequestGenerator("Pudhupettai", "https://moviesda37.com/")
    process.start()
    print("FINAL URL :", process.result_url)
    print("YEAR      :", process.year)
