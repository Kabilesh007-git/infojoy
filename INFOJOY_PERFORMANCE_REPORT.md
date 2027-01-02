# INFOJOY Performance, Scalability & Security Report

**Date:** 2027-01-02  
**Audit Companion:** `INFOJOY_ARCHITECTURE_AUDIT.md`

---

## 1. Original Problems

1. **Process-Local State & TOCTOU Race Conditions:** `_download_jobs`, `_watermark_jobs`, and `_RATE_BUCKETS` lived in process-local Python dicts. `_launch_download_job()` released `_jobs_registry_lock` between local deduplication, `JobStore` lookup, and job insertion, allowing duplicate concurrent jobs.
2. **Unbounded Threads & Watermark Memory Leak:** Download and watermark jobs spawned raw `threading.Thread` instances without a bounded worker pool. `_watermark_jobs` had no TTL pruning, no concurrency limits, and no rate limiting.
3. **Database Serialization Bottleneck:** `UserStore` opened and closed a new `sqlite3.connect()` on every call and serialized all reads and writes behind a single global `threading.Lock` without SQLite WAL mode.
4. **API & Frontend Polling Overhead:** `/api/discover` returned unpaginated results; `_snapshot_job_status()` ran `_STORAGE.exists()` on every completed job per poll; `app.js` polled `/api/health` without exponential backoff or visibility throttling; `download-manager.js` ran a permanent 500ms `setInterval` even when idle.
5. **Security & Error Handling Gaps:** Cross-origin mutating requests to download/watermark endpoints lacked `Origin`/`Referer` verification; auth endpoints (`/api/auth/login`, `/api/auth/register`) lacked rate limiting; `PERMANENT_SESSION_LIFETIME` was unbounded (31 days); error handlers were missing for `400`, `401`, `403`, `408`, `502`, `503`, `504`.
6. **Baseline Test Failures:** 2 of 152 existing tests in `tests/test_download_integration.py` failed due to unpatched `processing_unit.validate_safe_url` and per-owner storage subdirectory assertions.

---

## 2. Root Causes

- **Lock & Connection Contention:** Opening a fresh SQLite connection per request and holding a single Python lock for reads caused unnecessary thread blocking.
- **Unbounded Concurrency & Missing Pruning:** Lack of `ThreadPoolExecutor` bounds and missing TTL cleanup on `_watermark_jobs` and `RedisJobStore` owner sorted sets risked memory/handle growth under sustained traffic.
- **Missing Backoff & Abort Signals:** Fixed-interval frontend polling and uncancelled suggestion fetches wasted bandwidth and server threads during transient failures or rapid typing.

---

## 3. Files Modified

- `INFOJOY_ARCHITECTURE_AUDIT.md` (created — Phase 1 audit report)
- `job_store.py` (Redis `ConnectionPool`, stale-key pruning in `list_owner_snapshots()`, atomic `claim_active_key()` / `release_active_key()`, health latency metrics)
- `user_store.py` (SQLite WAL mode, `busy_timeout=5000`, `synchronous=NORMAL`, thread-local connection reuse, lock-free concurrent reads, indexes, `health()`)
- `api/index.py` (bounded `ThreadPoolExecutor`s for downloads & watermarks, atomic active-key claim/release, watermark TTL pruning & limits, per-request `_current_user()` caching, cached `file_available`, paginated `/api/discover`, auth & watermark rate limits, same-origin CSRF check, `PERMANENT_SESSION_LIFETIME`, structured error handlers `400/401/403/404/408/429/500/502/503/504`, enhanced `/health` & `/api/health` with DB/worker/latency metrics)
- `public/static/js/app.js` (exponential backoff on `/api/health` failures, visibility-change throttling, in-flight guard)
- `public/static/js/download-manager.js` (idle-aware elapsed timer, `AbortController` + exponential backoff in `pollLocal()`)
- `templates/index.html` & `templates/catalog.html` (`AbortController` cancellation of obsolete `/api/suggestions` requests + delegated suggestion click handling)
- `tests/test_download_integration.py` (patched `processing_unit.validate_safe_url` and verified owner-isolated `/download_file/` delivery)
- `tests/test_scalability_and_isolation.py` (created — unit & integration tests for atomic `JobStore`, concurrent `UserStore`, pagination, health metrics, cross-origin rejection, error handlers)
- `tests/load_test.py` (added `25` concurrent users tier to match `10, 25, 50, 100, 250, 500, 1000`)
- `INFOJOY_PERFORMANCE_REPORT.md` (created — this report)

