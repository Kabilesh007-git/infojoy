import requests
from bs4 import BeautifulSoup

url = "https://www.themoviedb.org/search/movie?query=scene"

response = requests.get(url, timeout=20)

print("Status:", response.status_code)

soup = BeautifulSoup(response.content, "lxml")

div = soup.find("div", id="movie_results")

if div:

    cards = div.select(
        "div.media-card-list > div[data-object-id]"
    )

    print("Movie cards:", len(cards))

    for card in cards:

        title = card.select_one("h2 > span")
        date = card.select_one("span.release_date")

        if title and date:
            print(title.get_text(strip=True), "|", date.get_text(strip=True))

else:
    print("Movie results not found")
    