# INFOJOY Architecture & Scalability Audit

**Date:** 2027-01-02  
**Scope:** Complete codebase audit of INFOJOY (`api/index.py`, `job_store.py`, `user_store.py`, `storage.py`, `security.py`, `processing_unit.py`, `downloader.py`, `download_engine/`, `providers/`, `public/static/js/`, `templates/`, `vercel.json`, `wsgi.py`, and `tests/`).

---

## 1. Executive Summary

INFOJOY has a solid foundation for single-process local execution (Waitress / single-worker Gunicorn) and basic Vercel serverless delivery, including signed stateless tokens (`URLSafeTimedSerializer`), SSRF-hardened redirects (`security.py`), per-owner storage tags (`storage.py`), and an optional `RedisJobStore` fallback (`job_store.py`).

However, several architectural, concurrency, security, and performance bottlenecks prevent it from scaling reliably to 100–1,000+ concurrent users or multi-worker deployments:

1. **Process-Local Shared State:** Download jobs (`_download_jobs`), watermark jobs (`_watermark_jobs`), rate-limit buckets (`_RATE_BUCKETS`), and file listing caches (`_FILES_CACHE`) live in process-local Python dictionaries. Multi-worker deployments (`gunicorn -w > 1` or serverless) cannot share this state reliably.
2. **Database Serialization Bottleneck:** `UserStore` (`user_store.py`) opens and closes a new `sqlite3` connection on every single query, serializes all reads and writes behind one global `threading.Lock`, and does not enable SQLite WAL mode.
3. **Unbounded Thread Spawning & Missing Worker Queue:** Download and watermark jobs spawn raw `threading.Thread` instances directly from Flask request handlers without a bounded worker pool, job timeout enforcement, or worker health telemetry.
4. **Memory Leaks & Unpruned State:** `_watermark_jobs` has no TTL pruning or max-entry cap; `RedisJobStore.list_owner_snapshots()` never prunes expired job IDs from the owner's sorted set.
5. **CSRF & Auth Rate-Limiting Gaps:** State-changing endpoints (`/start_download`, `/retry_download`, `/cancel_download`, `/delete_file`, `/api/downloads/share`, `/api/watermark/*`) bypass `_enforce_csrf()` because `_CSRF_PROTECTED_PREFIXES` only covers `/api/auth/`, `/api/user/`, and `/api/session/`. Auth endpoints (`/api/auth/login`, `/api/auth/register`) also lack rate limiting.
6. **Frontend Polling & DOM Overhead:** `app.js` polls `/api/health` without exponential backoff or visibility throttling; `download-manager.js` runs a permanent `setInterval(..., 500)` even when no downloads are active.
7. **Incomplete HTTP Error Handling:** Only `404`, `429`, and `500` have `@app.errorhandler` handlers; `400`, `401`, `403`, `408`, `502`, `503`, and `504` lack structured JSON/HTML handlers.
8. **Baseline Test Failures:** 2 of 152 tests in `tests/test_download_integration.py` currently fail due to unpatched `processing_unit.validate_safe_url` and per-owner subdirectory path expectations.

---

## 2. Component-by-Component Analysis

### 2.1 Flask Application & WSGI (`api/index.py`, `wsgi.py`, `vercel.json`)
- **Monolithic `api/index.py` (3,689 lines):** Combines configuration, security, CSRF, rate limiting, SSRF chunk proxy, catalog routes, auth/user APIs, download orchestration, watermark studio, and health checks in one file.
- **WSGI (`wsgi.py`):** Configured for `-w 1 --threads 64` (Gunicorn) or `threads=64` (Waitress) specifically because in-memory state is not multi-process safe.
- **Vercel (`vercel.json`):** `maxDuration: 60` on `api/index.py`, `/static/(.*)` cached for 86400s. Ephemeral filesystem (`/tmp`) means local disk downloads and SQLite databases are non-persistent on Vercel unless external Redis/Postgres/S3 are configured.

### 2.2 JobStore & Background Processing (`job_store.py`, `api/index.py`, `download_engine/`)
- **Download Jobs:** `_download_jobs` is a process-local `dict` protected by `_jobs_registry_lock`. `_JOB_STORE` (`InMemoryJobStore` or `RedisJobStore`) is used as a secondary mirror, but active job deduplication in `_launch_download_job()` releases `_jobs_registry_lock` between local check, Redis check, and insertion—creating a TOCTOU race window where duplicate jobs can be launched.
- **RedisJobStore:** Creates a `redis.Redis` client without an explicit `ConnectionPool` cap; `list_owner_snapshots()` reads `zrevrange` + `mget` but never removes expired `job_id`s from `owner:<id>` sorted set.
- **Watermark Jobs:** `_watermark_jobs` is purely in-memory, has **no** `JobStore` persistence, **no** TTL pruning (memory leak), **no** concurrency limit (`MAX_CONCURRENT_WATERMARK_JOBS`), and **no** rate limiting.
- **Worker Execution:** Both downloads and watermark jobs spawn unbounded `threading.Thread(..., daemon=True)` instead of using a bounded `ThreadPoolExecutor` / task queue with job timeouts and worker health metrics.

