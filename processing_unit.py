import logging
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from security import validate_safe_url
from requests.adapters import HTTPAdapter

from dow_process import down
from extract import ExtractBG
from logging_utils import (
    get_logger,
    log_error,
    log_event,
    log_extracted_url,
    log_http_request,
    log_http_response,
    log_redirect,
    sanitize_url_for_log,
)

logger = get_logger("infojoy.processor")

# Stage 4 URLs look like https://view.kollyview.xyz/open/file/104773.
# Only the numeric id is used. The download.moviespage.xyz/download/file/{id}
# hop is skipped. Stage 5 is movies.downloadpage.xyz/download/page/{id}.
_FILE_ID_RE = re.compile(r"/file/(\d+)(?:[/?#]|$)")
_STAGE5_PAGE_TEMPLATE = "https://movies.downloadpage.xyz/download/page/{file_id}"

# Use lxml when available (5-10x faster than stdlib html.parser)
try:
    from lxml import etree as _lxml_etree  # noqa: F401
    _BS_PARSER = "lxml"
except Exception:
    _BS_PARSER = "html.parser"

_REQUEST_TIMEOUT = (5, 10)
_thread_local = threading.local()

# Bounded shared thread pool so 100+ concurrent requests never spawn unbounded threads
_SHARED_POOL_WORKERS = max(8, int(os.getenv("INFOJOY_TMDB_WORKERS", "24") or "24"))
_SHARED_EXECUTOR = ThreadPoolExecutor(
    max_workers=_SHARED_POOL_WORKERS,
    thread_name_prefix="infojoy-io",
)

# Bounded in-memory LRU + TTL caches for instant repeat lookups on warm workers
_CACHE_LOCK = threading.Lock()
_STAGE1_CACHE = OrderedDict()
_STAGE3_CACHE = OrderedDict()
_CACHE_STATS = {
    "stage1_hits": 0,
    "stage1_misses": 0,
    "stage3_hits": 0,
    "stage3_misses": 0,
    "singleflight_deduped": 0,
    "upstream_requests": 0,
}
_CACHE_TTL = int(os.getenv("INFOJOY_CACHE_TTL", "600") or "600")  # 10 minutes
_NEGATIVE_CACHE_TTL = 60  # 1 minute for missing movies
_MAX_CACHE_ENTRIES = max(64, int(os.getenv("INFOJOY_CACHE_MAX_ENTRIES", "512") or "512"))
_MISS = object()

# Singleflight coordinator to coalesce identical concurrent upstream lookups
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_EVENTS = {}


def _make_soup(html):
    return BeautifulSoup(html, _BS_PARSER)


