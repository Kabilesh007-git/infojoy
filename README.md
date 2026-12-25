# INFOJOY — Movie Discovery & Multi-Stream Downloader

INFOJOY is a fast, stateless-ready web application for discovering movies, fetching high-resolution posters/metadata, selecting video quality, and downloading files via either a browser-compatible chunked proxy or a 16-stream local turbo downloader.

It is engineered to run both on **Vercel Serverless** and on **dedicated servers (Linux/Windows)** capable of handling **100+ concurrent users**.

---

## Languages, Frameworks & Libraries Used

| Layer | Technology | Purpose |
| :--- | :--- | :--- |
| **Backend Language** | Python `3.12+` | Core server, scraping, caching, concurrency, and downloading |
| **Web Framework** | Flask `>=3.0.0` | Routing, Jinja2 templating, JSON APIs, signed state tokens |
| **Frontend Markup** | HTML5 (Jinja2 templates) | Pages (`index.html`, `index1.html`, `movie_details.html`, `downloads.html`, `about.html`, `features.html`) |
| **Frontend Styling** | CSS3 | Responsive dark cinema UI (`style.css`, `style1.css`, `style3.css`, `downloads.css`) |
| **Frontend Scripting** | Vanilla JavaScript (ES6+) | Async `fetch()` calls, quality selection, chunked Range downloads, live progress polling |
| **Async HTTP** | `aiohttp >=3.9.0` | Parallel URL probing during movie discovery (`dow_process.py`) |
| **Sync HTTP & Pooling** | `requests >=2.31.0` | Keep-alive pooled sessions for page scraping, TMDB lookups, proxy chunks, and downloads |
| **HTML Parsing** | `beautifulsoup4 >=4.12.0` + `lxml >=5.0.0` | Fast DOM extraction (5–10× faster with `lxml` than stdlib `html.parser`) |
| **Stateless Security** | `itsdangerous` (`URLSafeTimedSerializer`) | Compressed, cryptographically signed movie/quality state tokens |
| **Production WSGI** | `gunicorn >=22.0.0` (Linux/macOS) / `waitress >=3.0.0` (Windows) | Multi-worker / multi-thread serving for 100+ concurrent users |
| **Deployment** | Vercel (`vercel.json`) | Serverless deployment with static asset caching and 60s max duration |

---

## External Sources Used

| Source | Base URL / Host | What It Provides |
| :--- | :--- | :--- |
| **Moviesda** | `https://moviesda37.com/` | Movie page discovery (probing year + URL slug tails), available quality links, and file metadata (`processing_unit.py`, `dow_process.py`) |
| **Moviespage / Downloadpage** | `download.moviespage.xyz` → `movies.downloadpage.xyz` | Intermediate mirror pages rewritten from `/file/` to `/page/` to resolve the final direct `.mp4` link (`processing_unit.py`) |
| **TMDB (The Movie Database)** | `https://www.themoviedb.org` | High-resolution posters, wide backdrops (`bg_poster`), plot overview, user score rating, runtime, genres, and release date (`extract.py`) |

> **Note:** Source fallback posters from Moviesda are used automatically if TMDB does not return a match or is temporarily unreachable.

---

## Problems That Occur & How to Solve Them

### 1. Cross-user data mixing (race conditions) under concurrent traffic
- **Problem:** Previously, global variables (`current_data`, `base_data`, `download_status`) were shared across all requests. When two or more users searched at the same time, one user's search cleared or overwrote another user's movie session and download status.
- **Solution:**
  - `downdload_process()` is now completely request-isolated and returns `(data, counts)` directly.
  - `/select_quality` and `/start_download` always restore state from the client's signed stateless token (`movie_token` / `details_token`) first instead of relying on global state.
  - Searches no longer reset `download_status`.

### 2. Upstream IP ban / socket exhaustion when 100+ users search at once
- **Problem:** Each search previously opened up to 60 simultaneous `aiohttp` connections. If 100 users searched at once, the server attempted up to **6,000 concurrent connections** to `moviesda37.com`.
- **Solution:**
  - Per-search concurrency is capped and configurable (`INFOJOY_SEARCH_CONCURRENCY`, default `20`).
  - A process-wide `BoundedSemaphore` (`INFOJOY_MAX_CONCURRENT_SEARCHES`, default `16`) limits active discovery scans per worker.
  - **Singleflight request coalescing** in `processing_unit.py` ensures that if 50 users search the same movie simultaneously, only **1** request hits upstream while the other 49 wait for and share the cached result.

### 3. TMDB returns `403 Forbidden` or blocks scraping
- **Problem:** TMDB's gateway challenges browser-like `User-Agent` headers with a JS check (`X-Gateway-Pass`).
- **Solution:**
  - `extract.py` keeps the default `python-requests` `User-Agent` on the primary request and retries once with `curl/8.7.1` on `403`.
  - Successful lookups are cached for 1 hour (`INFOJOY_TMDB_CACHE_TTL`), and failed/missing lookups are **negative-cached for 60 seconds** so repeated searches don't stall waiting for TMDB.