### 2.3 Database & Storage (`user_store.py`, `storage.py`)
- **SQLite Contention:** `UserStore._connect()` creates a new `sqlite3.connect()` per call and wraps every read and write in `self._lock`. Under high concurrency, reads block behind writes and connection setup/teardown overhead degrades P95/P99 latency.
- **Missing PRAGMAs:** `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, and `PRAGMA busy_timeout=5000` are not set.
- **Repeated Queries:** `_current_user()` queries SQLite on every request that checks auth state.
- **Storage (`storage.py`):** `LocalDiskStorage` properly isolates files per user via `owner_storage_tag(owner_id)` (`u_<sha256[:16]>`), preventing cross-user collisions and path traversal.

### 2.4 API Performance & Caching (`api/index.py`, `processing_unit.py`, `extract.py`, `providers/`)
- **`/api/discover`:** Returns the full `filter_catalog()` list without pagination (`page`/`per_page`), unlike `/api/search`.
- **`/status` & `/api/download_jobs`:** `_snapshot_job_status()` calls `_STORAGE.exists()` on every completed job during every poll, adding filesystem/S3 stat overhead to high-frequency status polling.
- **`/health` & `/api/health`:** Calls `get_registry().health()` which scans `_all_movies()`, and lacks API latency metrics, DB health, and worker pool utilization.
- **Upstream Caching:** `processing_unit.py` and `extract.py` already use bounded `OrderedDict` LRU+TTL caches with singleflight deduplication (`_acquire_singleflight`), which is strong, though process-local.

### 2.5 Frontend Performance (`public/static/js/`, `templates/`)
- **`app.js`:** `checkSystemHealth()` uses a fixed 30s/60s `setTimeout` with no exponential backoff when `/api/health` fails, and `visibilitychange` triggers an immediate fetch regardless of how recently health was checked.
- **`download-manager.js`:** Runs `setInterval(..., 500)` permanently even when `jobs` is empty. `pollLocal()` uses fixed 1000ms polling without backoff on transient errors beyond `1500 * pollFailures`.
- **Search Suggestions:** Need to ensure debouncing and `AbortController` cancellation of obsolete `/api/suggestions` requests.

### 2.6 Security & Error Handling (`api/index.py`, `security.py`)
- **CSRF Bypass:** `_enforce_csrf()` only checks `_CSRF_PROTECTED_PREFIXES = ("/api/auth/", "/api/user/", "/api/session/")`. As a result, `/api/downloads/share` (even though it calls `_enforce_csrf()`), `/start_download`, `/retry_download`, `/cancel_download`, `/delete_file`, `/api/watermark/process`, `/api/watermark/cancel`, and `/api/watermark/delete` are not CSRF-protected.
- **Auth Brute-Force:** `/api/auth/login` and `/api/auth/register` have no rate limiting.
- **Session Lifetime:** `PERMANENT_SESSION_LIFETIME` is not explicitly bounded (defaults to 31 days).
- **CORS:** No explicit CORS configuration or `Access-Control-*` policy for API routes.
- **Error Handlers:** Missing handlers for `400`, `401`, `403`, `408`, `502`, `503`, `504`.

---

## 3. Baseline Test Results (Pre-Optimization)

Executed `PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py`:
- **150 passed, 2 failed** (in 63.70s).
- **Failure 1:** `tests/test_download_integration.py::TestDownloadIntegration::test_existing_movie_full_workflow_and_integrity` — `Stage 5 extracted destination blocked: IP address is blocked` (`processing_unit.validate_safe_url` was not patched by the test).
- **Failure 2:** `tests/test_download_integration.py::TestDownloadIntegration::test_multiple_concurrent_movie_downloads_isolated` — `FileNotFoundError` because `MovieDownloader` writes to per-owner subfolder `u_<hash>/...` while the test checked `self.tmpdir.name` directly.

---

## 4. Remediation Plan (Phases 2–10)

1. **Phase 2 (Multi-User Isolation & Storage):** Eliminate `_launch_download_job` TOCTOU race condition; add `JobStore` persistence + TTL pruning + concurrency limits for watermark jobs; optimize `RedisJobStore` with `ConnectionPool` and stale-key pruning; upgrade `UserStore` with SQLite WAL mode, thread-local connection reuse, and separate read/write locking.
2. **Phase 3 (Background Processing):** Replace raw `threading.Thread` spawning with a bounded `ThreadPoolExecutor` / task queue (`WorkerPool`) supporting job timeouts, graceful cancellation, worker health metrics, and optional Redis/Celery worker compatibility.
3. **Phase 4 (API Performance):** Add pagination to `/api/discover`, optimize `/status` and `/health` to avoid redundant I/O, add response-time tracking, and ensure private endpoints never leak via cache headers.
4. **Phase 5 (Frontend Performance):** Add exponential backoff and visibility throttling to `app.js` health checks, stop idle `setInterval` in `download-manager.js`, and add `AbortController` + debouncing for search suggestions.
5. **Phase 6 (Error Handling):** Register structured JSON/HTML handlers for `400`, `401`, `403`, `404`, `408`, `429`, `500`, `502`, `503`, `504` with consistent error payloads.
6. **Phase 7 (Security):** Extend CSRF protection to all state-changing API/download/watermark routes (while preserving backward compatibility for same-origin JSON API clients that don't yet send CSRF tokens if needed, or updating all frontend callers to send `X-CSRF-Token`), add rate limiting to auth & watermark endpoints, configure `PERMANENT_SESSION_LIFETIME`, and add strict same-origin CORS headers.
7. **Phase 8 (Monitoring):** Enhance `/health` and `/api/health` with API latency percentiles, worker pool utilization, DB health, and cache hit rates without exposing secrets.
8. **Phase 9 & 10 (Load Testing & Validation):** Run progressive concurrency tests (10 → 25 → 50 → 100 → 250 → 500 → 1,000 concurrent users), fix/verify all unit and integration tests, and document everything in `INFOJOY_PERFORMANCE_REPORT.md`.
