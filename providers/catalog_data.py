"""Curated real Hollywood movies & web series catalog with TMDB artwork for INFOJOY discovery."""

from __future__ import annotations

from typing import Any, Optional

# Real TMDB-verified metadata and artwork for INFOJOY homepage carousels & discovery.
CATALOG_ITEMS: list[dict[str, Any]] = [
    {
        "id": "dune-part-two",
        "title": "Dune: Part Two",
        "search_query": "Dune Part Two",
        "media_type": "movie",
        "year": 2024,
        "rating": 8.5,
        "runtime": "166 min",
        "language": "English",
        "genres": ["Sci-Fi", "Adventure", "Drama"],
        "director": "Denis Villeneuve",
        "cast": ["Timothée Chalamet", "Zendaya", "Rebecca Ferguson", "Javier Bardem"],
        "overview": "Follow the mythic journey of Paul Atreides as he unites with Chani and the Fremen while on a path of revenge against the conspirators who destroyed his family.",
        "poster": "https://image.tmdb.org/t/p/w500/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg",
        "backdrop": "/static/images/backdrops/dune.jpg",
        "trailer_id": "Way9Dexny3w",
        "categories": ["hero", "trending", "popular-movies", "latest", "top-rated", "sci-fi", "action-adventure", "recommended"],
    },
    {
        "id": "oppenheimer",
        "title": "Oppenheimer",
        "search_query": "Oppenheimer",
        "media_type": "movie",
        "year": 2023,
        "rating": 8.3,
        "runtime": "181 min",
        "language": "English",
        "genres": ["Drama", "History", "Thriller"],
        "director": "Christopher Nolan",
        "cast": ["Cillian Murphy", "Emily Blunt", "Matt Damon", "Robert Downey Jr."],
        "overview": "The story of J. Robert Oppenheimer's role in the development of the atomic bomb during World War II.",
        "poster": "https://image.tmdb.org/t/p/w500/ptpr0kGAckfQkJeJIt8st5dglvd.jpg",
        "backdrop": "/static/images/backdrops/oppenheimer.jpg",
        "trailer_id": "uYPbbksJxIg",
        "categories": ["hero", "trending", "popular-movies", "top-rated", "thriller-mystery", "recommended"],
    },
    {
        "id": "interstellar",
        "title": "Interstellar",
        "search_query": "Interstellar",
        "media_type": "movie",
        "year": 2014,
        "rating": 8.7,
        "runtime": "169 min",
        "language": "English",
        "genres": ["Sci-Fi", "Drama", "Adventure"],
        "director": "Christopher Nolan",
        "cast": ["Matthew McConaughey", "Anne Hathaway", "Jessica Chastain", "Michael Caine"],
        "overview": "The adventures of a group of explorers who make use of a newly discovered wormhole to surpass the limitations on human space travel and conquer the vast distances involved in an interstellar voyage.",
        "poster": "https://image.tmdb.org/t/p/w500/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg",
        "backdrop": "/static/images/backdrops/interstellar.jpg",
        "trailer_id": "zSWdZVtXT7E",
        "categories": ["hero", "trending", "popular-movies", "top-rated", "sci-fi", "recommended"],
    },
    {
        "id": "spider-man-across-the-spider-verse",
        "title": "Spider-Man: Across the Spider-Verse",
        "search_query": "Spider-Man Across the Spider-Verse",
        "media_type": "movie",
        "year": 2023,
        "rating": 8.6,
        "runtime": "140 min",
        "language": "English",
        "genres": ["Animation", "Action", "Adventure", "Sci-Fi"],
        "director": "Joaquim Dos Santos",
        "cast": ["Shameik Moore", "Hailee Steinfeld", "Brian Tyree Henry", "Oscar Isaac"],
        "overview": "After reuniting with Gwen Stacy, Brooklyn's full-time, friendly neighborhood Spider-Man is catapulted across the Multiverse, where he encounters the Spider Society.",
        "poster": "https://image.tmdb.org/t/p/w500/8Vt6mWEReuy4Of61Lnj5Xj704m8.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/4HodYYKEIsGOdinkGi2Ucz6X9i0.jpg",
        "trailer_id": "cqGjhVJWtEg",
        "categories": ["trending", "popular-movies", "top-rated", "action-adventure", "sci-fi", "recommended"],
    },
    {
        "id": "avengers-endgame",
        "title": "Avengers: Endgame",
        "search_query": "Avengers Endgame",
        "media_type": "movie",
        "year": 2019,
        "rating": 8.4,
        "runtime": "181 min",
        "language": "English",
        "genres": ["Action", "Adventure", "Sci-Fi"],
        "director": "Anthony Russo, Joe Russo",
        "cast": ["Robert Downey Jr.", "Chris Evans", "Mark Ruffalo", "Scarlett Johansson"],
        "overview": "After the devastating events of Infinity War, the universe is in ruins. With the help of remaining allies, the Avengers assemble once more to reverse Thanos' actions.",
        "poster": "https://image.tmdb.org/t/p/w500/or06FN3Dka5tukK1e9sl16pB3iy.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/7RyHsO4yDXtBv1zUU3mTpHeQ0d5.jpg",
        "trailer_id": "TcMBFSGVi1c",
        "categories": ["popular-movies", "top-rated", "action-adventure", "sci-fi"],
    },
    {
        "id": "the-dark-knight",
        "title": "The Dark Knight",
        "search_query": "The Dark Knight",
        "media_type": "movie",
        "year": 2008,
        "rating": 9.0,
        "runtime": "152 min",
        "language": "English",
        "genres": ["Action", "Crime", "Drama", "Thriller"],
        "director": "Christopher Nolan",
        "cast": ["Christian Bale", "Heath Ledger", "Aaron Eckhart", "Gary Oldman"],
        "overview": "Batman raises the stakes in his war on crime. With the help of Lt. Jim Gordon and District Attorney Harvey Dent, Batman sets out to dismantle the remaining criminal organizations.",
        "poster": "https://image.tmdb.org/t/p/w500/qJ2tW6WMUDux911r6m7haRef0WH.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/dqK9Hag1054tghRQSqLSfrkvQnA.jpg",
        "trailer_id": "EXeTwQWrcwY",
        "categories": ["popular-movies", "top-rated", "action-adventure", "thriller-mystery", "recommended"],
    },
    {
        "id": "inception",
        "title": "Inception",
        "search_query": "Inception",
        "media_type": "movie",
        "year": 2010,
        "rating": 8.8,
        "runtime": "148 min",
        "language": "English",
        "genres": ["Action", "Sci-Fi", "Thriller"],
        "director": "Christopher Nolan",
        "cast": ["Leonardo DiCaprio", "Joseph Gordon-Levitt", "Elliot Page", "Tom Hardy"],
        "overview": "Cobb, a skilled thief who commits corporate espionage by infiltrating the subconscious of his targets, is offered a chance to regain his old life as payment for a task considered impossible.",
        "poster": "https://image.tmdb.org/t/p/w500/oYuLEt3zVCKq57qu2F8dT7NIa6f.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/8ZTVqvKDQ8emSGUEMjsS4yHAwrp.jpg",
        "trailer_id": "YoHD9XEInc0",
        "categories": ["popular-movies", "top-rated", "sci-fi", "thriller-mystery", "action-adventure"],
    },
    {
        "id": "john-wick-chapter-4",
        "title": "John Wick: Chapter 4",
        "search_query": "John Wick Chapter 4",
        "media_type": "movie",
        "year": 2023,
        "rating": 7.8,
        "runtime": "169 min",
        "language": "English",
        "genres": ["Action", "Thriller", "Crime"],
        "director": "Chad Stahelski",
        "cast": ["Keanu Reeves", "Donnie Yen", "Bill Skarsgård", "Laurence Fishburne"],
        "overview": "With the price on his head ever increasing, John Wick uncovers a path to defeating The High Table. But before he can earn his freedom, Wick must face off against a new enemy.",
        "poster": "https://image.tmdb.org/t/p/w500/vZloFAK7NmvMGKE7VkF5UHaz0I.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/h8gHn0OzBoaefsYseUByqsmEDMY.jpg",
        "trailer_id": "qEVUtrk8_B4",
        "categories": ["trending", "latest", "action-adventure", "thriller-mystery"],
    },
    {
        "id": "deadpool-and-wolverine",
        "title": "Deadpool & Wolverine",
        "search_query": "Deadpool and Wolverine",
        "media_type": "movie",
        "year": 2024,
        "rating": 7.7,
        "runtime": "128 min",
        "language": "English",
        "genres": ["Action", "Comedy", "Sci-Fi"],
        "director": "Shawn Levy",
        "cast": ["Ryan Reynolds", "Hugh Jackman", "Emma Corrin", "Matthew Macfadyen"],
        "overview": "A listless Wade Wilson toils away in civilian life with his days as the morally flexible mercenary, Deadpool, behind him. When his homeworld faces an existential threat, Wade must suit up again.",
        "poster": "https://image.tmdb.org/t/p/w500/8cdWjvZQUExUUTzyp4t6EDMubfO.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/yDHYTfA3R0jFYba16jBB1ef8oIt.jpg",
        "trailer_id": "73_1biulkYk",
        "categories": ["trending", "popular-movies", "latest", "recently-added", "action-adventure"],
    },
    {
        "id": "gladiator-ii",
        "title": "Gladiator II",
        "search_query": "Gladiator II",
        "media_type": "movie",
        "year": 2024,
        "rating": 6.8,
        "runtime": "148 min",
        "language": "English",
        "genres": ["Action", "Adventure", "Drama"],
        "director": "Ridley Scott",
        "cast": ["Paul Mescal", "Denzel Washington", "Pedro Pascal", "Connie Nielsen"],
        "overview": "Years after witnessing the death of the revered hero Maximus at the hands of his uncle, Lucius is forced to enter the Colosseum after his home is conquered by the tyrannical Emperors.",
        "poster": "https://image.tmdb.org/t/p/w500/2cxhvwyEwRlysAmRH4iodkvo0z5.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/euYIwmwkmz95mnXvufEmbL6ovhZ.jpg",
        "trailer_id": "4rgYUipGJNo",
        "categories": ["latest", "recently-added", "action-adventure"],
    },
    {
        "id": "blade-runner-2049",
        "title": "Blade Runner 2049",
        "search_query": "Blade Runner 2049",
        "media_type": "movie",
        "year": 2017,
        "rating": 8.0,
        "runtime": "164 min",
        "language": "English",
        "genres": ["Sci-Fi", "Drama", "Mystery"],
        "director": "Denis Villeneuve",
        "cast": ["Ryan Gosling", "Harrison Ford", "Ana de Armas", "Jared Leto"],
        "overview": "Thirty years after the events of the first film, a new blade runner, LAPD Officer K, unearths a long-buried secret that has the potential to plunge what's left of society into chaos.",
        "poster": "https://image.tmdb.org/t/p/w500/gajva2L0rPYkEWjzgFlBXCAVBE5.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/ilRyazdMJwN05exqhwK4tMKBYZs.jpg",
        "trailer_id": "gCcx85zbxz4",
        "categories": ["sci-fi", "thriller-mystery", "recommended"],
    },
    {
        "id": "se7en",
        "title": "Se7en",
        "search_query": "Se7en",
        "media_type": "movie",
        "year": 1995,
        "rating": 8.6,
        "runtime": "127 min",
        "language": "English",
        "genres": ["Crime", "Mystery", "Thriller"],
        "director": "David Fincher",
        "cast": ["Brad Pitt", "Morgan Freeman", "Gwyneth Paltrow", "Kevin Spacey"],
        "overview": "Two detectives, a rookie and a veteran, hunt a serial killer who uses the seven deadly sins as his motives.",
        "poster": "https://image.tmdb.org/t/p/w500/191nKfP0ehp3uIvWqgPbFmI4lv9.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/ba4Bo5p47R92v9b2M7dG2hG2dO3.jpg",
        "trailer_id": "znmZoVkCjpI",
        "categories": ["top-rated", "thriller-mystery"],
    },
    {
        "id": "the-batman",
        "title": "The Batman",
        "search_query": "The Batman",
        "media_type": "movie",
        "year": 2022,
        "rating": 7.8,
        "runtime": "176 min",
        "language": "English",
        "genres": ["Crime", "Mystery", "Thriller", "Action"],
        "director": "Matt Reeves",
        "cast": ["Robert Pattinson", "Zoë Kravitz", "Jeffrey Wright", "Colin Farrell"],
        "overview": "In his second year of fighting crime, Batman uncovers corruption in Gotham City that connects to his own family while facing a serial killer known as the Riddler.",
        "poster": "https://image.tmdb.org/t/p/w500/74xTEgt7R36Fpooo50r9T25onhq.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/b0PlSFdDwbyK0cf5RxwDpaOJQvQ.jpg",
        "trailer_id": "mqqft2x_Aa4",
        "categories": ["popular-movies", "thriller-mystery", "action-adventure"],
    },
    {
        "id": "stranger-things",
        "title": "Stranger Things",
        "search_query": "Stranger Things",
        "media_type": "series",
        "year": 2016,
        "rating": 8.6,
        "runtime": "50 min / ep",
        "seasons": 4,
        "language": "English",
        "genres": ["Sci-Fi", "Mystery", "Drama"],
        "director": "The Duffer Brothers",
        "cast": ["Millie Bobby Brown", "Finn Wolfhard", "Winona Ryder", "David Harbour"],
        "overview": "When a young boy vanishes, a small town uncovers a mystery involving secret experiments, terrifying supernatural forces, and one strange little girl.",
        "poster": "https://image.tmdb.org/t/p/w500/uOOtwVbSr4QDjAGIifLDwpb2Pdl.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/56v2KjBlU4XaOv9rVYEQypROD7P.jpg",
        "trailer_id": "b9EkMc79ZSU",
        "categories": ["trending", "popular-series", "sci-fi", "thriller-mystery", "recently-added"],
    },
    {
        "id": "breaking-bad",
        "title": "Breaking Bad",
        "search_query": "Breaking Bad",
        "media_type": "series",
        "year": 2008,
        "rating": 9.5,
        "runtime": "47 min / ep",
        "seasons": 5,
        "language": "English",
        "genres": ["Drama", "Crime", "Thriller"],
        "director": "Vince Gilligan",
        "cast": ["Bryan Cranston", "Aaron Paul", "Anna Gunn", "Dean Norris"],
        "overview": "A chemistry teacher diagnosed with inoperable lung cancer turns to manufacturing and selling methamphetamine with a former student to secure his family's future.",
        "poster": "https://image.tmdb.org/t/p/w500/ztkUQFLlC19CCMYHW9o1zWhJRNq.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/tsRy63Mu5cu8etL1X7ZLyf7UP1M.jpg",
        "trailer_id": "HhesaQXLuRY",
        "categories": ["popular-series", "top-rated", "thriller-mystery", "recommended"],
    },
    {
        "id": "the-last-of-us",
        "title": "The Last of Us",
        "search_query": "The Last of Us",
        "media_type": "series",
        "year": 2023,
        "rating": 8.6,
        "runtime": "55 min / ep",
        "seasons": 2,
        "language": "English",
        "genres": ["Drama", "Action", "Adventure", "Sci-Fi"],
        "director": "Craig Mazin, Neil Druckmann",
        "cast": ["Pedro Pascal", "Bella Ramsey", "Gabriel Luna", "Anna Torv"],
        "overview": "Twenty years after modern civilization has been destroyed, Joel, a hardened survivor, is hired to smuggle Ellie, a 14-year-old girl, out of an oppressive quarantine zone.",
        "poster": "https://image.tmdb.org/t/p/w500/uKvVjHNqB5VmOrdxqAt2F7J78ED.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/uDgy6hyPd82kOHh6I95FLtLnj6p.jpg",
        "trailer_id": "uLtkt8BonwM",
        "categories": ["trending", "popular-series", "latest", "action-adventure", "recently-added"],
    },
    {
        "id": "house-of-the-dragon",
        "title": "House of the Dragon",
        "search_query": "House of the Dragon",
        "media_type": "series",
        "year": 2022,
        "rating": 8.4,
        "runtime": "60 min / ep",
        "seasons": 2,
        "language": "English",
        "genres": ["Action", "Adventure", "Drama", "Fantasy"],
        "director": "Ryan Condal, George R. R. Martin",
        "cast": ["Matt Smith", "Emma D'Arcy", "Olivia Cooke", "Paddy Considine"],
        "overview": "The Targaryen dynasty is at the absolute apex of its power, with more than 15 dragons under their yoke. Most empires crumble from such heights.",
        "poster": "https://image.tmdb.org/t/p/w500/t9XkeE7HzOsdQcDDDapDYh8Rrmt.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/etj8E2o0Bud0HkONVQPjyCkIvpv.jpg",
        "trailer_id": "DotnJ7tTA34",
        "categories": ["popular-series", "latest", "action-adventure", "recently-added"],
    },
    {
        "id": "severance",
        "title": "Severance",
        "search_query": "Severance",
        "media_type": "series",
        "year": 2022,
        "rating": 8.7,
        "runtime": "50 min / ep",
        "seasons": 2,
        "language": "English",
        "genres": ["Drama", "Mystery", "Sci-Fi", "Thriller"],
        "director": "Dan Erickson, Ben Stiller",
        "cast": ["Adam Scott", "Zach Cherry", "Britt Lower", "Tramell Tillman"],
        "overview": "Mark leads a team of office workers whose memories have been surgically divided between their work and personal lives.",
        "poster": "https://image.tmdb.org/t/p/w500/pPHpeI2X1qEd1CS1SeyrdhZ4qnT.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/ixgFmffmJOssAgSSfqPRaL1m47l.jpg",
        "trailer_id": "xEQP4VVuyrY",
        "categories": ["popular-series", "top-rated", "sci-fi", "thriller-mystery", "recommended"],
    },
    {
        "id": "fallout",
        "title": "Fallout",
        "search_query": "Fallout",
        "media_type": "series",
        "year": 2024,
        "rating": 8.3,
        "runtime": "58 min / ep",
        "seasons": 1,
        "language": "English",
        "genres": ["Action", "Adventure", "Sci-Fi"],
        "director": "Geneva Robertson-Dworet, Graham Wagner",
        "cast": ["Ella Purnell", "Aaron Moten", "Walton Goggins", "Kyle MacLachlan"],
        "overview": "In a future, post-apocalyptic Los Angeles brought about by nuclear decimation, citizens must live in underground bunkers to protect themselves from radiation, mutants, and bandits.",
        "poster": "https://image.tmdb.org/t/p/w500/AnsSKR9LuK0T9bAOcPVA3PUvyWj.jpg",
        "backdrop": "https://image.tmdb.org/t/p/original/431R9X3n5p6L4X0w7Q13i62L7hJ.jpg",
        "trailer_id": "V-mugKDQDlg",
        "categories": ["trending", "popular-series", "latest", "sci-fi", "action-adventure", "recently-added"],
    },
]