---

## 4. Architecture Improvements

- **Atomic Job Deduplication:** `BaseJobStore.claim_active_key()` / `release_active_key()` uses `SET NX EX` + Lua compare-and-delete in `RedisJobStore` and lock-protected maps in `InMemoryJobStore` to prevent duplicate concurrent downloads per `(owner_id, content_key)`.
- **Bounded Background Worker Pools:** `_DOWNLOAD_EXECUTOR` (`_MAX_CONCURRENT_DOWNLOADS`) and `_WATERMARK_EXECUTOR` (`_MAX_CONCURRENT_WATERMARKS`) replace unbounded `threading.Thread` spawning.
- **SQLite WAL + Connection Reuse:** `UserStore` uses thread-local connections with `PRAGMA journal_mode=WAL`, allowing concurrent reads without blocking on the write lock.

---

## 5. Performance Improvements

- **Paginated `/api/discover`:** Supports `page` and `per_page` (default 48, max 100) while remaining backward-compatible (`count`, `items`, `total`, `total_pages`).
- **Reduced Stat I/O:** `_snapshot_job_status()` caches `file_available` on completed jobs instead of calling `_STORAGE.exists()` on every status poll (invalidated on `/delete_file`).
- **Per-Request User Caching:** `_current_user()` caches the lookup on `flask.g._cached_user`.
- **Frontend Efficiency:** `app.js` applies exponential backoff (up to 240s) and 15s visibility throttling; `download-manager.js` stops its 500ms timer when idle and uses `AbortController` + exponential backoff on poll errors; search inputs abort stale `/api/suggestions` requests.

---

## 6. Security Improvements

- **Cross-Origin Mutation Protection:** `_enforce_csrf()` validates `Origin`/`Referer` host match on all non-safe HTTP methods (`POST`, `PUT`, `DELETE`, `PATCH`), returning HTTP `403` on cross-origin mutations, in addition to `X-CSRF-Token` on `/api/auth/`, `/api/user/`, and `/api/session/`.
- **Auth & Watermark Rate Limiting:** Added sliding-window rate limits on `/api/auth/login`, `/api/auth/register` (`_RATE_LIMIT_AUTH=15/min`), and `/api/watermark/process` (`_RATE_LIMIT_WATERMARK=10/min`).
- **Session Hardening:** Configured `SESSION_COOKIE_NAME="infojoy_session"` and bounded `PERMANENT_SESSION_LIFETIME` (default 24 hours via `INFOJOY_SESSION_TTL_HOURS`).
- **Structured Error Handling:** Added handlers for `400`, `401`, `403`, `404`, `408`, `429`, `500`, `502`, `503`, and `504` without leaking stack traces or internal server details.

---

## 7. Tests Executed

1. **Python Compilation Check:** `python3 -m py_compile` on all modified Python modules and test files.
2. **Full Unit & Integration Suite:** `PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py`.
3. **Progressive Concurrency Load Test:** `PYTHONPATH=.venv/Lib/site-packages python3 tests/load_test.py` (Waitress WSGI server, `127.0.0.1:5055`, tiers `10, 25, 50, 100, 250, 500, 1000` concurrent virtual users against `/`, `/features`, `/about`, `/robots.txt`, `/sitemap.xml`, `/health`).

---

## 8. Test Results

