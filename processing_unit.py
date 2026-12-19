import requests
from requests.adapters import HTTPAdapter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin
from bs4 import BeautifulSoup
import time

from dow_process import down
from extract import ExtractBG


class request_generator:

    def __init__(self, movie_name, movie_quality):

        self.movie_name = str(movie_name).strip()
        self.quality = str(movie_quality).strip()

        self.base_url = "https://moviesda37.com/"

        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/142.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9"
        })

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

        # Start TMDB search immediately in parallel with moviesda URL discovery
        self._tmdb_extractor = ExtractBG(self.movie_name)
        executor = ThreadPoolExecutor(max_workers=2)
        tmdb_search_future = executor.submit(self._tmdb_extractor.prefetch_search)

        try:

            self.dow_pc = down(
                self.movie_name,
                self.base_url
            )

            self.dow_pc.start()

        except Exception as e:

            print("DOWN ERROR:", e)
            executor.shutdown(wait=False)
            return False

        if not self.dow_pc.result_url:

            print("Movie URL not found")
            executor.shutdown(wait=False)
            return False

        print("Movie URL:")
        print(self.dow_pc.result_url)

        try:

            data = self.session.get(
                self.dow_pc.result_url,
                timeout=15
            )

            data.raise_for_status()

        except requests.RequestException as e:

            print("REQUEST ERROR:", e)
            executor.shutdown(wait=False)
            return False

        soup = BeautifulSoup(
            data.content,
            "html.parser"
        )

        # Find first quality/folder link
        extract = soup.select_one(
            "div.f a[href]"
        )

        if not extract:

            extract = soup.select_one(
                "div.folder div.left a[href]"
            )

        if not extract:

            print("First link not found")
            executor.shutdown(wait=False)
            return False

        self.link1 = extract.get("href")

        print("LINK 1:")
        print(self.link1)

        # ----------------------------------------------
        # MOVIE DETAILS
        # ----------------------------------------------

        items = soup.select(
            "ul.movie-info li"
        )

        for item in items:

            key = item.select_one("strong")
            value = item.select_one("span")

            if key and value:

                key_text = key.get_text(
                    " ",
                    strip=True
                ).strip(":")

                value_text = value.get_text(
                    " ",
                    strip=True
                )

                self.details[key_text] = value_text

        # Extract fallback poster from source movie page if available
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
        executor.shutdown(wait=False)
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

        if link1.startswith("http"):

            url = link1

        else:

            url = self.base_url + link1.lstrip("/")

        print("URL:")
        print(url)

        try:

            data = self.session.get(
                url,
                timeout=15
            )

            data.raise_for_status()

        except requests.RequestException as e:

            print("REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(
            data.text,
            "html.parser"
        )

        self.links = soup.select(
            "div.f a[href]"
        )

        if not self.links:

            self.links = soup.select(
                "div.folder div.left a[href]"
            )

        self.count = []

        for item in self.links:

            text = item.get_text(
                " ",
                strip=True
            )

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

        print("\n" + "=" * 50)
        print("QUALITY SELECTION")
        print("=" * 50)

        wanted_quality = (
            str(self.quality)
            .lower()
            .strip()
        )

        print("Wanted quality:")
        print(wanted_quality)

        if not self.links:

            print("No quality links available")
            return False

        self.link2 = None

        for div in self.links:

            href = div.get("href", "")

            text = div.get_text(
                " ",
                strip=True
            ).lower()

            print("\nChecking:")
            print("TEXT :", text)
            print("HREF :", href)

            if (
                wanted_quality in text
                or wanted_quality in href.lower()
            ):

                self.link2 = href

                print(
                    "QUALITY FOUND:",
                    self.link2
                )

                break

        if self.link2 is None:

            print(
                "Quality not found:",
                self.quality
            )

            return False

        # --------------------------------------------------
        # USE PREFETCHED POSTER + BACKGROUND OR RETRY IF MISSING
        # --------------------------------------------------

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

        print("\n" + "=" * 50)
        print("FINAL RESULT")
        print("=" * 50)

        print("Movie       :", self.movie_name)
        print("Quality     :", self.quality)

        print(
            "Year        :",
            getattr(self.dow_pc, "year", None)
        )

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

        if link2.startswith("http"):

            url = link2

        else:

            url = self.base_url + link2.lstrip("/")

        print("URL:")
        print(url)

        try:

            data = self.session.get(
                url,
                timeout=15
            )

            data.raise_for_status()

        except requests.RequestException as e:

            print("REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(
            data.text,
            "html.parser"
        )

        # FIND NEXT DOWNLOAD LINK

        dd_link = soup.select_one(
            "div.left a[href]"
        )

        if not dd_link:

            dd_link = soup.select_one(
                "div.dlink a[href]"
            )

        if not dd_link:

            print("LINK 3 not found")
            return False

        self.link3 = dd_link.get("href")

        print("LINK 3:")
        print(self.link3)

        # EXTRA DETAILS

        items = soup.select(
            "div.left li"
        )

        for item in items:

            text = item.get_text(
                " ",
                strip=True
            )

            if ":" in text and "-" not in text:

                key, value = text.split(":", 1)

                self.details[key.strip()] = value.strip()

        # NEXT STAGE

        if self.link3.startswith("http"):

            self.link3 = (
                self.link3
                .replace(
                    "/download.moviespage.xyz/",
                    "/movies.downloadpage.xyz/"
                )
                .replace(
                    "/file/",
                    "/page/"
                )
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

        if link3.startswith("http"):

            url = link3

        else:

            url = self.base_url + link3.lstrip("/")

        print("URL:")
        print(url)

        try:

            data = self.session.get(
                url,
                timeout=15
            )

            data.raise_for_status()

        except requests.RequestException as e:

            print("REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(
            data.text,
            "html.parser"
        )

        # DETAILS

        items = soup.select(
            "div.details"
        )

        for item in items:

            strong = item.select_one("strong")

            if strong:

                key = strong.get_text(
                    strip=True
                ).rstrip(":")

                full_text = item.get_text(" ", strip=True)
                strong_text = strong.get_text(" ", strip=True)
                value = full_text[len(strong_text):].lstrip(" :").strip()

                if value:

                    self.details[key] = value

        # DOWNLOAD LINK

        dlink = soup.select_one(
            "div.download a[href]"
        )

        if not dlink:

            dlink = soup.select_one(
                "div.dlink a[href]"
            )

        if not dlink:

            print("LINK 4 not found")
            return False

        self.link4 = dlink.get("href")

        print("LINK 4:")
        print(self.link4)

        self.link4 = (
            self.link4
            .replace(
                "/download.moviespage.xyz/",
                "/movies.downloadpage.xyz/"
            )
            .replace(
                "/file/",
                "/page/"
            )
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

        print("URL:")
        print(link4)

        try:

            data = self.session.get(
                link4,
                timeout=15
            )

            data.raise_for_status()

        except requests.RequestException as e:

            print("REQUEST ERROR:", e)
            return False

        soup = BeautifulSoup(
            data.text,
            "html.parser"
        )

        d_link2 = soup.select_one(
            "div.dlink a[href]"
        )

        if not d_link2:

            d_link2 = soup.select_one(
                "div.download a[href]"
            )

        if not d_link2:

            print("FINAL LINK NOT FOUND")
            return False

        self.f_link = d_link2.get("href")

        print("\nFINAL LINK:")
        print(self.f_link)

        elapsed = time.time() - self.start_time

        print(
            "\nTime:",
            round(elapsed, 2),
            "seconds"
        )

        return True

    # --------------------------------------------------
    # DOWNLOAD PROCESS
    # --------------------------------------------------

    def downdload_process(self, link5):

        if not link5:

            print("Download URL is empty")
            return False

        print("Download URL:", link5)

        # Keep your existing MovieDownloader integration here.
        # Avoid downloading large files directly through
        # a serverless function.

        return True


# --------------------------------------------------
# ALIAS
# --------------------------------------------------

rg = request_generator