def get_catalog_sections() -> dict[str, list[dict[str, Any]]]:
    """Group catalog items into curated homepage & discovery sections."""
    sections: dict[str, list[dict[str, Any]]] = {
        "hero": [],
        "trending": [],
        "popular-movies": [],
        "latest": [],
        "top-rated": [],
        "popular-series": [],
        "recently-added": [],
        "action-adventure": [],
        "sci-fi": [],
        "thriller-mystery": [],
        "recommended": [],
    }
    for item in CATALOG_ITEMS:
        for cat in item.get("categories", []):
            if cat in sections:
                sections[cat].append(item)
    return sections


def filter_catalog(
    *,
    query: str = "",
    media_type: str = "all",
    genre: str = "all",
    year: str = "all",
    language: str = "all",
    sort: str = "popular",
) -> list[dict[str, Any]]:
    """Filter and sort catalog items by query, media_type, genre, year, and language."""
    q = str(query or "").strip().lower()
    mtype = str(media_type or "all").strip().lower()
    g = str(genre or "all").strip().lower()
    y = str(year or "all").strip()
    lang = str(language or "all").strip().lower()

    results = []
    for item in CATALOG_ITEMS:
        if mtype in ("movie", "series") and item.get("media_type") != mtype:
            continue
        if g != "all":
            item_genres = [x.lower() for x in item.get("genres", [])]
            if not any(g in ig for ig in item_genres):
                continue
        if y != "all":
            if y == "2020s" and (item.get("year") or 0) < 2020:
                continue
            elif y == "2010s" and not (2010 <= (item.get("year") or 0) <= 2019):
                continue
            elif y == "classic" and (item.get("year") or 0) >= 2010:
                continue
            elif y.isdigit() and str(item.get("year")) != y:
                continue
        if lang != "all" and (item.get("language") or "").lower() != lang:
            continue
        if q:
            haystack = " ".join([
                item.get("title", ""),
                item.get("director", ""),
                " ".join(item.get("cast", [])),
                " ".join(item.get("genres", [])),
                str(item.get("year", "")),
                item.get("overview", ""),
            ]).lower()
            if q not in haystack:
                continue
        results.append(item)

    if sort == "rating":
        results.sort(key=lambda x: x.get("rating") or 0, reverse=True)
    elif sort == "newest":
        results.sort(key=lambda x: x.get("year") or 0, reverse=True)
    elif sort == "title":
        results.sort(key=lambda x: x.get("title") or "")
    return results


def find_catalog_item(title_or_id: str) -> Optional[dict[str, Any]]:
    """Find a catalog item by id or title (case-insensitive)."""
    needle = str(title_or_id or "").strip().lower()
    if not needle:
        return None
    for item in CATALOG_ITEMS:
        if item["id"].lower() == needle or item["title"].lower() == needle or item["search_query"].lower() == needle:
            return item
    return None