- **Compilation Check (`py_compile`):** Passed (`PY_COMPILE_OK`).
- **Pytest Suite:** **158 passed, 0 failed** in `62.75s`.
  - Includes all existing unit, pipeline, multi-user isolation, watermark, discovery, and download integration tests, plus 6 new tests in `tests/test_scalability_and_isolation.py`.

---

## 9. Remaining Problems & Deployment Considerations

1. **Vercel Serverless Ephemerality:** Vercel functions have a 60s `maxDuration` and ephemeral `/tmp` storage. Multi-instance state sharing on Vercel requires configuring external **Redis** (`INFOJOY_REDIS_URL`) and **S3-compatible object storage** (`INFOJOY_S3_BUCKET`, etc.) plus a persistent `FLASK_SECRET_KEY`.
2. **Local SQLite & Rate Limiter Scope:** `UserStore` uses SQLite (ideal for single-host Waitress/Gunicorn), and `_RATE_BUCKETS` is process-local. Scaling horizontally across multiple stateless web nodes requires migrating `UserStore` to PostgreSQL and rate-limiting to Redis.
3. **Load Test Scope:** `tests/load_test.py` measures read-only endpoints locally on Waitress (`threads=64`); it does not hit external upstream movie/TMDB servers or simulate 1,000 simultaneous multi-megabyte video downloads.

---

## 10. Deployment Requirements

- **Environment Variables (Production):**
  - `FLASK_SECRET_KEY` (required for consistent sessions/tokens across workers/restarts)
  - `INFOJOY_REQUIRE_SECRET_KEY=1`
  - `INFOJOY_REDIS_URL` (recommended for shared `RedisJobStore`)
  - `INFOJOY_S3_BUCKET`, `INFOJOY_S3_ACCESS_KEY_ID`, `INFOJOY_S3_SECRET_ACCESS_KEY` (for persistent cloud file storage)
  - `INFOJOY_SESSION_TTL_HOURS=24`
- **Dedicated Server:** Run via `wsgi.py` (Waitress on Windows, `gunicorn -w 1 --threads 64` on Linux) or multi-worker Gunicorn when `INFOJOY_REDIS_URL` is configured.
- **Vercel:** Compatible with `vercel.json` (`maxDuration: 60` on `api/index.py`); no breaking changes introduced.

---

## 11. Actual Concurrency Test Results

Measured locally via `tests/load_test.py` (Waitress, 64 threads, `tracemalloc` enabled):

| Concurrent Users | Requests | Elapsed (s) | RPS | Avg (ms) | Median (ms) | P95 (ms) | P99 (ms) | Error % | Timeout % | Peak Mem (MB) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 10 | 10 | 1.715 | 5.8 | 1082.33 | 1566.90 | 1707.51 | 1707.51 | 0.0% | 0.0% | 3.69 |
| 25 | 25 | 0.381 | 65.5 | 190.13 | 207.95 | 276.75 | 292.96 | 0.0% | 0.0% | 4.01 |
| 50 | 50 | 0.934 | 53.5 | 458.64 | 492.08 | 718.65 | 806.71 | 0.0% | 0.0% | 6.85 |
| 100 | 100 | 1.554 | 64.3 | 656.53 | 757.36 | 909.90 | 947.68 | 0.0% | 0.0% | 11.51 |
| 250 | 250 | 4.593 | 54.4 | 1681.11 | 1683.13 | 2675.30 | 2879.57 | 0.0% | 0.0% | 27.52 |
| 500 | 500 | 8.619 | 58.0 | 2543.52 | 2714.44 | 3279.48 | 3342.03 | 0.0% | 0.0% | 30.31 |
| 1,000 | 1,000 | 14.954 | 66.9 | 2595.97 | 2841.52 | 3165.71 | 3222.15 | 0.0% | 0.0% | 31.61 |

All tiers completed with **0.0% errors** and **0.0% timeouts** on the tested read-only endpoints.