### 4. CORS errors when downloading video directly in the browser
- **Problem:** Third-party video hosts often block cross-origin browser `fetch()` requests with Range headers.
- **Solution:**
  - `/web_stream_chunk` acts as a signed, same-origin HTTP Range chunk proxy using a pooled `requests.Session`.
  - Each chunk is capped at `3 MB` (`PROXY_MAX_CHUNK_BYTES`) to stay safely under Vercel's `4.5 MB` serverless payload limit.
  - SSRF protection (`_is_safe_proxy_url`) blocks private, loopback, link-local, and cloud metadata IPs.
  - A concurrency gate (`INFOJOY_MAX_PROXY_CONCURRENCY`, default `32`) prevents proxy traffic from starving normal page requests.

### 5. Moviesda domain changes, timeouts, or "Movie not found"
- **Problem:** Mirror domains periodically rotate (e.g., `moviesda37.com` changing number), or older/unofficial titles use different URL slugs or time out.
- **Solution:**
  - Update `self.base_url` in `processing_unit.py` (and the `__main__` example in `dow_process.py`) if the source domain rotates.
  - Check outbound internet access from the server and verify whether the source site is reachable in your region.
  - Missing titles are negative-cached for 60 seconds; wait a minute before retrying after fixing network/domain issues.

### 6. Flask development server crashes or slows down with many users
- **Problem:** Running `app.run(debug=True)` is only for local development and cannot safely handle 100+ concurrent users.
- **Solution:**
  - Run via **Gunicorn** on Linux/macOS or **Waitress** on Windows using `wsgi.py` (commands below).
  - Running `python api/index.py` with `FLASK_DEBUG=0` (the default) automatically uses Waitress when installed.

### 7. Vercel serverless limitations (read-only disk, 60s timeout, cold starts)
- **Problem:** Server-side disk downloads to `~/Downloads/Infojoy` cannot persist on Vercel, and cold starts don't share in-memory globals.
- **Solution:**
  - On Vercel (`VERCEL=1`), the app automatically switches to **Direct / Chunked Proxy Download** mode so files save directly to the user's device.
  - All stage data travels in compressed, signed stateless tokens (`itsdangerous`), so any serverless instance can handle the next step.
  - `vercel.json` configures `maxDuration: 60` and aggressive caching for `/static/*` assets.

### 8. HTTP `429 Too Many Requests` or `503 Server proxy is busy`
- **Problem:** A single IP spamming searches or chunk requests can saturate the server.
- **Solution:**
  - Per-IP sliding-window rate limiting protects `/downdload`, `/select_quality`, and `/web_stream_chunk` with `Retry-After` headers.
  - For trusted high-traffic reverse proxies or shared campus/office NAT IPs, increase `INFOJOY_RATE_LIMIT_SEARCH` and `INFOJOY_RATE_LIMIT_PROXY` via environment variables.

### 9. Slow HTML parsing or high memory usage
- **Problem:** Using Python's built-in `html.parser` is significantly slower than C-based parsing, and unbounded caches leak memory over time.
- **Solution:**
  - `lxml` is installed and automatically selected when available.
  - All caches use bounded `collections.OrderedDict` LRU + TTL eviction (`INFOJOY_CACHE_MAX_ENTRIES`, default `512`).
  - Responses ≥ 1 KB (HTML, CSS, JS, JSON, XML, SVG) are automatically **gzip-compressed** by Flask `@app.after_request` when supported by the client.

### 10. Expired or invalid session token ("Movie session expired")
- **Problem:** Tokens expire after 4 hours (`STATE_MAX_AGE`) or become invalid if `FLASK_SECRET_KEY` changes between restarts or differs across multiple server workers.
- **Solution:**
  - Always set a strong, consistent `FLASK_SECRET_KEY` environment variable across all workers/instances in production.

---

## Scaling Architecture for 100+ Concurrent Users

The following mechanisms work together to keep latency low and memory bounded under heavy load:

1. **Zero shared mutable search state** — Every search and quality selection is request-isolated via signed stateless tokens.
2. **O(1) LRU + TTL caches** — Separate bounded caches for Stage 1 movie discovery (`10 min`), Stage 3 final links (`10 min`), TMDB search/results (`1 hour`), and negative hits (`60 sec`).
3. **Singleflight request coalescing** — Identical concurrent searches collapse into a single upstream request.
4. **Shared bounded I/O thread pool** — Reuses `INFOJOY_TMDB_WORKERS` (default `16`) threads instead of spawning new threads per request.
5. **Bounded upstream concurrency** — Global semaphore caps active discovery scans (`16`) and proxy transfers (`32`).
6. **HTTP keep-alive connection pooling** — Thread-local `requests.Session` pools reuse TLS connections for Moviesda, TMDB, and `/web_stream_chunk`.
7. **Per-IP sliding-window rate limiting** — Automatically prunes stale entries so memory never grows unbounded.
8. **Gzip compression & Cache-Control headers** — Cuts HTML/JSON payload sizes by ~60–80% and caches `/static/*`, `/features`, and `/about`.
9. **Production WSGI entry point (`wsgi.py`)** — Multi-worker Gunicorn or multi-thread Waitress serving.
10. **Live health metrics** — `GET /health` reports environment, cache occupancy, in-flight lookups, and configured concurrency/rate limits.

---

## Running Locally & In Production

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Set environment variables (recommended for production)
```bash
export FLASK_SECRET_KEY="replace-with-a-long-random-secret"
```

### 3. Run in production (100+ users)

**Linux / macOS / Docker (Gunicorn):**
```bash
gunicorn -w 4 --threads 8 -b 0.0.0.0:5000 --timeout 60 wsgi:app
```
> Gives `4 × 8 = 32` concurrent request threads per instance; scale behind Nginx/Cloudflare for even higher concurrency.

**Windows (Waitress):**
```powershell
waitress-serve --host=0.0.0.0 --port=5000 --threads=32 wsgi:app
```
> Or simply run `python api/index.py` (uses Waitress automatically when `FLASK_DEBUG` is not `1`).

**Local development (auto-reload):**
```powershell
$env:FLASK_DEBUG="1"
python api/index.py
```

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `FLASK_SECRET_KEY` | Ephemeral random hex (dev only) | Secret key for signing stateless tokens & session cookies (required in production; set `INFOJOY_REQUIRE_SECRET_KEY=1` to enforce) |
| `FLASK_DEBUG` | `0` | Set to `1` only for local debugging |
| `PORT` | `5000` | Port for `python api/index.py` |
| `INFOJOY_WAITRESS_THREADS` | `64` | Thread count when running via Waitress |
| `INFOJOY_SITE_URL` | `https://infojoy.vercel.app` | Canonical site URL for SEO (`robots.txt`, `sitemap.xml`) |
| `GOOGLE_SITE_VERIFICATION` | `""` | Optional Google Search Console verification meta tag |
| `INFOJOY_DOWNLOAD_DIR` | `~/Downloads/Infojoy` | Custom download directory for local turbo downloads |
| `INFOJOY_DOWNLOAD_WORKERS` | `8` | Parallel download streams for local `MovieDownloader` (adaptive by file size) |
| `INFOJOY_SEARCH_CONCURRENCY` | `20` | Max parallel `aiohttp` probes per movie search (`4–40`) |
| `INFOJOY_MAX_CONCURRENT_SEARCHES` | `16` | Max simultaneous upstream discovery scans per worker |
| `INFOJOY_SEARCH_GATE_TIMEOUT` | `15` | Seconds a search waits for a concurrency slot before failing fast |
| `INFOJOY_TMDB_WORKERS` | `16` | Size of the shared background I/O thread pool |
| `INFOJOY_CACHE_TTL` | `600` | Stage 1 & Stage 3 cache TTL in seconds |
| `INFOJOY_TMDB_CACHE_TTL` | `3600` | TMDB cache TTL in seconds |
| `INFOJOY_CACHE_MAX_ENTRIES` | `512` | Max entries per LRU cache |
| `INFOJOY_RATE_LIMIT_SEARCH` | `30` | Max `/downdload` + `/select_quality` requests per minute per IP |
| `INFOJOY_RATE_LIMIT_PROXY` | `120` | Max `/web_stream_chunk` requests per minute per IP |
| `INFOJOY_MAX_PROXY_CONCURRENCY` | `32` | Max simultaneous `/web_stream_chunk` upstream transfers per worker |

---

## Key Endpoints

| Route | Method | Purpose |
| :--- | :--- | :--- |
| `/` | `GET` | Home search page |
| `/features` | `GET` | Features page (cached) |
| `/about` | `GET` | About page (cached) |
| `/downdload` | `POST` | Search movie & return available qualities + signed `movie_token` |
| `/select_quality` | `POST` | Resolve selected quality link & return signed `details_token` |
| `/movie_details` | `GET` | Movie metadata, poster, backdrop, and download options |
| `/web_stream_chunk` | `GET` | Signed, bounded HTTP Range chunk proxy (CORS workaround) |
| `/start_download` | `POST` | Start local 16-stream turbo download (non-Vercel) |
| `/cancel_download` | `POST` | Cancel active local download |
| `/download_status` | `GET` | Live download progress JSON |
| `/downloads` | `GET` | Local downloads manager |
| `/health` | `GET` | Health, cache stats, and active limit info |
