# INFOJOY — Performance and Scalability Report

**Date:** 2026-12-25
**Environment:** Windows, Python 3.14.5 (`.venv`), Flask 3.1.3 test client (`ThreadPoolExecutor`, max 64 workers)

## 1. Local Concurrency Benchmark (Simulated Web / API Requests)

Routes cycled: `/`, `/features`, `/about`, `/health`, `/api/health`, `/downloads`, `/api/download_jobs`.

| Concurrent Requests (`n`) | HTTP 200 | Wall Time | Avg Latency | p95 Latency | Max Latency |
| ---: | ---: | ---: | ---: | ---: | ---: |
| `10` | `10/10` | `335.4 ms` | `142.65 ms` | `186.80 ms` | `186.90 ms` |
| `50` | `50/50` | `177.6 ms` | `43.92 ms` | `123.60 ms` | `132.14 ms` |
| `100` | `100/100` | `360.0 ms` | `67.41 ms` | `209.78 ms` | `230.89 ms` |
| `250` | `250/250` | `1029.3 ms` | `133.19 ms` | `453.02 ms` | `595.06 ms` |

*Note: `n=10` includes first cold Jinja template compilation. All `410` total requests returned HTTP `200` with zero errors.*

## 2. Important Distinction: Web Requests vs. Simultaneous Video Downloads

- The table above measures **in-process simulated HTTP requests** for HTML/JSON endpoints — **not** 250 simultaneous video downloads.
- Actual server-side video downloads are intentionally capped by `INFOJOY_MAX_CONCURRENT_DOWNLOADS` (default `24`) and tested up to **20 simultaneous mock-server downloads** in `tests/test_downloads.py`.
- We do **not** claim support for 1,000 real simultaneous video downloads without distributed worker infrastructure and realistic load testing.

## 3. Optimizations Implemented

- Pre-rendered, pre-gzipped static HTML caching for `/`, `/features`, and `/about`.
- Stage 1 / Stage 3 LRU+TTL caching and singleflight deduplication in `processing_unit.py`.
- `/api/suggestions` reads cached titles before hitting TMDB; frontend debounces `220ms` and cancels stale requests with `AbortController`.
- `app.js` health polling backs off to `60s` in background tabs.
- `movie_details.html` halts polling immediately on `403`/`404`/`410`.
- Duplicate active download job requests are coalesced to the existing job ID.
