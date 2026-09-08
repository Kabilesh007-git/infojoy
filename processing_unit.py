import time
import requests
from bs4 import BeautifulSoup

from dow_process import down
from extract import ExtractBG


class request_generator:

    def __init__(self, movie_name, movie_quality):

        self.movie_name = str(movie_name).strip()
        self.quality = str(movie_quality).strip()

        # Use only with a website/content you are authorized to access.
        self.base_url = "https://YOUR-AUTHORIZED-SITE.example/"

        self.session = requests.Session()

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
            "Accept-Language": "en-US,en;q=0.9",
        })

        # --------------------------------------------
        # LINKS
        # --------------------------------------------

        self.link1 = None
        self.link2 = None
        self.link3 = None
        self.link4 = None
        self.f_link = None

        # --------------------------------------------
        # MOVIE DATA
        # --------------------------------------------

        self.poster = None
        self.bg_poster = None
        self.details = {}

        # --------------------------------------------
        # QUALITY DATA
        # --------------------------------------------

        self.links = []
        self.count = []

        # --------------------------------------------
        # PROCESS
        # --------------------------------------------

        self.dow_pc = None
        self.start_time = None

    # ============================================================
    # STAGE 1
    # ============================================================

    def stage1(self):

        self.start_time = time.perf_counter()

        try:

            self.dow_pc = down(
                self.movie_name,
                self.base_url
            )

            self.dow_pc.start()

        except Exception:
            return False

        if not self.dow_pc.result_url:
            return False

        try:

            response = self.session.get(
                self.dow_pc.result_url,
                timeout=15
            )

            response.raise_for_status()

        except requests.RequestException:
            return False

        soup = BeautifulSoup(
            response.content,
            "lxml"
        )

        # --------------------------------------------
        # FIRST LINK
        # --------------------------------------------

        extract = soup.select_one(
            "div.f a[href]"
        )

        if not extract:

            extract = soup.select_one(
                "div.folder div.left a[href]"
            )

        if not extract:
            return False

        self.link1 = extract.get("href")

        # --------------------------------------------
        # MOVIE DETAILS
        # --------------------------------------------

        items = soup.select(
            "ul.movie-info li"
        )

        for item in items:

            key = item.select_one("strong")
            value = item.select_one("span")

            if not key or not value:
                continue

            key_text = key.get_text(
                " ",
                strip=True
            ).strip(":")

            value_text = value.get_text(
                " ",
                strip=True
            )

            if key_text:
                self.details[key_text] = value_text

        return self.stage2(
            self.link1
        )

    # ============================================================
    # STAGE 2
    # ============================================================

    def stage2(self, link1):

        if not link1:
            return False

        if link1.startswith("http"):
            url = link1
        else:
            url = (
                self.base_url
                + link1.lstrip("/")
            )

        try:

            response = self.session.get(
                url,
                timeout=15
            )

            response.raise_for_status()

        except requests.RequestException:
            return False

        soup = BeautifulSoup(
            response.text,
            "lxml"
        )

        # --------------------------------------------
        # QUALITY LINKS
        # --------------------------------------------

        self.links = soup.select(
            "div.f a[href]"
        )

        if not self.links:

            self.links = soup.select(
                "div.folder div.left a[href]"
            )

        self.count = [
            item.get_text(
                " ",
                strip=True
            )
            for item in self.links
            if item.get_text(
                " ",
                strip=True
            )
        ]

        return True

    # ============================================================
    # SELECT QUALITY
    # ============================================================

    def continue_process(self):

        wanted_quality = (
            str(self.quality)
            .lower()
            .strip()
        )

        if not self.links:
            return False

        self.link2 = None

        for item in self.links:

            href = item.get(
                "href",
                ""
            )

            text = item.get_text(
                " ",
                strip=True
            ).lower()

            if (
                wanted_quality in text
                or wanted_quality in href.lower()
            ):

                self.link2 = href
                break

        if self.link2 is None:
            return False

        # --------------------------------------------
        # POSTER / BACKGROUND
        # --------------------------------------------

        try:

            if (
                self.dow_pc
                and self.dow_pc.year
            ):

                process_bg = ExtractBG(
                    self.movie_name,
                    self.dow_pc.year
                )

                result = process_bg.stage_one()

                if result:

                    self.poster = getattr(
                        process_bg,
                        "poster",
                        None
                    )

                    self.bg_poster = getattr(
                        process_bg,
                        "bg_poster",
                        None
                    )

        except Exception:
            pass

        # --------------------------------------------
        # STAGE 3
        # --------------------------------------------

        result = self.stage3(
            self.link2
        )

        return result

    # ============================================================
    # STAGE 3
    # ============================================================

    def stage3(self, link2):

        if not link2:
            return False

        if link2.startswith("http"):
            url = link2
        else:
            url = (
                self.base_url
                + link2.lstrip("/")
            )

        try:

            response = self.session.get(
                url,
                timeout=15
            )

            response.raise_for_status()

        except requests.RequestException:
            return False

        soup = BeautifulSoup(
            response.text,
            "lxml"
        )

        # --------------------------------------------
        # NEXT LINK
        # --------------------------------------------

        dd_link = soup.select_one(
            "div.left a[href]"
        )

        if not dd_link:

            dd_link = soup.select_one(
                "div.dlink a[href]"
            )

        if not dd_link:
            return False

        self.link3 = dd_link.get(
            "href"
        )

        # --------------------------------------------
        # EXTRA DETAILS
        # --------------------------------------------

        items = soup.select(
            "div.left li"
        )

        for item in items:

            text = item.get_text(
                " ",
                strip=True
            )

            if (
                ":" in text
                and "-" not in text
            ):

                key, value = text.split(
                    ":",
                    1
                )

                key = key.strip()
                value = value.strip()

                if key:
                    self.details[key] = value

        # --------------------------------------------
        # NEXT STAGE
        # --------------------------------------------

        if self.link3.startswith("http"):

            self.link3 = (
                self.link3
                .replace(
                    "/file/",
                    "/page/"
                )
            )

            return self.stage5(
                self.link3
            )

        return self.stage4(
            self.link3
        )

    # ============================================================
    # STAGE 4
    # ============================================================

    def stage4(self, link3):

        if not link3:
            return False

        if link3.startswith("http"):
            url = link3
        else:
            url = (
                self.base_url
                + link3.lstrip("/")
            )

        try:

            response = self.session.get(
                url,
                timeout=15
            )

            response.raise_for_status()

        except requests.RequestException:
            return False

        soup = BeautifulSoup(
            response.text,
            "lxml"
        )

        # --------------------------------------------
        # DETAILS
        # --------------------------------------------

        items = soup.select(
            "div.details"
        )

        for item in items:

            strong = item.select_one(
                "strong"
            )

            if not strong:
                continue

            key = strong.get_text(
                strip=True
            ).rstrip(":")

            value = strong.next_sibling

            if value:

                value = str(
                    value
                ).strip()

                if key:
                    self.details[key] = value

        # --------------------------------------------
        # DOWNLOAD LINK
        # --------------------------------------------

        dlink = soup.select_one(
            "div.download a[href]"
        )

        if not dlink:

            dlink = soup.select_one(
                "div.dlink a[href]"
            )

        if not dlink:
            return False

        self.link4 = dlink.get(
            "href"
        )

        self.link4 = (
            self.link4
            .replace(
                "/file/",
                "/page/"
            )
        )

        return self.stage5(
            self.link4
        )

    # ============================================================
    # STAGE 5
    # ============================================================

    def stage5(self, link4):

        if not link4:
            return False

        try:

            response = self.session.get(
                link4,
                timeout=15
            )

            response.raise_for_status()

        except requests.RequestException:
            return False

        soup = BeautifulSoup(
            response.text,
            "lxml"
        )

        # --------------------------------------------
        # FINAL AUTHORIZED RESOURCE LINK
        # --------------------------------------------

        final_link = soup.select_one(
            "div.dlink a[href]"
        )

        if not final_link:

            final_link = soup.select_one(
                "div.download a[href]"
            )

        if not final_link:
            return False

        self.f_link = final_link.get(
            "href"
        )

        # --------------------------------------------
        # ONLY PRINT
        # --------------------------------------------

        elapsed = (
            time.perf_counter()
            - self.start_time
        )

        print(
            round(elapsed, 2)
        )

        return True

    # ============================================================
    # DOWNLOAD PROCESS
    # ============================================================

    def downdload_process(self, link5):

        if not link5:
            return False

        # Handle the authorized download operation
        # in your own application/backend here.

        return True


# ============================================================
# ALIAS
# ============================================================

rg = request_generator