import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from dow_process import down
from extract import ExtractBG

try:
    import lxml  # noqa: F401
    _BS_PARSER = "lxml"
except ImportError:
    _BS_PARSER = "html.parser"


# ======================================================
# THREAD-LOCAL POOLED SESSION (reuses TCP/TLS keep-alive)
# ======================================================

_THREAD_LOCAL = threading.local()
_DEFAULT_TIMEOUT = (4, 8)


def _get_session():
    session = getattr(_THREAD_LOCAL, "http_session", None)
    if session is None:
        session = requests.Session()
        retry = Retry(
            total=1,
            backoff_factor=0.2,
            status_forcelist=(502, 503, 504),
            allowed_methods=("GET", "HEAD"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            pool_connections=16,
            pool_maxsize=16,
            max_retries=retry,
        )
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
        _THREAD_LOCAL.http_session = session
    return session


# ======================================================
# SHORT-LIVED STAGE 1 CACHE (instant repeat searches)
# ======================================================

_STAGE1_CACHE_TTL = 180  # 3 minutes
_STAGE1_CACHE_MAX = 64
_STAGE1_CACHE = OrderedDict()
_STAGE1_CACHE_LOCK = threading.Lock()


class _CachedLink:
    __slots__ = ("_text", "_href")

    def __init__(self, text, href):
        self._text = text
        self._href = href

    def get(self, attr, default=None):
        return self._href if attr == "href" else default

    def get_text(self, separator=" ", strip=False):
        return self._text.strip() if strip else self._text


class _CachedDow:
    __slots__ = ("result_url", "year")

    def __init__(self, result_url, year):
        self.result_url = result_url
        self.year = year


def _s1_cache_get(key):
    now = time.monotonic()
    with _STAGE1_CACHE_LOCK:
        entry = _STAGE1_CACHE.get(key)
        if not entry:
            return None
        ts, value = entry
        if now - ts > _STAGE1_CACHE_TTL:
            _STAGE1_CACHE.pop(key, None)
            return None
        _STAGE1_CACHE.move_to_end(key)
        return value


def _s1_cache_set(key, value):
    now = time.monotonic()
    with _STAGE1_CACHE_LOCK:
        _STAGE1_CACHE[key] = (now, value)
        _STAGE1_CACHE.move_to_end(key)
        while len(_STAGE1_CACHE) > _STAGE1_CACHE_MAX:
            _STAGE1_CACHE.popitem(last=False)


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
        self.start_time = None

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
        cache_key = self.movie_name.lower()

        cached = _s1_cache_get(cache_key)
        if cached:
            self.dow_pc = _CachedDow(cached["result_url"], cached["year"])
            self.link1 = cached["link1"]
            self.details = dict(cached["details"])
            self.fallback_poster = cached["fallback_poster"]
            self.poster = cached["poster"]
            self.bg_poster = cached["bg_poster"]
            self.links = [_CachedLink(t, h) for t, h in cached["links"]]
            self.count = [t for t, _ in cached["links"]]
            print(f"STAGE 1 CACHE HIT: {self.movie_name} ({len(self.count)} qualities)")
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
            tmdb_search_future.cancel()
            executor.shutdown(wait=False)
            return False

        if not self.dow_pc.result_url:
            print("Movie URL not found")
            tmdb_search_future.cancel()
            executor.shutdown(wait=False)
            return False

        print("Movie URL:", self.dow_pc.result_url)

        try:
            data = self.session.get(self.dow_pc.result_url, timeout=_DEFAULT_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            tmdb_search_future.cancel()
            executor.shutdown(wait=False)
            return False

        soup = BeautifulSoup(data.content, _BS_PARSER)

        extract = soup.select_one("div.f a[href]") or soup.select_one("div.folder div.left a[href]")
        if not extract:
            print("First link not found")
            tmdb_search_future.cancel()
            executor.shutdown(wait=False)
            return False

        self.link1 = extract.get("href")
        print("LINK 1:", self.link1)

        # MOVIE DETAILS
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

        # Resolve TMDB poster + backdrop + overview in parallel with stage2
        def finish_tmdb():
            try:
                tmdb_search_future.result()
                clean_title = self.details.get("Movie") or self.movie_name
                if clean_title and clean_title != self.movie_name:
                    cleaned = ExtractBG._clean_movie_name(clean_title)
                    # Reuse prefetched search cards when they already match cleanly
                    if (
                        cleaned
                        and cleaned.lower() != self._tmdb_extractor.movie_name.lower()
                        and not self._tmdb_extractor.has_good_match(cleaned, self.dow_pc.year)
                    ):
                        self._tmdb_extractor = ExtractBG(cleaned, self.dow_pc.year)
                self._tmdb_extractor.resolve(year=self.dow_pc.year)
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
            link_pairs = []
            for item in self.links:
                text = item.get_text(" ", strip=True)
                href = item.get("href", "")
                if text and href:
                    link_pairs.append((text, href))
            if link_pairs:
                _s1_cache_set(cache_key, {
                    "result_url": self.dow_pc.result_url,
                    "year": self.dow_pc.year,
                    "link1": self.link1,
                    "details": dict(self.details),
                    "fallback_poster": self.fallback_poster,
                    "poster": self.poster,
                    "bg_poster": self.bg_poster,
                    "links": link_pairs,
                })

        elapsed = time.time() - self.start_time
        print(f"STAGE 1 COMPLETE in {elapsed:.2f}s")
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

        url = urljoin(self.base_url, link1)
        print("URL:", url)

        try:
            data = self.session.get(url, timeout=_DEFAULT_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(data.content, _BS_PARSER)

        self.links = soup.select("div.f a[href]") or soup.select("div.folder div.left a[href]")
        self.count = [
            text for item in self.links
            if (text := item.get_text(" ", strip=True))
        ]

        print("AVAILABLE QUALITIES:", self.count)
        return True

    # --------------------------------------------------
    # SELECT QUALITY
    # --------------------------------------------------

    def continue_process(self):
        if self.start_time is None:
            self.start_time = time.time()

        print("\n" + "=" * 50)
        print("QUALITY SELECTION")
        print("=" * 50)

        wanted_quality = str(self.quality).lower().strip()
        if not self.links:
            print("No quality links available")
            return False

        self.link2 = None
        substring_match = None

        for div in self.links:
            href = div.get("href", "")
            text = div.get_text(" ", strip=True).lower()
            if text == wanted_quality:
                self.link2 = href
                break
            if substring_match is None and (wanted_quality in text or wanted_quality in href.lower()):
                substring_match = href

        if self.link2 is None:
            self.link2 = substring_match

        if self.link2 is None:
            print("Quality not found:", self.quality)
            return False

        if not self.poster and not self.bg_poster:
            def fetch_tmdb():
                try:
                    search_title = self.details.get("Movie") or self.movie_name
                    release_year = getattr(self.dow_pc, "year", None) if self.dow_pc else None
                    process_bg = ExtractBG(search_title, release_year)
                    if process_bg.stage_one():
                        self._apply_tmdb_results(process_bg)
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

        print("FINAL LINK:", self.f_link)
        return result

    # --------------------------------------------------
    # STAGE 3
    # --------------------------------------------------

    def stage3(self, link2):
        if not link2:
            return False

        url = urljoin(self.base_url, link2)
        print("STAGE 3 URL:", url)

        try:
            data = self.session.get(url, timeout=_DEFAULT_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("STAGE 3 REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(data.content, _BS_PARSER)

        dd_link = soup.select_one("div.left a[href]") or soup.select_one("div.dlink a[href]")
        if not dd_link:
            print("LINK 3 not found")
            return False

        self.link3 = dd_link.get("href")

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
        if not link3:
            return False

        url = urljoin(self.base_url, link3)
        print("STAGE 4 URL:", url)

        try:
            data = self.session.get(url, timeout=_DEFAULT_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("STAGE 4 REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(data.content, _BS_PARSER)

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

        self.link4 = (
            dlink.get("href")
            .replace("/download.moviespage.xyz/", "/movies.downloadpage.xyz/")
            .replace("/file/", "/page/")
        )
        return self.stage5(self.link4)

    # --------------------------------------------------
    # STAGE 5
    # --------------------------------------------------

    def stage5(self, link4):
        if not link4:
            return False

        print("STAGE 5 URL:", link4)

        try:
            data = self.session.get(link4, timeout=_DEFAULT_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("STAGE 5 REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(data.content, _BS_PARSER)

        d_link2 = soup.select_one("div.dlink a[href]") or soup.select_one("div.download a[href]")
        if not d_link2:
            print("FINAL LINK NOT FOUND")
            return False

        self.f_link = d_link2.get("href")
        elapsed = time.time() - (self.start_time or time.time())
        print(f"FINAL LINK RESOLVED in {elapsed:.2f}s: {self.f_link}")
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
