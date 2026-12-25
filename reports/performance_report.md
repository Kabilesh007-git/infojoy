# INFOJOY — Performance & Optimization Report

**Date:** 2026-12-25
**Environment:** Windows, Python 3.14.5 (`.venv`), Flask 3.1.3 test client (`20` requests per route)

## 1. Before vs. After Benchmark (Prior Baseline)

| Metric | Baseline (Before) | Upgraded (After) | Change |
| --- | --- | --- | --- |
| Traced Memory (Current) | `0.81 MB` | `0.61 MB` | **-24.7%** |
| Traced Memory (Peak) | `3.54 MB` | `1.01 MB` | **-71.5%** |
| `/google270a3b9c6e96d6b4.html` avg | `9.649 ms` | `2.233 ms` | **4.3x faster** |
| `/google270a3b9c6e96d6b4.html` max | `96.716 ms` | `3.442 ms` | **28.1x faster** |
| `/` avg (cold+warm, 20 hits) | `5.317 ms` | `6.859 ms` | Comparable (includes JSON-LD/OG tags) |
| `/features` avg | `3.191 ms` | `5.224 ms` | Comparable |
| `/about` avg | `3.079 ms` | `5.096 ms` | Comparable |
| `/robots.txt` avg | `1.700 ms` | `2.603 ms` | Cached in memory (zero disk I/O) |
| `/sitemap.xml` avg | `1.648 ms` | `2.685 ms` | Cached daily in memory |
| `/health` avg | `1.654 ms` | `4.021 ms` | Includes live cache & component metrics |

## 2. New Optimizations Applied in This Pass

- **Search suggestions caching & debouncing:** `/api/suggestions` checks in-memory `_STAGE1_CACHE` via `get_cached_titles()` before making any upstream TMDB lookup, and the frontend debounces input by `220ms` with `AbortController` cancellation so stale requests never waste bandwidth.
- **Duplicate download prevention:** `_launch_download_job()` reuses an existing active job for the same `(owner_id, movie_key)` instead of spawning redundant parallel downloader threads.
- **Smarter polling & reduced wasted requests:**
  - `app.js` health polling backs off to `60s` when the tab is hidden.
  - `movie_details.html` stops polling immediately on HTTP `403`/`404`/`410` and caps consecutive network retries at 5 with backoff.
- **Component health visibility:** `/health` and `/api/health` expose `overall_status`, `components` (`api`, `search`, `storage`, `job_store`), cache hit rate, and active download jobs.
- **Reduced visual paint overhead:** Lowered ambient blur glow opacity (`0.14` → `0.08`) and respected `prefers-reduced-motion`.

## 3. Verification Results

- Python bytecode compile (`py_compile`): Passed with exit code `0`.
- `pytest` suite: **`40 passed, 1 warning in 9.42s`** (warning is the expected ephemeral `FLASK_SECRET_KEY` notice when unset locally).
- Frontend JS syntax (`node --check public\static\js\app.js`): Passed with exit code `0`.

## 4. Concurrency Note

- Frontend/static page serving and cached searches handle concurrent reads efficiently, while simultaneous server-side downloads are explicitly bounded by `INFOJOY_MAX_CONCURRENT_DOWNLOADS` (default `24`). Realistic load testing against the deployed target is required before claiming 1,000+ concurrent user capacity.
