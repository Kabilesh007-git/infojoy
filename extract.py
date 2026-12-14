import requests
import re

from urllib.parse import quote, urljoin
from bs4 import BeautifulSoup


class ExtractBG:

    def __init__(self, movie_name, year):

        self.movie_name = str(movie_name).strip()
        self.year = str(year).strip() if year else None

        self.base_url = "https://www.themoviedb.org"

        self.movie_url = None
        self.poster = None
        self.bg_poster = None

        self.session = requests

    # --------------------------------------------------
    # NORMALIZE MOVIE NAME
    # --------------------------------------------------

    def normalize(self, text):

        text = str(text).lower().strip()

        text = re.sub(r"[^a-z0-9]", "", text)

        return text

    # --------------------------------------------------
    # GET WEB PAGE
    # --------------------------------------------------

    def get_page(self, url):

        try:

            response = self.session.get(
                url,
                timeout=20
            )

            if response.status_code == 200:

                return response.text

            print("TMDB request failed:", response.status_code)

            return None

        except requests.RequestException as error:

            print("Connection error:", error)

            return None

    # --------------------------------------------------
    # STAGE ONE - SEARCH MOVIE
    # --------------------------------------------------

    def stage_one(self):

        print("\nTMDB EXTRACTION")

        print("-" * 40)

        print("Movie name:", self.movie_name)
        print("Expected year:", self.year)

        # Search URL

        search_query = quote(self.movie_name)

        search_url = (
            f"{self.base_url}/search/movie?query={search_query}"
        )

        print("\nSearching TMDB...")

        html = self.get_page(search_url)

        if not html:

            print("Search page unavailable")

            return False

        soup = BeautifulSoup(html, "lxml")

        movie_results = soup.find(
            "div",
            id="movie_results"
        )

        if not movie_results:

            print("Movie results not found")

            return False

        cards = movie_results.select(
            "div.media-card-list > div[data-object-id]"
        )

        if not cards:

            print("No movies found")

            return False

        selected_card = None

        expected_name = self.normalize(self.movie_name)

        # --------------------------------------------------
        # FIRST: EXACT TITLE + YEAR MATCH
        # --------------------------------------------------

        for card in cards:

            title_element = card.select_one("h2 > span")

            date_element = card.select_one(
                "span.release_date"
            )

            link_element = card.find(
                "a",
                href=True
            )

            if not title_element or not date_element or not link_element:
                continue

            title = title_element.get_text(strip=True)

            release_date = date_element.get_text(strip=True)

            if (
                expected_name == self.normalize(title)
                and self.year
                and self.year in release_date
            ):

                selected_card = card

                break

        # --------------------------------------------------
        # SECOND: YEAR-BASED FALLBACK
        # --------------------------------------------------

        if not selected_card and self.year:

            for card in cards:

                date_element = card.select_one(
                    "span.release_date"
                )

                link_element = card.find(
                    "a",
                    href=True
                )

                if not date_element or not link_element:
                    continue

                release_date = date_element.get_text(strip=True)

                if self.year in release_date:

                    selected_card = card

                    break

        # --------------------------------------------------
        # NO MATCH
        # --------------------------------------------------

        if not selected_card:

            print("Matching movie not found")

            return False

        # --------------------------------------------------
        # GET SELECTED MOVIE URL
        # --------------------------------------------------

        link_element = selected_card.find(
            "a",
            href=True
        )

        self.movie_url = urljoin(
            self.base_url,
            link_element["href"]
        )

        title_element = selected_card.select_one("h2 > span")

        selected_title = (
            title_element.get_text(strip=True)
            if title_element
            else self.movie_name
        )

        print("\nSelected movie:", selected_title)

        print("Loading movie details...")

        # --------------------------------------------------
        # EXTRACT POSTER AND BACKGROUND
        # --------------------------------------------------

        self.extract_images()

        if self.poster or self.bg_poster:

            print("\nExtraction completed!")

            return True

        print("\nMovie images not found")

        return False

    # --------------------------------------------------
    # EXTRACT POSTER AND BACKGROUND
    # --------------------------------------------------

    def extract_images(self):

        html = self.get_page(self.movie_url)

        if not html:

            return

        soup = BeautifulSoup(html, "lxml")

        # --------------------------------------------------
        # POSTER
        # --------------------------------------------------

        img = soup.select_one("img.poster")

        if img:

            srcset = img.get("srcset", "")

            for item in srcset.split(","):

                parts = item.strip().split()

                if len(parts) >= 2 and parts[-1] == "2x":

                    self.poster = urljoin(
                        self.base_url,
                        parts[0]
                    )

                    break

            # Fallback to normal image URL

            if not self.poster:

                src = img.get("src")

                if src:

                    self.poster = urljoin(
                        self.base_url,
                        src
                    )

        # --------------------------------------------------
        # BACKGROUND
        # --------------------------------------------------

        header = soup.select_one(
            "div.header.large.first"
        )

        if header:

            style = header.get("style", "")

            match = re.search(
                r"background-image:\s*url\(['\"]?(.*?)['\"]?\)",
                style
            )

            if match:

                self.bg_poster = urljoin(
                    self.base_url,
                    match.group(1)
                )

        # --------------------------------------------------
        # FALLBACK: STYLE TAG
        # --------------------------------------------------

        if not self.bg_poster:

            for style_tag in soup.find_all("style"):

                css = style_tag.get_text()

                match = re.search(
                    r"background-image:\s*url\(['\"]?(.*?)['\"]?\)",
                    css
                )

                if match:

                    self.bg_poster = urljoin(
                        self.base_url,
                        match.group(1)
                    )

                    break

    # --------------------------------------------------
    # GET POSTER
    # --------------------------------------------------

    def get_poster(self):

        return self.poster

    # --------------------------------------------------
    # GET BACKGROUND
    # --------------------------------------------------

    def get_background(self):

        return self.bg_poster


# --------------------------------------------------
# DIRECT TEST
# --------------------------------------------------

if __name__ == "__main__":

    movie = "scene"

    year = "2026"

    extractor = ExtractBG(movie, year)

    result = extractor.stage_one()

    print("\n" + "=" * 40)

    print("FINAL RESULT")

    print("=" * 40)

    print("Success:", result)

    print("Movie URL:", extractor.movie_url)

    print("Poster:", extractor.get_poster())

    print("Background:", extractor.get_background())
