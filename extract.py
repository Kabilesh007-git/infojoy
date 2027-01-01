import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from logging_utils import get_logger, log_error, log_event, log_extracted_url, log_http_request, log_http_response

logger = get_logger("infojoy.tmdb")

# Use lxml when available (5-10x faster than stdlib html.parser)
try:
    from lxml import etree as _lxml_etree  # noqa: F401
    _BS_PARSER = "lxml"
except Exception:
    _BS_PARSER = "html.parser"


def _make_soup(html):
    return BeautifulSoup(html, _BS_PARSER)


_RE_NON_ALNUM = re.compile(r"[^a-z0-9]")
_RE_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_RE_HEADER_BG = re.compile(
    r"div\.header\.large\.first\s*\{[^}]*background-image:\s*url\(['\"]?(.*?)['\"]?\)",
    re.DOTALL,
)
_RE_ANY_BG = re.compile(r"background-image:\s*url\(['\"]?(.*?)['\"]?\)")
_RE_ISO_DUR = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?")

# Thread-local keep-alive sessions so TLS handshakes are reused across searches
_thread_local = threading.local()

# Bounded in-memory LRU + TTL cache for TMDB lookups
_CACHE_LOCK = threading.Lock()
_TMDB_SEARCH_CACHE = OrderedDict()
_TMDB_RESULT_CACHE = OrderedDict()
_CACHE_TTL = int(os.getenv("INFOJOY_TMDB_CACHE_TTL", "3600") or "3600")  # 1 hour
_NEGATIVE_CACHE_TTL = 60  # 1 minute for misses/rate-limits
_MAX_CACHE_ENTRIES = max(64, int(os.getenv("INFOJOY_CACHE_MAX_ENTRIES", "512") or "512"))
_MISS = object()


def _get_tmdb_session():
    session = getattr(_thread_local, "tmdb_session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        # Keep default python-requests User-Agent so TMDB's browser JS gate (X-Gateway-Pass) is not triggered
        session.headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        })
        _thread_local.tmdb_session = session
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


