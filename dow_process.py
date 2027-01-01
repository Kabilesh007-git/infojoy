import asyncio
import atexit
import datetime
import logging
import os
import re
import threading
import time

import aiohttp

from logging_utils import get_logger, log_error, log_event, log_extracted_url, log_http_request, log_http_response, sanitize_url_for_log

logger = get_logger("infojoy.discovery")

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
_GRACE_AFTER_FIRST_MATCH = 0.85
_MAX_CONNECTIONS = max(4, min(32, int(os.getenv("INFOJOY_SEARCH_CONCURRENCY", "12") or "12")))
_MAX_UPSTREAM_CONNS = max(32, int(os.getenv("INFOJOY_MAX_UPSTREAM_CONNS", "128") or "128"))
_MAX_CONCURRENT_SEARCHES = max(2, int(os.getenv("INFOJOY_MAX_CONCURRENT_SEARCHES", "24") or "24"))
_SEARCH_GATE_TIMEOUT = float(os.getenv("INFOJOY_SEARCH_GATE_TIMEOUT", "15") or "15")
_GLOBAL_SEARCH_GATE = threading.BoundedSemaphore(_MAX_CONCURRENT_SEARCHES)
_FIRST_READ_BYTES = 16384
_MAX_READ_BYTES = 81920

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/142.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class _SharedAsyncRunner:
    """PID-safe persistent asyncio loop + pooled aiohttp session for high concurrency."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pid = None
        self._loop = None
        self._thread = None
        self._session = None

    def _ensure_started(self):
        pid = os.getpid()
        with self._lock:
            if (
                self._loop is not None
                and self._pid == pid
                and self._thread is not None
                and self._thread.is_alive()
                and not self._loop.is_closed()
            ):
                return self._loop

            ready = threading.Event()
            loop = asyncio.new_event_loop()

            def _run_loop():
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_run_loop, name="infojoy-async-discovery", daemon=True)
            thread.start()
            ready.wait(timeout=5.0)

            self._pid = pid
            self._loop = loop
            self._thread = thread
            self._session = None
            return self._loop

    async def _get_session(self):
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=_MAX_UPSTREAM_CONNS,
                limit_per_host=min(64, _MAX_UPSTREAM_CONNS),
                ttl_dns_cache=600,
                keepalive_timeout=30,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers=_DEFAULT_HEADERS,
            )
        return self._session

    def run(self, coro_factory, timeout=30.0):
        loop = self._ensure_started()

        async def _wrapper():
            session = await self._get_session()
            return await coro_factory(session)

        future = asyncio.run_coroutine_threadsafe(_wrapper(), loop)
        return future.result(timeout=timeout)

    def close(self):
        with self._lock:
            loop = self._loop
            session = self._session
            self._loop = None
            self._session = None
        if loop and not loop.is_closed():
            try:
                if session and not session.closed:
                    fut = asyncio.run_coroutine_threadsafe(session.close(), loop)
                    fut.result(timeout=2.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass


_ASYNC_RUNNER = _SharedAsyncRunner()
atexit.register(_ASYNC_RUNNER.close)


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

    async def check_url(self, session, url, year, semaphore):
        if not self.search_name:
            return None

        async with semaphore:
            try:
                timeout = aiohttp.ClientTimeout(
                    total=10.0,
                    sock_connect=1.8,
                    sock_read=2.0,
                )

                log_http_request(logger, "GET", url, module_tag="DISCOVERY", stage_tag="REQUEST_GEN", level=logging.DEBUG)
                async with session.get(
                    url,
                    timeout=timeout,
                    allow_redirects=True,
                ) as response:
                    log_http_response(
                        logger,
                        "GET",
                        url,
                        response.status,
                        final_url=str(response.url) if getattr(response, "url", None) else None,
                        module_tag="DISCOVERY",
                        stage_tag="REQUEST_GEN",
                        level=logging.DEBUG,
                    )
                    if response.status != 200:
                        return None

                    first_chunk = await response.content.read(_FIRST_READ_BYTES)
                    if not first_chunk:
                        return None

                    html = first_chunk.decode("utf-8", errors="ignore")
                    title_match = _RE_TITLE.search(html)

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

                    last_updated = self.get_last_updated(html)
                    if last_updated is None and len(first_chunk) >= _FIRST_READ_BYTES:
                        remaining = _MAX_READ_BYTES - len(html.encode("utf-8", errors="ignore"))
                        if remaining > 0:
                            more_chunk = await response.content.read(remaining)
                            if more_chunk:
                                html += more_chunk.decode("utf-8", errors="ignore")
                                last_updated = self.get_last_updated(html)

                    return {
                        "url": url,
                        "year": year,
                        "updated": last_updated,
                    }

            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                log_event(
                    logger,
                    logging.DEBUG,
                    "DISCOVERY",
                    "REQUEST_GEN",
                    "Candidate check failed (%s) for %s: %s",
                    type(exc).__name__,
                    sanitize_url_for_log(url),
                    exc,
                )
                return None
            except Exception as exc:
                log_error(logger, "DISCOVERY", "REQUEST_GEN", exc, message="Unexpected error checking candidate URL", url=url, level=logging.DEBUG)
                return None

    async def _run_search_with_session(self, session):
        start_time = time.perf_counter()

        if not self.movie_name or not self.search_name:
            return None

        current_year = datetime.datetime.now().year
        urls = [
            (f"{self.url}{self.movie_name}-{year}{tail}", year)
            for year in range(current_year, 1999, -1)
            for tail in _TAILS
        ]

        semaphore = asyncio.Semaphore(_MAX_CONNECTIONS)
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
            elapsed = time.perf_counter() - start_time
            log_event(
                logger,
                logging.INFO,
                "DISCOVERY",
                "REQUEST_GEN",
                "Discovery miss | movie=%s | candidates=%d | time=%.2fs",
                self.movie_name,
                len(urls),
                elapsed,
            )
            return None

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

        elapsed = time.perf_counter() - start_time
        log_extracted_url(logger, "REQUEST_GEN", "source_url", self.result_url, module_tag="DISCOVERY")
        log_event(
            logger,
            logging.INFO,
            "DISCOVERY",
            "REQUEST_GEN",
            "Discovery hit | movie=%s | year=%s | matches=%d | time=%.2fs",
            self.movie_name,
            self.year or "Unknown",
            len(sorted_results),
            elapsed,
        )
        return self.result

    async def search(self, session=None):
        if session is not None:
            return await self._run_search_with_session(session)

        connector = aiohttp.TCPConnector(
            limit=_MAX_CONNECTIONS,
            limit_per_host=_MAX_CONNECTIONS,
            ttl_dns_cache=600,
            keepalive_timeout=30,
            enable_cleanup_closed=True,
        )
        async with aiohttp.ClientSession(connector=connector, headers=_DEFAULT_HEADERS) as temp_session:
            return await self._run_search_with_session(temp_session)

    def start(self):
        log_event(
            logger,
            logging.INFO,
            "DISCOVERY",
            "REQUEST_GEN",
            "START RequestGenerator.start(movie=%r, base_url=%s)",
            self.movie_name,
            sanitize_url_for_log(self.url),
        )
        t0 = time.perf_counter()
        acquired = _GLOBAL_SEARCH_GATE.acquire(timeout=_SEARCH_GATE_TIMEOUT)
        if not acquired:
            log_event(logger, logging.WARNING, "DISCOVERY", "REQUEST_GEN", "Discovery concurrency limit reached for '%s'", self.movie_name)
            self.result = None
            return None

        try:
            self.result = _ASYNC_RUNNER.run(
                lambda sess: self._run_search_with_session(sess),
                timeout=30.0,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            log_event(
                logger,
                logging.INFO,
                "DISCOVERY",
                "REQUEST_GEN",
                "DONE RequestGenerator.start | status=%s | time=%.1fms",
                "found" if self.result else "not_found",
                elapsed_ms,
            )
            return self.result
        except Exception as exc:
            log_error(logger, "DISCOVERY", "REQUEST_GEN", exc, message=f"Discovery runner error for '{self.movie_name}'", url=self.url, level=logging.WARNING)
            self.result = None
            return None
        finally:
            _GLOBAL_SEARCH_GATE.release()


down = RequestGenerator
rg = RequestGenerator
