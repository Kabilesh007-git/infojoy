import asyncio
import datetime
import re
import threading
import time
from collections import OrderedDict

import aiohttp


# ======================================================
# PRECOMPILED REGEXES
# ======================================================

_RE_TAGS = re.compile(r"<[^>]+>")
_RE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_RE_TITLE_CLOSE = re.compile(r"</title>", re.IGNORECASE)
_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_WS = re.compile(r"\s+")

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

_MAX_HTML_BYTES = 128 * 1024  # Cap body read per page (plenty for <title> + updated date)
_READ_CHUNK_BYTES = 16 * 1024
_RECENT_YEARS_WAVE = 6        # Probe newest 6 years first before scanning older years
_MATCH_GRACE_SECONDS = 0.35   # Briefly wait for newer/better hits in the same wave


# ======================================================
# THREAD-SAFE TTL CACHE (speeds up warm Vercel + local)
# ======================================================

_CACHE_TTL_SECONDS = 600  # 10 minutes
_CACHE_MAX_SIZE = 128
_SEARCH_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _cache_get(key):
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _SEARCH_CACHE.get(key)
        if not entry:
            return None
        ts, value = entry
        if now - ts > _CACHE_TTL_SECONDS:
            _SEARCH_CACHE.pop(key, None)
            return None
        _SEARCH_CACHE.move_to_end(key)
        return value


def _cache_set(key, value):
    now = time.monotonic()
    with _CACHE_LOCK:
        _SEARCH_CACHE[key] = (now, value)
        _SEARCH_CACHE.move_to_end(key)
        while len(_SEARCH_CACHE) > _CACHE_MAX_SIZE:
            _SEARCH_CACHE.popitem(last=False)