class ExtractBG:
    """Fast TMDB extractor for poster, wide backdrop, and movie metadata."""

    def __init__(self, movie_name, year=None):
        self.raw_movie_name = str(movie_name).strip()
        self.movie_name = self._clean_movie_name(self.raw_movie_name)
        self.year = str(year).strip() if year else None

        self.base_url = "https://www.themoviedb.org"

        self.movie_url = None
        self.poster = None
        self.bg_poster = None
        self.info = {}
        self._card_poster = None
        self._search_cards = None

    @property
    def session(self):
        return _get_tmdb_session()

    @staticmethod
    def _clean_movie_name(name):
        cleaned = re.sub(r"\(\d{4}\)", " ", name)
        cleaned = re.sub(r"\b(19|20)\d{2}\b", " ", cleaned)
        cleaned = re.sub(
            r"\b(moviesda|tamil|hd|1080p|720p|480p|360p|4k|webrip|hdrip|dvdrip)\b",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"[-_]+", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned or name

    @staticmethod
    def normalize(text):
        return _RE_NON_ALNUM.sub("", str(text).lower().strip())

    @staticmethod
    def _extract_year_int(text):
        match = _RE_YEAR.search(str(text or ""))
        return int(match.group(1)) if match else None

    def get_page(self, url):
        for attempt in range(2):
            try:
                log_http_request(logger, "GET", url, module_tag="METADATA", stage_tag="TMDB", level=logging.DEBUG)
                t_req = time.perf_counter()
                response = self.session.get(url, timeout=(3.5, 6.0))
                log_http_response(
                    logger,
                    "GET",
                    url,
                    response.status_code,
                    elapsed_ms=(time.perf_counter() - t_req) * 1000.0,
                    final_url=getattr(response, "url", None),
                    module_tag="METADATA",
                    stage_tag="TMDB",
                    level=logging.DEBUG,
                )
                if response.status_code == 200:
                    return response.text

                # Retry once with curl UA if TMDB gateway challenges
                if response.status_code == 403:
                    log_http_request(logger, "GET", url, module_tag="METADATA", stage_tag="TMDB_RETRY", level=logging.DEBUG)
                    retry = self.session.get(
                        url,
                        headers={"User-Agent": "curl/8.7.1", "Accept": "*/*"},
                        timeout=(3.5, 6.0),
                    )
                    log_http_response(
                        logger,
                        "GET",
                        url,
                        retry.status_code,
                        module_tag="METADATA",
                        stage_tag="TMDB_RETRY",
                        level=logging.DEBUG,
                    )
                    if retry.status_code == 200:
                        return retry.text
                    return None

                # Backoff only on transient rate-limit / 5xx errors
                if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(0.3)
                    continue

                log_event(logger, logging.DEBUG, "METADATA", "TMDB", "TMDB request failed: status=%s", response.status_code)
                return None
            except requests.RequestException as error:
                if attempt == 0:
                    time.sleep(0.25)
                    continue
                log_error(logger, "METADATA", "TMDB", error, message="TMDB connection error", url=url, level=logging.DEBUG)
                return None
        return None

    def _extract_img_url(self, img):
        if not img:
            return None

        for attr in ("srcset", "data-srcset"):
            srcset = (img.get(attr) or "").strip()
            if not srcset:
                continue
            candidates = []
            for item in srcset.split(","):
                parts = item.strip().split()
                if parts:
                    scale = parts[-1] if len(parts) >= 2 else ""
                    candidates.append((scale, parts[0]))
            for scale, url in candidates:
                if scale == "2x":
                    return urljoin(self.base_url, url)
            if candidates:
                return urljoin(self.base_url, candidates[-1][1])

        for attr in ("src", "data-src"):
            src = (img.get(attr) or "").strip()
            if src and not src.startswith("data:"):
                return urljoin(self.base_url, src)

        return None

    def _parse_card(self, card):
        link_element = card.select_one("a[href*='/movie/']") or card.find("a", href=True)
        if not link_element:
            return None

        titles = []
        h2 = card.select_one("h2")
        if h2:
            first_span = h2.select_one("span")
            if first_span:
                titles.append(first_span.get_text(strip=True))
            titles.append(h2.get_text(" ", strip=True))

        img = card.select_one("img.poster") or card.select_one("img")
        if img and img.get("alt"):
            titles.append(img.get("alt").strip())

        if link_element.get("title"):
            titles.append(link_element.get("title").strip())

        titles = [t for t in titles if t]
        date_el = card.select_one("span.release_date")
        release_date = date_el.get_text(strip=True) if date_el else ""

        card_poster = self._extract_img_url(img)
        if card_poster:
            card_poster = re.sub(
                r"/t/p/w\d+_and_h\d+_face/",
                "/t/p/w500/",
                card_poster,
            )

        overview_el = card.select_one("p")
        overview = overview_el.get_text(" ", strip=True) if overview_el else ""

        return {
            "href": link_element["href"],
            "titles": titles,
            "release_date": release_date,
            "year": self._extract_year_int(release_date),
            "poster": card_poster,
            "overview": overview,
        }

    def prefetch_search(self):
        """Fetch and parse TMDB search results (can run before year is known)."""
        cache_key = self.normalize(self.movie_name)
        cached = _cache_get(_TMDB_SEARCH_CACHE, cache_key)
        if cached is not None:
            self._search_cards = cached
            return cached

        search_query = quote(self.movie_name)
        search_url = f"{self.base_url}/search/movie?query={search_query}"

        html = self.get_page(search_url)
        if not html:
            self._search_cards = []
            return []

        soup = _make_soup(html)
        movie_results = soup.find("div", id="movie_results") or soup

        cards = movie_results.select("div.media-card-list > div[data-object-id]")
        if not cards:
            cards = movie_results.select("div.results div.card")

        self._search_cards = [
            c for c in (self._parse_card(card) for card in cards[:12]) if c
        ]
        if self._search_cards:
            _cache_set(_TMDB_SEARCH_CACHE, cache_key, self._search_cards)
        else:
            _cache_set(_TMDB_SEARCH_CACHE, cache_key, [], ttl=_NEGATIVE_CACHE_TTL)
        return self._search_cards

    def _select_card(self, parsed_cards, year=None):
        if not parsed_cards:
            return None

        expected_name = self.normalize(self.movie_name)
        expected_year = self._extract_year_int(year or self.year)

        def title_exact(item):
            return any(self.normalize(t) == expected_name for t in item["titles"])

        def title_fuzzy(item):
            if not expected_name:
                return False
            for t in item["titles"]:
                nt = self.normalize(t)
                if nt and (expected_name in nt or nt in expected_name):
                    return True
            return False

        if expected_year:
            for item in parsed_cards:
                if title_exact(item) and item["year"] == expected_year:
                    return item

            for item in parsed_cards:
                if title_exact(item) and item["year"] and abs(item["year"] - expected_year) <= 1:
                    return item

            for item in parsed_cards:
                if item["year"] == expected_year:
                    return item

            for item in parsed_cards:
                if title_fuzzy(item) and item["year"] and abs(item["year"] - expected_year) <= 1:
                    return item

        for item in parsed_cards:
            if title_exact(item) or title_fuzzy(item):
                return item

        return parsed_cards[0]

    def resolve(self, year=None):
        """Select matching card using known year and fetch images + metadata."""
        if year is not None:
            self.year = str(year).strip()

        result_key = (self.normalize(self.movie_name), str(self.year or ""))
        cached_result = _cache_get(_TMDB_RESULT_CACHE, result_key)
        if cached_result is _MISS:
            return False
        if cached_result is not None:
            self.movie_url = cached_result["movie_url"]
            self.poster = cached_result["poster"]
            self.bg_poster = cached_result["bg_poster"]
            self.info = dict(cached_result["info"])
            return bool(self.poster or self.bg_poster)

        parsed_cards = (
            self._search_cards
            if self._search_cards is not None
            else self.prefetch_search()
        )

        selected = self._select_card(parsed_cards, self.year)
        if not selected:
            log_event(logger, logging.DEBUG, "METADATA", "TMDB", "Matching movie not found on TMDB: %s", self.movie_name)
            return False

        self.movie_url = urljoin(self.base_url, selected["href"])
        log_extracted_url(logger, "TMDB", "tmdb_movie_url", self.movie_url, module_tag="METADATA")
        self._card_poster = selected["poster"]
        if selected.get("overview"):
            self.info["Overview"] = selected["overview"]
        if selected.get("release_date"):
            self.info["Release Date"] = selected["release_date"]

        self.extract_images()

        if not self.poster and self._card_poster:
            self.poster = self._card_poster

        ok = bool(self.poster or self.bg_poster)
        log_event(
            logger,
            logging.INFO,
            "METADATA",
            "MOVIE_META",
            "TMDB resolve | movie=%r | year=%s | found=%s | poster=%s | backdrop=%s",
            self.movie_name,
            self.year or "Unknown",
            ok,
            bool(self.poster),
            bool(self.bg_poster),
        )
        if ok:
            _cache_set(_TMDB_RESULT_CACHE, result_key, {
                "movie_url": self.movie_url,
                "poster": self.poster,
                "bg_poster": self.bg_poster,
                "info": dict(self.info),
            })
        else:
            _cache_set(_TMDB_RESULT_CACHE, result_key, _MISS, ttl=_NEGATIVE_CACHE_TTL)
        return ok

    def stage_one(self):
        self.prefetch_search()
        return self.resolve(self.year)

    def extract_images(self):
        html = self.get_page(self.movie_url)
        if not html:
            return

        # Fast regex pass for header background before DOM parse
        for style_match in _RE_HEADER_BG.finditer(html):
            self.bg_poster = urljoin(self.base_url, style_match.group(1).strip())
            break

        soup = _make_soup(html)

        # POSTER
        poster_img = (
            soup.select_one("section.inner_content div.poster img.poster")
            or soup.select_one("div.header img.poster")
            or soup.select_one("img.poster")
        )
        self.poster = self._extract_img_url(poster_img)

        og_images = [
            urljoin(self.base_url, m["content"].strip())
            for m in soup.select("meta[property='og:image'][content]")
            if m.get("content", "").strip()
        ]
        if not self.poster and og_images:
            self.poster = og_images[0]

        # WIDE BACKDROP (bg_poster)
        if not self.bg_poster:
            header = soup.select_one("div.header.large.first")
            if header:
                match = _RE_ANY_BG.search(header.get("style", ""))
                if match:
                    self.bg_poster = urljoin(self.base_url, match.group(1).strip())

        if not self.bg_poster:
            for style_tag in soup.find_all("style"):
                css = style_tag.get_text()
                for bg_match in _RE_ANY_BG.finditer(css):
                    candidate = bg_match.group(1).strip()
                    if "themoviedb.org/t/p/" in candidate or "tmdb.org/t/p/" in candidate:
                        self.bg_poster = urljoin(self.base_url, candidate)
                        break
                if self.bg_poster:
                    break

        if not self.bg_poster and len(og_images) >= 2:
            self.bg_poster = og_images[1]

        # MOVIE INFORMATION
        overview_p = soup.select_one("div.overview p")
        if overview_p:
            ov = overview_p.get_text(" ", strip=True)
            if ov:
                self.info["Overview"] = ov

        score = soup.select_one("div.user_score_chart[data-percent]")
        if score:
            pct = score.get("data-percent", "").strip()
            if pct.isdigit() and int(pct) > 0:
                self.info["TMDB Rating"] = f"{int(pct) / 10:.1f}/10"

        runtime_el = soup.select_one("span.runtime")
        if runtime_el:
            rt = runtime_el.get_text(" ", strip=True)
            if rt:
                self.info["TMDB Runtime"] = rt

        genres_el = soup.select_one("span.genres")
        if genres_el:
            g_text = ", ".join(
                a.get_text(strip=True) for a in genres_el.select("a") if a.get_text(strip=True)
            )
            if g_text:
                self.info["TMDB Genres"] = g_text

        release_el = soup.select_one("span.release")
        if release_el:
            rel = release_el.get_text(" ", strip=True)
            if rel:
                self.info["Release Date"] = rel

        # JSON-LD fallback
        ld_script = soup.select_one("script[type='application/ld+json']")
        if ld_script and ld_script.string:
            try:
                ld = json.loads(ld_script.string)
                if isinstance(ld, dict):
                    if not self.info.get("Overview") and ld.get("description"):
                        self.info["Overview"] = str(ld["description"]).strip()
                    if not self.info.get("TMDB Rating") and isinstance(ld.get("aggregateRating"), dict):
                        rv = ld["aggregateRating"].get("ratingValue")
                        if rv:
                            self.info["TMDB Rating"] = f"{rv}/10"
                    if not self.info.get("TMDB Genres") and ld.get("genre"):
                        g = ld["genre"]
                        self.info["TMDB Genres"] = ", ".join(g) if isinstance(g, list) else str(g)
                    if not self.info.get("TMDB Runtime") and ld.get("duration"):
                        m = _RE_ISO_DUR.match(str(ld["duration"]))
                        if m:
                            h, mins = m.group(1), m.group(2)
                            parts = []
                            if h:
                                parts.append(f"{h}h")
                            if mins:
                                parts.append(f"{mins}m")
                            if parts:
                                self.info["TMDB Runtime"] = " ".join(parts)
            except (ValueError, TypeError):
                pass

    def get_poster(self):
        return self.poster

    def get_background(self):
        return self.bg_poster

    def get_info(self):
        return dict(self.info)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    extractor = ExtractBG("scene", "2026")
    result = extractor.stage_one()
    logger.info("Success: %s", result)
    logger.info("Poster: %s", extractor.get_poster())
    logger.info("Background: %s", extractor.get_background())
    logger.info("Info: %s", extractor.get_info())
