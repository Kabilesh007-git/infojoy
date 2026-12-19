import threading
import time
import requests
from requests.adapters import HTTPAdapter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from dow_process import down
from extract import ExtractBG, make_soup


# Thread-local keep-alive sessions so Stage 1..5 reuse warm TCP+TLS connections
_thread_local = threading.local()

# Short-lived TTL caches for fast repeated quality selections / page lookups
_LINK_CACHE_TTL = 300.0  # 5 minutes
_LINK_CACHE_MAX = 128
_stage2_cache = {}
_final_link_cache = {}
_cache_lock = threading.Lock()


def _get_shared_session():
    session = getattr(_thread_local, "scraper_session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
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


def _cache_get(store, key):
    now = time.monotonic()
    with _cache_lock:
        entry = store.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if now >= expires_at:
            store.pop(key, None)
            return None
        return value


def _cache_set(store, key, value):
    now = time.monotonic()
    with _cache_lock:
        if len(store) >= _LINK_CACHE_MAX:
            oldest_key = min(store, key=lambda k: store[k][0])
            store.pop(oldest_key, None)
        store[key] = (now + _LINK_CACHE_TTL, value)


class _YearValue:
    def __init__(self, year):
        self.year = year


class _LinkItem:
    """Lightweight BS4-compatible link object safe to store in TTL cache."""

    def __init__(self, text, href):
        self._text = text
        self._href = href

    def get(self, attr, default=None):
        if attr == "href":
            return self._href
        return default

    def get_text(self, separator=" ", strip=False):
        return self._text.strip() if strip else self._text


class request_generator:
    REQUEST_TIMEOUT = (5, 10)

    def __init__(self, movie_name, movie_quality):
        self.movie_name = str(movie_name).strip()
        self.quality = str(movie_quality).strip()

        self.base_url = "https://moviesda37.com/"
        self.session = _get_shared_session()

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

        # Fast-path cache check for repeated searches
        cache_key = self.movie_name.lower()
        cached_s1 = _cache_get(_stage2_cache, cache_key)
        if cached_s1:
            print(f"STAGE 1 CACHE HIT: {self.movie_name}")
            self.dow_pc = _YearValue(cached_s1["year"])
            self.link1 = cached_s1["link1"]
            self.details = dict(cached_s1["details"])
            self.poster = cached_s1["poster"]
            self.bg_poster = cached_s1["bg_poster"]
            self.fallback_poster = cached_s1["fallback_poster"]
            self.links = [_LinkItem(t, h) for t, h in cached_s1["links"]]
            self.count = [t for t, _ in cached_s1["links"] if t]
            return bool(self.count)

        # Start TMDB search immediately in parallel with moviesda URL discovery
        self._tmdb_extractor = ExtractBG(self.movie_name)
        with ThreadPoolExecutor(max_workers=2) as executor:
            tmdb_search_future = executor.submit(self._tmdb_extractor.prefetch_search)

            try:
                self.dow_pc = down(self.movie_name, self.base_url)
                self.dow_pc.start()
            except Exception as e:
                print("DOWN ERROR:", e)
                return False

            if not self.dow_pc.result_url:
                print("Movie URL not found")
                return False

            print("Movie URL:", self.dow_pc.result_url)

            try:
                data = _get_shared_session().get(
                    self.dow_pc.result_url,
                    timeout=self.REQUEST_TIMEOUT,
                )
                data.raise_for_status()
            except requests.RequestException as e:
                print("REQUEST ERROR:", e)
                return False

            soup = make_soup(data.text)

            # Find first quality/folder link
            extract = soup.select_one("div.f a[href]") or soup.select_one("div.folder div.left a[href]")
            if not extract:
                print("First link not found")
                return False

            self.link1 = extract.get("href")
            print("LINK 1:", self.link1)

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
                    clean_title = self.details.get("Movie") or self.movie_name
                    if clean_title and clean_title != self.movie_name:
                        cleaned = ExtractBG._clean_movie_name(clean_title)
                        if cleaned and cleaned.lower() != self._tmdb_extractor.movie_name.lower():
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

        if stage2_ok and self.links:
            cached_links = [
                (item.get_text(" ", strip=True), item.get("href", ""))
                for item in self.links
                if item.get("href")
            ]
            if cached_links:
                _cache_set(_stage2_cache, cache_key, {
                    "year": getattr(self.dow_pc, "year", None),
                    "link1": self.link1,
                    "details": dict(self.details),
                    "poster": self.poster,
                    "bg_poster": self.bg_poster,
                    "fallback_poster": self.fallback_poster,
                    "links": cached_links,
                })

        elapsed = time.time() - self.start_time
        print(f"STAGE 1 DONE in {elapsed:.2f}s")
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
        print("URL:", url)

        try:
            data = _get_shared_session().get(url, timeout=self.REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = make_soup(data.text)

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
        print("\n" + "=" * 50)
        print("QUALITY SELECTION")
        print("=" * 50)

        if self.start_time is None:
            self.start_time = time.time()

        wanted_quality = str(self.quality).lower().strip()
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

        # Fast-path cache for already-resolved quality link
        resolved = _cache_get(_final_link_cache, self.link2)
        if resolved and (self.poster or self.bg_poster):
            print("FINAL LINK CACHE HIT:", resolved["f_link"])
            self.f_link = resolved["f_link"]
            for k, v in resolved["details"].items():
                if v and not self.details.get(k):
                    self.details[k] = v
            return True

        # Use prefetched poster + background or retry in parallel if missing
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
            _cache_set(_final_link_cache, self.link2, {
                "f_link": self.f_link,
                "details": dict(self.details),
            })

        print(f"FINAL LINK: {self.f_link}")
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
            data = _get_shared_session().get(url, timeout=self.REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = make_soup(data.text)

        dd_link = soup.select_one("div.left a[href]") or soup.select_one("div.dlink a[href]")
        if not dd_link:
            print("LINK 3 not found")
            return False

        self.link3 = dd_link.get("href")
        print("LINK 3:", self.link3)

        # Extra details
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
            data = _get_shared_session().get(url, timeout=self.REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = make_soup(data.text)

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
        print("LINK 4:", self.link4)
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
            data = _get_shared_session().get(link4, timeout=self.REQUEST_TIMEOUT)
            data.raise_for_status()
        except requests.RequestException as e:
            print("REQUEST ERROR:", e)
            return False

        soup = make_soup(data.text)

        d_link2 = soup.select_one("div.dlink a[href]") or soup.select_one("div.download a[href]")
        if not d_link2:
            print("FINAL LINK NOT FOUND")
            return False

        self.f_link = d_link2.get("href")
        elapsed = time.time() - (self.start_time or time.time())
        print(f"FINAL LINK: {self.f_link} (total {elapsed:.2f}s)")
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