def _get_session():
    session = getattr(_thread_local, "scraper_session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/142.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        })
        _thread_local.scraper_session = session
    return session


def _cache_get(cache, key):
    now = time.time()
    with _CACHE_LOCK:
        entry = cache.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if now >= expires_at:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return value


def _cache_set(cache, key, value, ttl=_CACHE_TTL):
    expires_at = time.time() + ttl
    with _CACHE_LOCK:
        if key in cache:
            cache.move_to_end(key)
        cache[key] = (expires_at, value)
        while len(cache) > _MAX_CACHE_ENTRIES:
            cache.popitem(last=False)


def _record_stat(name, delta=1):
    with _CACHE_LOCK:
        _CACHE_STATS[name] = _CACHE_STATS.get(name, 0) + delta


def get_cache_stats():
    with _CACHE_LOCK:
        s1 = len(_STAGE1_CACHE)
        s3 = len(_STAGE3_CACHE)
        stats = dict(_CACHE_STATS)
    with _INFLIGHT_LOCK:
        inflight = len(_INFLIGHT_EVENTS)
    total_lookups = (
        stats["stage1_hits"] + stats["stage1_misses"]
        + stats["stage3_hits"] + stats["stage3_misses"]
    )
    total_hits = stats["stage1_hits"] + stats["stage3_hits"]
    hit_rate = round((total_hits / total_lookups) * 100.0, 2) if total_lookups else 0.0
    return {
        "stage1_entries": s1,
        "stage3_entries": s3,
        "max_entries": _MAX_CACHE_ENTRIES,
        "inflight_lookups": inflight,
        "hit_rate_pct": hit_rate,
        **stats,
    }


def get_cached_titles(query="", limit=6):
    """Return real movie titles currently cached in Stage 1 matching query."""
    needle = str(query or "").strip().lower()
    now = time.time()
    results = []
    seen = set()
    with _CACHE_LOCK:
        for key, (expires_at, value) in reversed(list(_STAGE1_CACHE.items())):
            if now >= expires_at or value is _MISS or not isinstance(value, dict):
                continue
            details = value.get("details") or {}
            title = str(details.get("Movie") or key).strip()
            norm = title.lower()
            if not title or norm in seen:
                continue
            if needle and needle not in norm and needle not in str(key).lower():
                continue
            seen.add(norm)
            results.append({
                "title": title,
                "year": value.get("year") or "",
                "poster": value.get("poster") or value.get("fallback_poster") or "",
                "source": "cache",
            })
            if len(results) >= max(1, int(limit)):
                break
    return results


def _acquire_singleflight(flight_key, wait_timeout=25.0):
    """Coordinate concurrent identical lookups so only one thread hits upstream."""
    with _INFLIGHT_LOCK:
        event = _INFLIGHT_EVENTS.get(flight_key)
        if event is None:
            event = threading.Event()
            _INFLIGHT_EVENTS[flight_key] = event
            return True, event
    event.wait(timeout=wait_timeout)
    return False, event


def _release_singleflight(flight_key, event):
    with _INFLIGHT_LOCK:
        current = _INFLIGHT_EVENTS.get(flight_key)
        if current is event:
            _INFLIGHT_EVENTS.pop(flight_key, None)
    event.set()


class _CachedLink:
    """Lightweight BS4-tag-compatible link wrapper for cache restoration."""

    def __init__(self, text, href):
        self._text = str(text or "")
        self._href = str(href or "")

    def get(self, attr, default=None):
        if attr == "href":
            return self._href
        return default

    def get_text(self, separator=" ", strip=False):
        return self._text.strip() if strip else self._text


class _CachedYear:
    def __init__(self, year):
        self.year = year


class request_generator:

    def __init__(self, movie_name, movie_quality):
        self.movie_name = str(movie_name).strip()
        self.quality = str(movie_quality).strip()

        self.base_url = "https://moviesda38.com/"

        self.link1 = None
        self.link2 = None
        self.link3 = None
        self.link4 = None
        self.f_link = None

        self.poster = None
        self.bg_poster = None
        self.fallback_poster = None

        self.details = {}
        self.links = []
        self.count = []

        self.dow_pc = None
        self._tmdb_extractor = None

        # Always initialize so stateless Vercel stage restoration never raises TypeError
        self.start_time = time.time()
        self.last_error = None

    @property
    def session(self):
        return _get_session()

    def _fetch_html(self, url):
        """Fetch an upstream HTML page with exponential backoff only on transient errors."""
        last_exc = None
        for attempt in range(3):
            try:
                _record_stat("upstream_requests")
                log_http_request(logger, "GET", url)
                t_req = time.perf_counter()
                resp = self.session.get(url, timeout=_REQUEST_TIMEOUT)
                elapsed_ms = (time.perf_counter() - t_req) * 1000.0
                for hop_idx, h_resp in enumerate(getattr(resp, "history", []) or [], start=1):
                    loc = h_resp.headers.get("Location") or getattr(h_resp, "url", "")
                    if loc:
                        log_redirect(logger, getattr(h_resp, "url", url), loc, h_resp.status_code, hop=hop_idx)
                log_http_response(
                    logger,
                    "GET",
                    url,
                    resp.status_code,
                    elapsed_ms=elapsed_ms,
                    final_url=getattr(resp, "url", None),
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    if attempt < 2:
                        retry_after = resp.headers.get("Retry-After", "").strip()
                        if retry_after.isdigit():
                            delay = min(3.0, max(0.15, float(retry_after)))
                        else:
                            delay = 0.2 * (2 ** attempt)
                        time.sleep(delay)
                        continue
                resp.raise_for_status()
                return resp.content
            except requests.HTTPError as exc:
                # Never retry permanent 4xx client errors (400, 403, 404, 410, etc.)
                status_code = exc.response.status_code if exc.response is not None else 0
                if 400 <= status_code < 500 and status_code != 429:
                    raise
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.2 * (2 ** attempt))
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.2 * (2 ** attempt))
            except requests.RequestException as exc:
                last_exc = exc
                break
        raise last_exc

    def _apply_tmdb_results(self, extractor):
        if not extractor:
            return
        poster = extractor.get_poster()
        bg_poster = extractor.get_background()
        info = extractor.get_info()

        if poster:
            self.poster = poster
        if bg_poster:
            self.bg_poster = bg_poster

        for k, v in info.items():
            if v and not self.details.get(k):
                self.details[k] = v

        if not self.poster and self.fallback_poster:
            self.poster = self.fallback_poster
        if not self.bg_poster and self.poster:
            self.bg_poster = self.poster

    def _hydrate_stage1_from_cache(self, cached):
        self.dow_pc = _CachedYear(cached["year"])
        self.link1 = cached["link1"]
        self.poster = cached["poster"]
        self.bg_poster = cached["bg_poster"]
        self.fallback_poster = cached["fallback_poster"]
        self.details = dict(cached["details"])
        self.links = [_CachedLink(q["t"], q["h"]) for q in cached["qualities"]]
        self.count = [q["t"] for q in cached["qualities"] if q["t"]]
        return bool(self.count)

    # --------------------------------------------------
    # STAGE 1
    # --------------------------------------------------

    def stage1(self):
        self.start_time = time.time()
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "STAGE 1",
            "START request_generator.stage1(movie=%r, quality=%r)",
            self.movie_name,
            self.quality or "auto",
        )

        cache_key = self.movie_name.lower().strip()
        cached = _cache_get(_STAGE1_CACHE, cache_key)
        if cached is _MISS:
            _record_stat("stage1_hits")
            log_event(logger, logging.INFO, "PIPELINE", "STAGE 1", "DONE stage1 | cache=miss_negative | status=failed")
            return False
        if cached is not None:
            _record_stat("stage1_hits")
            ok = self._hydrate_stage1_from_cache(cached)
            log_event(logger, logging.INFO, "PIPELINE", "STAGE 1", "DONE stage1 | cache=hit | status=%s | qualities=%s", "success" if ok else "failed", self.count)
            return ok

        flight_key = ("stage1", cache_key)
        is_leader, event = _acquire_singleflight(flight_key)
        if not is_leader:
            _record_stat("singleflight_deduped")
            cached = _cache_get(_STAGE1_CACHE, cache_key)
            if cached is _MISS or cached is None:
                return False
            _record_stat("stage1_hits")
            return self._hydrate_stage1_from_cache(cached)

        _record_stat("stage1_misses")

        try:
            self._tmdb_extractor = ExtractBG(self.movie_name)
            tmdb_search_future = _SHARED_EXECUTOR.submit(self._tmdb_extractor.prefetch_search)

            try:
                self.dow_pc = down(self.movie_name, self.base_url)
                self.dow_pc.start()
            except Exception as e:
                logger.warning("Discovery failed for '%s': %s", self.movie_name, e)
                tmdb_search_future.cancel()
                return False

            if not self.dow_pc.result_url:
                tmdb_search_future.cancel()
                _cache_set(_STAGE1_CACHE, cache_key, _MISS, ttl=_NEGATIVE_CACHE_TTL)
                return False

            try:
                content = self._fetch_html(self.dow_pc.result_url)
            except requests.RequestException as e:
                logger.warning("Stage 1 request failed for '%s': %s", self.movie_name, e)
                tmdb_search_future.cancel()
                return False

            soup = _make_soup(content)

            extract = soup.select_one("div.f a[href]")
            if not extract:
                extract = soup.select_one("div.folder div.left a[href]")

            if not extract:
                tmdb_search_future.cancel()
                return False

            self.link1 = extract.get("href")
            log_extracted_url(logger, "STAGE 1", "quality_page_link1", self.link1)

            for item in soup.select("ul.movie-info li"):
                key = item.select_one("strong")
                value = item.select_one("span")
                if key and value:
                    key_text = key.get_text(" ", strip=True).strip(":")
                    value_text = value.get_text(" ", strip=True)
                    self.details[key_text] = value_text

            fallback_img = (
                soup.select_one("div.movie-poster img[src]")
                or soup.select_one("div.poster img[src]")
                or soup.select_one("div.cover img[src]")
                or soup.select_one("div.left img[src]")
            )
            if fallback_img and fallback_img.get("src"):
                self.fallback_poster = urljoin(self.base_url, fallback_img["src"].strip())
            else:
                og_img = soup.select_one("meta[property='og:image'][content]")
                if og_img and og_img.get("content"):
                    self.fallback_poster = urljoin(self.base_url, og_img["content"].strip())

            def finish_tmdb():
                try:
                    tmdb_search_future.result()
                    resolved = self._tmdb_extractor.resolve(year=self.dow_pc.year)

                    if not resolved:
                        clean_title = self.details.get("Movie") or self.movie_name
                        cleaned = ExtractBG._clean_movie_name(clean_title)
                        if cleaned and cleaned.lower() != self._tmdb_extractor.movie_name.lower():
                            retry_extractor = ExtractBG(cleaned, self.dow_pc.year)
                            if retry_extractor.stage_one():
                                self._tmdb_extractor = retry_extractor

                    self._apply_tmdb_results(self._tmdb_extractor)
                except Exception as e:
                    logger.debug("TMDB resolve fallback for '%s': %s", self.movie_name, e)
                    if not self.poster and self.fallback_poster:
                        self.poster = self.fallback_poster
                    if not self.bg_poster and self.poster:
                        self.bg_poster = self.poster

            tmdb_resolve_future = _SHARED_EXECUTOR.submit(finish_tmdb)
            stage2_ok = self.stage2(self.link1)
            tmdb_resolve_future.result()

            if stage2_ok and self.count:
                qualities = []
                for link in self.links:
                    t = link.get_text(" ", strip=True)
                    h = link.get("href", "")
                    if t and h:
                        qualities.append({"t": t, "h": h})
                if qualities:
                    _cache_set(_STAGE1_CACHE, cache_key, {
                        "year": getattr(self.dow_pc, "year", None),
                        "link1": self.link1,
                        "poster": self.poster,
                        "bg_poster": self.bg_poster,
                        "fallback_poster": self.fallback_poster,
                        "details": dict(self.details),
                        "qualities": qualities,
                    })

            return stage2_ok
        finally:
            _release_singleflight(flight_key, event)
            elapsed_ms = (time.time() - self.start_time) * 1000.0
            log_event(
                logger,
                logging.INFO,
                "PIPELINE",
                "STAGE 1",
                "DONE request_generator.stage1 | movie=%r | time=%.1fms | qualities=%d",
                self.movie_name,
                elapsed_ms,
                len(self.count),
            )

    # --------------------------------------------------
    # STAGE 2
    # --------------------------------------------------

    def stage2(self, link1):
        if not link1:
            return False

        url = link1 if link1.startswith("http") else self.base_url + link1.lstrip("/")
        log_event(logger, logging.INFO, "PIPELINE", "STAGE 2", "Extracting movie quality links | url=%s", sanitize_url_for_log(url))

        try:
            content = self._fetch_html(url)
        except requests.RequestException as e:
            log_error(logger, "PIPELINE", "STAGE 2", e, message="Stage 2 request failed", url=url, level=logging.WARNING)
            return False

        soup = _make_soup(content)

        self.links = soup.select("div.f a[href]")
        if not self.links:
            self.links = soup.select("div.folder div.left a[href]")

        self.count = []
        for item in self.links:
            text = item.get_text(" ", strip=True)
            if text:
                self.count.append(text)

        log_event(logger, logging.INFO, "PIPELINE", "STAGE 2", "DONE stage2 | qualities=%s", self.count)
        return bool(self.count)

    # --------------------------------------------------
    # SELECT QUALITY
    # --------------------------------------------------

    def continue_process(self):
        if not self.start_time:
            self.start_time = time.time()

        wanted_quality = str(self.quality).lower().strip()
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "MANAGER",
            "START continue_process(movie=%r, quality=%r)",
            self.movie_name,
            wanted_quality or "auto",
        )

        if not self.links:
            return False

        self.link2 = None
        for div in self.links:
            href = div.get("href", "")
            text = div.get_text(" ", strip=True).lower()
            if wanted_quality in text or wanted_quality in href.lower():
                self.link2 = href
                break

        if self.link2 is None:
            log_event(logger, logging.WARNING, "PIPELINE", "STAGE 2", "Requested quality %r not found in %s", wanted_quality, self.count)
            return False
        log_extracted_url(logger, "STAGE 2", "selected_quality_link2", self.link2)

        cache_key = (self.movie_name.lower().strip(), wanted_quality, self.link2)
        cached = _cache_get(_STAGE3_CACHE, cache_key)
        if cached is not None:
            _record_stat("stage3_hits")
            self.f_link = cached["f_link"]
            for k, v in cached["details"].items():
                if v:
                    self.details[k] = v
            if not self.poster and cached.get("poster"):
                self.poster = cached["poster"]
            if not self.bg_poster and cached.get("bg_poster"):
                self.bg_poster = cached["bg_poster"]
            return True

        flight_key = ("stage3", cache_key)
        is_leader, event = _acquire_singleflight(flight_key)
        if not is_leader:
            _record_stat("singleflight_deduped")
            cached = _cache_get(_STAGE3_CACHE, cache_key)
            if cached is None:
                return False
            _record_stat("stage3_hits")
            self.f_link = cached["f_link"]
            for k, v in cached["details"].items():
                if v:
                    self.details[k] = v
            if not self.poster and cached.get("poster"):
                self.poster = cached["poster"]
            if not self.bg_poster and cached.get("bg_poster"):
                self.bg_poster = cached["bg_poster"]
            return True

        _record_stat("stage3_misses")

        try:
            if not self.poster and not self.bg_poster:
                def fetch_tmdb():
                    tmdb_poster = None
                    tmdb_bg = None
                    tmdb_info = {}
                    try:
                        search_title = self.details.get("Movie") or self.movie_name
                        release_year = getattr(self.dow_pc, "year", None) if self.dow_pc else None
                        process_bg = ExtractBG(search_title, release_year)
                        if process_bg.stage_one():
                            tmdb_poster = process_bg.get_poster()
                            tmdb_bg = process_bg.get_background()
                            tmdb_info = process_bg.get_info() or {}
                    except Exception as e:
                        logger.debug("TMDB fallback error: %s", e)
                    return tmdb_poster, tmdb_bg, tmdb_info

                tmdb_future = _SHARED_EXECUTOR.submit(fetch_tmdb)
                stage3_future = _SHARED_EXECUTOR.submit(self.stage3, self.link2)
                result = stage3_future.result()
                tmdb_poster, tmdb_bg, tmdb_info = tmdb_future.result()

                if tmdb_poster:
                    self.poster = tmdb_poster
                if tmdb_bg:
                    self.bg_poster = tmdb_bg
                for k, v in tmdb_info.items():
                    if v and not self.details.get(k):
                        self.details[k] = v
                if not self.poster and self.fallback_poster:
                    self.poster = self.fallback_poster
                if not self.bg_poster and self.poster:
                    self.bg_poster = self.poster
            else:
                result = self.stage3(self.link2)

            if result and self.f_link:
                _cache_set(_STAGE3_CACHE, cache_key, {
                    "f_link": self.f_link,
                    "details": dict(self.details),
                    "poster": self.poster,
                    "bg_poster": self.bg_poster,
                })
        finally:
            _release_singleflight(flight_key, event)

        return result

    # --------------------------------------------------
    # STAGE 3
    # --------------------------------------------------

    def stage3(self, link2):
        if not link2:
            return False

        url = link2 if link2.startswith("http") else self.base_url + link2.lstrip("/")
        log_event(logger, logging.INFO, "PIPELINE", "STAGE 3", "Processing download page | url=%s", sanitize_url_for_log(url))

        try:
            content = self._fetch_html(url)
        except requests.RequestException as e:
            log_error(logger, "PIPELINE", "STAGE 3", e, message="Stage 3 request failed", url=url, level=logging.WARNING)
            return False

        soup = _make_soup(content)

        dd_link = soup.select_one("div.left a[href]") or soup.select_one("div.dlink a[href]")
        if not dd_link:
            log_event(logger, logging.WARNING, "PIPELINE", "STAGE 3", "No download link found on stage 3 page: %s", sanitize_url_for_log(url))
            return False

        self.link3 = dd_link.get("href")
        log_extracted_url(logger, "STAGE 3", "link3", self.link3)

        for item in soup.select("div.left li"):
            text = item.get_text(" ", strip=True)
            if ":" in text and "-" not in text:
                key, value = text.split(":", 1)
                self.details[key.strip()] = value.strip()

        stage5_url = self._stage5_page_from_reference(self.link3)
        if stage5_url:
            self.link4 = stage5_url
            return self.stage5(stage5_url)

        if self.link3.startswith("http"):
            return self.stage5(self.link3)

        return self.stage4(self.link3)

    def _stage5_page_from_reference(self, href: str) -> str | None:
        """Build the stage-5 page URL from a /file/{id} reference. Returns None otherwise."""
        if not href:
            return None
        absolute = href if href.startswith("http") else urljoin(self.base_url, href)
        match = _FILE_ID_RE.search(absolute)
        if not match:
            return None
        return _STAGE5_PAGE_TEMPLATE.format(file_id=match.group(1))

    # --------------------------------------------------
    # STAGE 4
    # --------------------------------------------------

    def stage4(self, link3):
        if not link3:
            return False

        url = link3 if link3.startswith("http") else self.base_url + link3.lstrip("/")
        log_event(logger, logging.INFO, "PIPELINE", "STAGE 4", "Resolving final download source | url=%s", sanitize_url_for_log(url))

        direct_page = self._stage5_page_from_reference(url)
        if direct_page:
            self.link4 = direct_page
            log_extracted_url(logger, "STAGE 4", "stage5_page_url", self.link4)
            return self.stage5(self.link4)

        try:
            content = self._fetch_html(url)
        except requests.RequestException as e:
            log_error(logger, "PIPELINE", "STAGE 4", e, message="Stage 4 request failed", url=url, level=logging.WARNING)
            return False

        soup = _make_soup(content)

        for item in soup.select("div.details"):
            strong = item.select_one("strong")
            if strong:
                key = strong.get_text(strip=True).rstrip(":")
                full_text = item.get_text(" ", strip=True)
                strong_text = strong.get_text(" ", strip=True)
                value = full_text[len(strong_text):].lstrip(" :").strip()
                if value:
                    self.details[key] = value

        dlink = soup.select_one("div.download a[href]") or soup.select_one("div.dlink a[href]")
        if not dlink:
            return False

        href = dlink.get("href") or ""
        self.link4 = self._stage5_page_from_reference(href) or href
        log_extracted_url(logger, "STAGE 4", "stage5_target_link4", self.link4)

        return self.stage5(self.link4)

    def _record_stage_error(
        self,
        stage: int,
        url: str,
        exc: Exception | None = None,
        *,
        code: str | None = None,
        message: str | None = None,
        origin: str | None = None,
    ) -> dict:
        """Classify and record a structured error without altering the target URL."""
        status_code = None
        resolved_origin = origin or "application"
        resolved_code = code or f"STAGE_{stage}_FAILED"
        resolved_msg = message or (str(exc) if exc else f"Stage {stage} failed.")

        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            status_code = exc.response.status_code
            resolved_origin = "upstream"
            if status_code == 410:
                resolved_code = "RESOURCE_EXPIRED"
                resolved_msg = f"Upstream resource expired (HTTP 410) for {url}"
            elif status_code == 404:
                resolved_code = "UPSTREAM_PAGE_NOT_FOUND"
                resolved_msg = f"Upstream page not found (HTTP 404) for {url}"
            elif status_code in (401, 403):
                resolved_code = "RESOURCE_UNAVAILABLE"
                resolved_msg = f"Upstream access denied (HTTP {status_code}) for {url}"
            else:
                resolved_code = "RESOURCE_UNAVAILABLE"
                resolved_msg = f"Upstream HTTP {status_code} for {url}"
        elif isinstance(exc, requests.Timeout):
            resolved_origin = "network"
            resolved_code = "NETWORK_TIMEOUT"
            resolved_msg = f"Stage {stage} request timed out for {url}"
        elif isinstance(exc, requests.RequestException):
            resolved_origin = "network"
            resolved_code = "RESOURCE_UNAVAILABLE"
            resolved_msg = f"Stage {stage} network error for {url}: {exc}"

        err_info = {
            "stage": stage,
            "error_code": resolved_code,
            "origin": resolved_origin,
            "status_code": status_code,
            "url": url,
            "message": resolved_msg,
        }
        self.last_error = err_info
        log_event(
            logger,
            logging.WARNING,
            "PIPELINE",
            f"STAGE {stage}",
            "Stage error [%s] (origin=%s, status=%s): %s | url=%s",
            resolved_code,
            resolved_origin,
            status_code,
            resolved_msg,
            sanitize_url_for_log(url, is_private_download=(stage >= 4)),
        )
        return err_info

    # --------------------------------------------------
    # STAGE 5
    # --------------------------------------------------

    def stage5(self, link4):
        if not link4:
            self._record_stage_error(5, "", code="MISSING_STAGE_URL", message="Stage 5 URL is empty.", origin="application")
            return False
        log_event(
            logger,
            logging.INFO,
            "PIPELINE",
            "STAGE 5",
            "Preparing downloader | stage5_url=%s",
            sanitize_url_for_log(link4, is_private_download=True),
        )

        safe_ok, safe_reason = validate_safe_url(link4, resolve_dns=False)
        if not safe_ok:
            info = self._record_stage_error(
                5,
                link4,
                code="SSRF_BLOCKED",
                message=f"Stage 5 URL blocked by security policy: {safe_reason}",
                origin="security",
            )
            logger.warning("Stage 5 blocked [%s] (%s): %s", info["error_code"], info["origin"], info["message"])
            return False

        try:
            content = self._fetch_html(link4)
        except requests.RequestException as e:
            info = self._record_stage_error(5, link4, e)
            logger.warning(
                "Stage 5 request failed [%s] (origin=%s, status=%s): %s",
                info["error_code"],
                info["origin"],
                info["status_code"],
                e,
            )
            return False

        lowered = content.decode("utf-8", errors="ignore").lower() if isinstance(content, bytes) else str(content).lower()
        if any(kw in lowered for kw in ("link expired", "resource expired", "page expired", "file has been removed")):
            info = self._record_stage_error(
                5,
                link4,
                code="RESOURCE_EXPIRED",
                message=f"Upstream page indicates resource expired for {link4}",
                origin="upstream",
            )
            logger.warning("Stage 5 expired resource [%s]: %s", info["error_code"], link4)
            return False

        soup = _make_soup(content)

        d_link2 = soup.select_one("div.dlink a[href]") or soup.select_one("div.download a[href]")
        if not d_link2:
            info = self._record_stage_error(
                5,
                link4,
                code="MISSING_STAGE_ELEMENT",
                message=f"Stage 5 download link selector not found in HTML from {link4}",
                origin="application",
            )
            logger.warning("Stage 5 parse failed [%s]: %s", info["error_code"], info["message"])
            return False

        raw_href = d_link2.get("href")
        if raw_href:
            href_ok, href_reason = validate_safe_url(raw_href, resolve_dns=False)
            if not href_ok:
                info = self._record_stage_error(
                    5,
                    raw_href,
                    code="REDIRECT_REJECTED",
                    message=f"Stage 5 extracted destination blocked: {href_reason}",
                    origin="security",
                )
                logger.warning("Stage 5 destination blocked [%s]: %s", info["error_code"], info["message"])
                return False

        self.f_link = raw_href
        self.last_error = None
        if self.f_link:
            log_extracted_url(logger, "STAGE 5", "final_download_url", self.f_link, is_private=True)
        return bool(self.f_link)


rg = request_generator
