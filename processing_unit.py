import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from dow_process import down
from extract import ExtractBG

# Use lxml when available (5-10x faster than stdlib html.parser)
try:
    import lxml  # noqa: F401
    _BS_PARSER = "lxml"
except ImportError:
    _BS_PARSER = "html.parser"

_REQUEST_TIMEOUT = (5, 10)
_thread_local = threading.local()

# Bounded in-memory TTL caches for instant repeat lookups on warm workers
_CACHE_LOCK = threading.Lock()
_STAGE1_CACHE = {}
_STAGE3_CACHE = {}
_CACHE_TTL = 600  # 10 minutes
_MAX_CACHE_ENTRIES = 128


def _make_soup(html):
    return BeautifulSoup(html, _BS_PARSER)


def _get_session():
    session = getattr(_thread_local, "scraper_session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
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
        ts, value = entry
        if now - ts > _CACHE_TTL:
            cache.pop(key, None)
            return None
        return value


def _cache_set(cache, key, value):
    now = time.time()
    with _CACHE_LOCK:
        if len(cache) >= _MAX_CACHE_ENTRIES:
            oldest_key = min(cache, key=lambda k: cache[k][0])
            cache.pop(oldest_key, None)
        cache[key] = (now, value)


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

        self.base_url = "https://moviesda37.com/"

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

    @property
    def session(self):
        return _get_session()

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

    # --------------------------------------------------
    # STAGE 1
    # --------------------------------------------------

    def stage1(self):
        print("\n" + "=" * 50)
        print("STAGE 1")
        print("=" * 50)

        self.start_time = time.time()

        cache_key = self.movie_name.lower().strip()
        cached = _cache_get(_STAGE1_CACHE, cache_key)
        if cached is not None:
            print("CACHE HIT (STAGE 1):", self.movie_name)
            self.dow_pc = _CachedYear(cached["year"])
            self.link1 = cached["link1"]
            self.poster = cached["poster"]
            self.bg_poster = cached["bg_poster"]
            self.fallback_poster = cached["fallback_poster"]
            self.details = dict(cached["details"])
            self.links = [_CachedLink(q["t"], q["h"]) for q in cached["qualities"]]
            self.count = [q["t"] for q in cached["qualities"] if q["t"]]
            return bool(self.count)

        # Start TMDB search immediately in parallel with moviesda URL discovery
        self._tmdb_extractor = ExtractBG(self.movie_name)
        executor = ThreadPoolExecutor(max_workers=2)
        tmdb_search_future = executor.submit(self._tmdb_extractor.prefetch_search)

        try:
            self.dow_pc = down(self.movie_name, self.base_url)
            self.dow_pc.start()
        except Exception as e:
            print("DOWN ERROR:", e)
            executor.shutdown(wait=False, cancel_futures=True)
            return False

        if not self.dow_pc.result_url:
            print("Movie URL not found")
            executor.shutdown(wait=False, cancel_futures=True)
            return False

        print("Movie URL:")
        print(self.dow_pc.result_url)

        try:
            data = self.session.get(self.dow_pc.result_url, timeout=_REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            executor.shutdown(wait=False, cancel_futures=True)
            return False

        soup = _make_soup(data.content)

        extract = soup.select_one("div.f a[href]")
        if not extract:
            extract = soup.select_one("div.folder div.left a[href]")

        if not extract:
            print("First link not found")
            executor.shutdown(wait=False, cancel_futures=True)
            return False

        self.link1 = extract.get("href")
        print("LINK 1:")
        print(self.link1)

        # Movie details
        for item in soup.select("ul.movie-info li"):
            key = item.select_one("strong")
            value = item.select_one("span")
            if key and value:
                key_text = key.get_text(" ", strip=True).strip(":")
                value_text = value.get_text(" ", strip=True)
                self.details[key_text] = value_text

        # Fallback poster from source movie page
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

        # Resolve TMDB poster + wide backdrop + overview in parallel with stage2
        def finish_tmdb():
            try:
                tmdb_search_future.result()
                resolved = self._tmdb_extractor.resolve(year=self.dow_pc.year)

                # Only retry with page's cleaned title if initial prefetched search missed
                if not resolved:
                    clean_title = self.details.get("Movie") or self.movie_name
                    cleaned = ExtractBG._clean_movie_name(clean_title)
                    if cleaned and cleaned.lower() != self._tmdb_extractor.movie_name.lower():
                        retry_extractor = ExtractBG(cleaned, self.dow_pc.year)
                        if retry_extractor.stage_one():
                            self._tmdb_extractor = retry_extractor

                self._apply_tmdb_results(self._tmdb_extractor)
            except Exception as e:
                print("TMDB BEGIN ERROR:", e)
                if not self.poster and self.fallback_poster:
                    self.poster = self.fallback_poster
                if not self.bg_poster and self.poster:
                    self.bg_poster = self.poster

        tmdb_resolve_future = executor.submit(finish_tmdb)
        stage2_ok = self.stage2(self.link1)
        tmdb_resolve_future.result()
        executor.shutdown(wait=False)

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

    # --------------------------------------------------
    # STAGE 2
    # --------------------------------------------------

    def stage2(self, link1):
        print("\n" + "=" * 50)
        print("STAGE 2")
        print("=" * 50)

        if not link1:
            print("LINK 1 is empty")
            return False

        url = link1 if link1.startswith("http") else self.base_url + link1.lstrip("/")
        print("URL:")
        print(url)

        try:
            data = self.session.get(url, timeout=_REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = _make_soup(data.content)

        self.links = soup.select("div.f a[href]")
        if not self.links:
            self.links = soup.select("div.folder div.left a[href]")

        self.count = []
        for item in self.links:
            text = item.get_text(" ", strip=True)
            if text:
                self.count.append(text)

        print("\nAVAILABLE QUALITIES:")
        for quality in self.count:
            print(" -", quality)

        return True

    # --------------------------------------------------
    # SELECT QUALITY
    # --------------------------------------------------

    def continue_process(self):
        if not self.start_time:
            self.start_time = time.time()

        print("\n" + "=" * 50)
        print("QUALITY SELECTION")
        print("=" * 50)

        wanted_quality = str(self.quality).lower().strip()
        print("Wanted quality:", wanted_quality)

        if not self.links:
            print("No quality links available")
            return False

        self.link2 = None
        for div in self.links:
            href = div.get("href", "")
            text = div.get_text(" ", strip=True).lower()
            if wanted_quality in text or wanted_quality in href.lower():
                self.link2 = href
                print("QUALITY FOUND:", self.link2)
                break

        if self.link2 is None:
            print("Quality not found:", self.quality)
            return False

        # Fast TTL cache check for resolved final link
        cache_key = (self.movie_name.lower().strip(), wanted_quality, self.link2)
        cached = _cache_get(_STAGE3_CACHE, cache_key)
        if cached is not None:
            print("CACHE HIT (FINAL LINK):", cached["f_link"])
            self.f_link = cached["f_link"]
            for k, v in cached["details"].items():
                if v:
                    self.details[k] = v
            if not self.poster and cached.get("poster"):
                self.poster = cached["poster"]
            if not self.bg_poster and cached.get("bg_poster"):
                self.bg_poster = cached["bg_poster"]
            return True

        if not self.poster and not self.bg_poster:
            def fetch_tmdb():
                try:
                    search_title = self.details.get("Movie") or self.movie_name
                    release_year = getattr(self.dow_pc, "year", None) if self.dow_pc else None
                    process_bg = ExtractBG(search_title, release_year)
                    if process_bg.stage_one():
                        self._apply_tmdb_results(process_bg)
                    else:
                        print("TMDB poster extraction failed")
                except Exception as e:
                    print("POSTER ERROR:", e)

                if not self.poster and self.fallback_poster:
                    self.poster = self.fallback_poster
                if not self.bg_poster and self.poster:
                    self.bg_poster = self.poster

            with ThreadPoolExecutor(max_workers=2) as executor:
                tmdb_future = executor.submit(fetch_tmdb)
                stage3_future = executor.submit(self.stage3, self.link2)
                result = stage3_future.result()
                tmdb_future.result()
        else:
            result = self.stage3(self.link2)

        if result and self.f_link:
            _cache_set(_STAGE3_CACHE, cache_key, {
                "f_link": self.f_link,
                "details": dict(self.details),
                "poster": self.poster,
                "bg_poster": self.bg_poster,
            })

        print("\n" + "=" * 50)
        print("FINAL RESULT")
        print("=" * 50)
        print("Movie       :", self.movie_name)
        print("Quality     :", self.quality)
        print("Year        :", getattr(self.dow_pc, "year", None))
        print("Poster      :", self.poster)
        print("Background  :", self.bg_poster)
        print("Final Link  :", self.f_link)
        print("Details     :", self.details)
        print("=" * 50)

        return result

    # --------------------------------------------------
    # STAGE 3
    # --------------------------------------------------

    def stage3(self, link2):
        print("\n" + "=" * 50)
        print("STAGE 3")
        print("=" * 50)

        if not link2:
            print("LINK 2 is empty")
            return False

        url = link2 if link2.startswith("http") else self.base_url + link2.lstrip("/")
        print("URL:", url)

        try:
            data = self.session.get(url, timeout=_REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = _make_soup(data.content)

        dd_link = soup.select_one("div.left a[href]") or soup.select_one("div.dlink a[href]")
        if not dd_link:
            print("LINK 3 not found")
            return False

        self.link3 = dd_link.get("href")
        print("LINK 3:", self.link3)

        for item in soup.select("div.left li"):
            text = item.get_text(" ", strip=True)
            if ":" in text and "-" not in text:
                key, value = text.split(":", 1)
                self.details[key.strip()] = value.strip()

        if self.link3.startswith("http"):
            self.link3 = (
                self.link3
                .replace("/download.moviespage.xyz/", "/movies.downloadpage.xyz/")
                .replace("/file/", "/page/")
            )
            return self.stage5(self.link3)

        return self.stage4(self.link3)

    # --------------------------------------------------
    # STAGE 4
    # --------------------------------------------------

    def stage4(self, link3):
        print("\n" + "=" * 50)
        print("STAGE 4")
        print("=" * 50)

        if not link3:
            print("LINK 3 is empty")
            return False

        url = link3 if link3.startswith("http") else self.base_url + link3.lstrip("/")
        print("URL:", url)

        try:
            data = self.session.get(url, timeout=_REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = _make_soup(data.content)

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
            print("LINK 4 not found")
            return False

        self.link4 = dlink.get("href")
        print("LINK 4:", self.link4)

        self.link4 = (
            self.link4
            .replace("/download.moviespage.xyz/", "/movies.downloadpage.xyz/")
            .replace("/file/", "/page/")
        )

        return self.stage5(self.link4)

    # --------------------------------------------------
    # STAGE 5
    # --------------------------------------------------

    def stage5(self, link4):
        print("\n" + "=" * 50)
        print("STAGE 5")
        print("=" * 50)

        if not link4:
            print("LINK 4 is empty")
            return False

        print("URL:", link4)

        try:
            data = self.session.get(link4, timeout=_REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = _make_soup(data.content)

        d_link2 = soup.select_one("div.dlink a[href]") or soup.select_one("div.download a[href]")
        if not d_link2:
            print("FINAL LINK NOT FOUND")
            return False

        self.f_link = d_link2.get("href")
        print("\nFINAL LINK:", self.f_link)

        if self.start_time:
            elapsed = time.time() - self.start_time
            print("\nTime:", round(elapsed, 2), "seconds")

        return True

    # --------------------------------------------------
    # DOWNLOAD PROCESS
    # --------------------------------------------------

    def downdload_process(self, link5):
        if not link5:
            print("Download URL is empty")
            return False
        print("Download URL:", link5)
        return True


rg = request_generator
