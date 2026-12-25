# INFOJOY — Download System Test Report

**Date:** 2026-12-25

## 1. Architecture Verified

- **Local development:** `LocalDiskStorage` stores completed files in `get_download_folder()` with strict `realpath` path-traversal guards and collision numbering (` (2)`, ` (3)`, ...).
- **Serverless (Vercel):** `EphemeralCloudStorage` honestly reports `persistent: false` (browser-direct delivery; no false claim of permanent `/tmp` storage) and returns HTTP `503` for server-stored file deletion/downloads when S3 is not configured.
- **Optional production cloud storage:** `S3CompatibleStorage` activates when `INFOJOY_S3_BUCKET`, `INFOJOY_S3_ACCESS_KEY_ID`, `INFOJOY_S3_SECRET_ACCESS_KEY`, and `boto3` are configured.
- **Shared job state:** `InMemoryJobStore` (default single-process) or `RedisJobStore` (when `INFOJOY_REDIS_URL` / `REDIS_URL` and `redis` package are available).

## 2. Improvements Implemented

- **Duplicate job prevention:** `_launch_download_job()` checks for an active job with matching `(owner_id, movie_key)` and returns the existing `job_id` instead of spawning duplicate threads.
- **Cross-instance visibility:** `_get_owner_jobs()` merges persisted `_JOB_STORE` snapshots and `/status` falls back to `_JOB_STORE` with ownership verification.
- **Safe cancellation & error cleanup:** Cancelled or failed jobs never report `100%` completion; temporary `.part` and `.meta.json` files are cleaned up on unresumable failures.

## 3. Tests Executed (`pytest`)

- `tests/test_downloads.py` — multipart download, SSRF URL block, 404 cleanup, incomplete `Content-Length` detection, cancellation never reports `100%`, and parallel isolation for **2, 5, 10, and 20** concurrent local mock-server jobs.
- `tests/test_download_system.py` — `/downloads` & `/api/download_jobs`, structured `expired` 404, IDOR 403 protection, filename safety, `LocalDiskStorage` lifecycle, honest `EphemeralCloudStorage`, create/status/cancel/retry lifecycle, `/api/health` components, `/api/suggestions` real cache only, `/status` fallback & 403/404, `/web_stream_chunk` structured 403, and duplicate download job reuse.
- **Result:** `40 passed, 1 warning in 9.42s`.

## 4. Remaining Limitations

- Serverless Vercel functions have a `60s` `maxDuration` (`vercel.json`) and cannot run long-lived background download threads; server-side Turbo downloads require a dedicated host or external worker.
- Real upstream provider availability and hotlink policies vary outside local mock testing.