def _run_coro_sync(coro):
    """Run an async coroutine reliably whether or not a loop exists in this thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result_box = {}
    error_box = {}

    def _runner():
        try:
            result_box["value"] = asyncio.run(coro)
        except Exception as exc:
            error_box["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in error_box:
        raise error_box["error"]
    return result_box.get("value")


class RequestGenerator:

    MAX_CONNECTIONS = 30

    def __init__(self, movie_name, url):
        raw_name = str(movie_name).lower().strip()
        self.movie_name = _RE_NON_ALNUM.sub("-", raw_name).strip("-")
        self.search_name = _RE_NON_ALNUM.sub(" ", raw_name).strip()
        self.url = url if url.endswith("/") else f"{url}/"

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
        text = _RE_WS.sub(" ", text).strip()

        for pattern in _DATE_PATTERNS:
            match = pattern.search(text)
            if not match:
                continue

            date_text = match.group(1).strip()
            for date_format in _DATE_FORMATS:
                try:
                    return datetime.datetime.strptime(date_text, date_format)
                except ValueError:
                    continue

        return None

    # ==================================================
    # CHECK ONE URL (streams & aborts early if title mismatches)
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

                    chunks = []
                    total_bytes = 0
                    title_checked = False
                    title_ok = False

                    async for chunk in response.content.iter_chunked(_READ_CHUNK_BYTES):
                        if not chunk:
                            continue
                        chunks.append(chunk)
                        total_bytes += len(chunk)

                        # Early abort once </title> arrives and doesn't match the searched movie
                        if not title_checked:
                            preview = b"".join(chunks).decode("utf-8", errors="ignore")
                            if _RE_TITLE_CLOSE.search(preview):
                                title_checked = True
                                title_match = _RE_TITLE.search(preview)
                                if not title_match:
                                    return None
                                title = _RE_TAGS.sub(" ", title_match.group(1))
                                title = _RE_NON_ALNUM.sub(" ", title.lower()).strip()
                                if not self.search_name or self.search_name not in title:
                                    return None
                                title_ok = True

                        if total_bytes >= _MAX_HTML_BYTES:
                            break

                    if not chunks:
                        return None

                    html = b"".join(chunks).decode("utf-8", errors="ignore")

                    if not title_ok:
                        title_match = _RE_TITLE.search(html)
                        if not title_match:
                            return None
                        title = _RE_TAGS.sub(" ", title_match.group(1))
                        title = _RE_NON_ALNUM.sub(" ", title.lower()).strip()
                        if not self.search_name or self.search_name not in title:
                            return None

                    last_updated = self.get_last_updated(html)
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
    # RUN A WAVE OF URL CHECKS WITH GRACE-WINDOW CANCEL
    # ==================================================

    async def _run_wave(self, session, url_items, semaphore, timeout):
        if not url_items:
            return []

        pending = {
            asyncio.create_task(
                self.check_url(session, url, year, semaphore, timeout)
            )
            for url, year in url_items
        }
        found = []
        deadline = None

        try:
            while pending:
                wait_timeout = None
                if deadline is not None:
                    wait_timeout = deadline - time.monotonic()
                    if wait_timeout <= 0:
                        break

                done, pending = await asyncio.wait(
                    pending,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not done:
                    # Grace period expired after finding at least one match
                    break

                for task in done:
                    try:
                        res = task.result()
                    except (asyncio.CancelledError, Exception):
                        continue
                    if res:
                        found.append(res)
                        if deadline is None:
                            deadline = time.monotonic() + _MATCH_GRACE_SECONDS
        finally:
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        return found

    # ==================================================
    # SEARCH
    # ==================================================

    async def search(self):
        start_time = time.perf_counter()

        if not self.movie_name:
            return None

        cache_key = (self.url, self.movie_name)
        cached = _cache_get(cache_key)
        if cached is not None:
            self.results = list(cached["results"])
            self.result_url = cached["result_url"]
            self.result_url1 = cached["result_url1"]
            self.result_url2 = cached["result_url2"]
            self.result_url3 = cached["result_url3"]
            self.year = cached["year"]
            self.result = self.result_url
            print(f"SEARCH CACHE HIT: {self.movie_name} -> {self.result_url}")
            return self.result

        current_year = datetime.datetime.now().year
        recent_cutoff = max(1999, current_year - _RECENT_YEARS_WAVE)

        wave1_urls = [
            (f"{self.url}{self.movie_name}-{year}{tail}", year)
            for year in range(current_year, recent_cutoff, -1)
            for tail in _TAILS
        ]
        wave2_urls = [
            (f"{self.url}{self.movie_name}-{year}{tail}", year)
            for year in range(recent_cutoff, 1999, -1)
            for tail in _TAILS
        ]

        print(f"\nSEARCHING '{self.movie_name}' (wave1: {len(wave1_urls)}, wave2: {len(wave2_urls)})")

        semaphore = asyncio.Semaphore(self.MAX_CONNECTIONS)
        timeout = aiohttp.ClientTimeout(total=2.8, connect=1.2, sock_read=1.8)
        connector = aiohttp.TCPConnector(
            limit=self.MAX_CONNECTIONS,
            limit_per_host=self.MAX_CONNECTIONS,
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
            self.results = await self._run_wave(session, wave1_urls, semaphore, timeout)
            if not self.results:
                self.results = await self._run_wave(session, wave2_urls, semaphore, timeout)

        elapsed = time.perf_counter() - start_time

        if not self.results:
            print(f"MOVIE NOT FOUND ({elapsed:.2f}s)")
            return None

        dated_results = [item for item in self.results if item["updated"] is not None]
        if dated_results:
            dated_results.sort(key=lambda item: (item["updated"], item["year"]), reverse=True)
            sorted_results = dated_results
        else:
            self.results.sort(key=lambda item: item["year"], reverse=True)
            sorted_results = self.results

        self.result_url1 = sorted_results[0]["url"] if len(sorted_results) >= 1 else None
        self.result_url2 = sorted_results[1]["url"] if len(sorted_results) >= 2 else None
        self.result_url3 = sorted_results[2]["url"] if len(sorted_results) >= 3 else None

        selected = sorted_results[0]
        self.result_url = selected["url"]
        self.year = selected["year"]
        self.result = self.result_url

        _cache_set(cache_key, {
            "results": list(sorted_results),
            "result_url": self.result_url,
            "result_url1": self.result_url1,
            "result_url2": self.result_url2,
            "result_url3": self.result_url3,
            "year": self.year,
        })

        print(f"SELECTED [{self.year}]: {self.result_url} in {elapsed:.2f}s")
        return self.result

    # ==================================================
    # START
    # ==================================================

    def start(self):
        self.result = _run_coro_sync(self.search())
        return self.result


# ======================================================
# ALIASES
# ======================================================

down = RequestGenerator
rg = RequestGenerator


if __name__ == "__main__":
    process = RequestGenerator("Pudhupettai", "https://moviesda37.com/")
    process.start()
    print("\nFINAL URL :", process.result_url)
    print("URL 1     :", process.result_url1)
    print("URL 2     :", process.result_url2)
    print("URL 3     :", process.result_url3)
    print("YEAR      :", process.year)
