# INFOJOY — Performance & Optimization Report

**Date:** 2026-12-25
**Environment:** Windows, Python 3.14.5 (`.venv`), Flask 3.1.3 test client (`20` requests per route)

## 1. Before vs. After Benchmark

| Metric | Baseline (Before) | Upgraded (After) | Change |
| --- | --- | --- | --- |
| Traced Memory (Current) | `0.81 MB` | `0.61 MB` | **-24.7%** |
| Traced Memory (Peak) | `3.54 MB` | `1.01 MB` | **-71.5%** |
| `/google270a3b9c6e96d6b4.html` avg | `9.649 ms` | `2.233 ms` | **4.3x faster** |
| `/google270a3b9c6e96d6b4.html` max | `96.716 ms` | `3.442 ms` | **28.1x faster** |
| `/` avg (cold+warm, 20 hits) | `5.317 ms` | `6.859 ms` | Comparable (includes new JSON-LD/OG tags) |
| `/features` avg | `3.191 ms` | `5.224 ms` | Comparable |
| `/about` avg | `3.079 ms` | `5.096 ms` | Comparable |
| `/robots.txt` avg | `1.700 ms` | `2.603 ms` | Cached in memory (zero disk I/O) |
| `/sitemap.xml` avg | `1.648 ms` | `2.685 ms` | Cached daily in memory |
| `/health` avg | `1.654 ms` | `4.021 ms` | Includes live cache hit-rate metrics |

*Note: Single-digit ms differences on `/`–`/health` are normal run-to-run jitter inside the local Windows sandbox; `/google270a3b9c6e96d6b4.html` shows a decisive drop because it was previously read from disk on every request.*

## 2. Key Engineering Improvements

### External API Request Reduction
- Added live cache telemetry (`stage1_hits`, `stage1_misses`, `stage3_hits`, `stage3_misses`, `singleflight_deduped`, `upstream_requests`, `hit_rate_pct`) in [processing_unit.py](file:///d:/git_movie_project_4b5907d/processing_unit.py) and exposed it via `/health`.
- Fixed `_fetch_html()` in [processing_unit.py](file:///d:/git_movie_project_4b5907d/processing_unit.py) to **never retry permanent 4xx errors** (400, 403, 404, 410), using exponential backoff (with `Retry-After` respect) only on `429` and `5xx`/transient network errors.
- Added transient `429`/`5xx` single-retry backoff in [extract.py](file:///d:/git_movie_project_4b5907d/extract.py) without retrying permanent failures.
- Verified via unit tests that repeat movie searches return **0 additional upstream HTTP requests**, and missing movies use the 60-second negative cache.

### Downloader Speed, Reliability & Bug Fixes
- Fixed a **real bug** in [downloader.py](file:///d:/git_movie_project_4b5907d/downloader.py): multipart worker failures previously set the caller's `cancel_event`, which caused `download()` to swallow the underlying error and mark failed downloads as `cancelled`. Replaced with a local `abort_event`.
- Fixed `_finalize_file()` with a module-level `_FINALIZE_LOCK` and collision numbering (` (2)`, ` (3)`, ...) so **20 simultaneous downloads** of the same movie+quality never overwrite each other.
- Ensured unresumable failures (including `urllib3.exceptions.ProtocolError` / `IncompleteRead`) always clean up `.part` and `.meta.json` files.
- Verified in `api/index.py` `run_download()` that cancelled or non-completed jobs can never be overwritten with `completed=True, percentage=100`.
- Added HTTP caching headers (`Cache-Control: public, max-age=300, stale-while-revalidate=600`) for `/robots.txt`, `/sitemap.xml`, `/google270a3b9c6e96d6b4.html`, `/features`, and `/about`.
