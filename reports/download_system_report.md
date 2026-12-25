# INFOJOY — Download System Upgrade Report

**Branch:** `my-working-branch` (checkpoint `71dc9a1`)
**Date:** 2026-12-25

## 1. Original Problems Identified & Root Causes

1. **Downloads appearing in Microsoft Edge's Downloads panel:**
   - *Root cause:* In browser security models, websites cannot override where a browser physically saves downloaded files. On Vercel (`IS_VERCEL=True`), `movie_details.html` streams files directly to the browser via `a[download]`, and on local servers `/download_file/<name>` uses `Content-Disposition: attachment`. Previously, there was no rich in-app management experience explaining storage availability or tracking job history with accurate timestamps.
2. **404 errors during downloads:**
   - *Root cause A:* When a job expired from in-memory `_download_jobs` (after `600s` or across serverless instances), `/download_status?job_id=...` returned a generic 404 without checking `_JOB_STORE` or signaling an `Expired` status.
   - *Root cause B:* `/download_file/<filename>` returned a bare 404 when files were deleted, expired, or unavailable on Vercel, instead of structured JSON (`?format=json` / JSON `Accept`) or a clear unavailable page.
   - *Root cause C:* `templates/downloads.html` performed a hard `window.location.reload()` when a job finished, which could race with cleanup or storage availability.
3. **Lack of persistent cloud storage abstraction:**
   - *Root cause:* File listing, existence checks, and deletion were hardcoded to `get_download_folder()` on local disk, which is not persistent on Vercel serverless (`/tmp` is ephemeral).
4. **Incomplete Downloads UI:**
   - *Root cause:* Missing summary counters, search/filter tabs (`Active`, `Completed`, `Failed`, `Cancelled`, `Expired`), start/completion timestamps, honest storage status banner, and file-availability indicators.

## 2. Files Created & Modified

- **Created:** [storage.py](file:///d:/git_movie_project_4b5907d/storage.py) — Pluggable storage abstraction (`LocalDiskStorage`, optional `S3CompatibleStorage`, honest `EphemeralCloudStorage`) with strict `is_safe_filename()` validation and zero credential exposure.
- **Modified:** [api/index.py](file:///d:/git_movie_project_4b5907d/api/index.py) — Wired `_STORAGE` into `/health`, `/downloads`, `/download_file/<filename>`, `/delete_file`, and `_snapshot_job_status()`; added `/api/download_jobs`; enriched job statuses with `display_status`, `started_at`, `completed_at`, `expires_at`, `file_available`, `storage_backend`; added `_JOB_STORE` fallback with `owner_id` IDOR check in `/download_status`.
- **Modified:** [templates/downloads.html](file:///d:/git_movie_project_4b5907d/templates/downloads.html) — Upgraded dashboard with honest storage banner, summary counters, search input, status filter tabs, availability pills, timestamps, duplicate-click guards, and live polling via `/api/download_jobs` (no full page reload).
- **Modified:** [public/static/css/downloads.css](file:///d:/git_movie_project_4b5907d/public/static/css/downloads.css) — Added responsive dark-theme (`#0d0d0d`, `#1a1a1a`, `#2b2b2b`) styles for notice banner, stats grid, toolbar, filter tabs, and pills.
- **Created:** [tests/test_download_system.py](file:///d:/git_movie_project_4b5907d/tests/test_download_system.py) — Functional, storage, IDOR, 404/expired, cancel/retry lifecycle tests.

## 3. Security Protections Preserved & Added

- **IDOR:** `/download_status` enforces `owner_id` match on both in-memory jobs and `_JOB_STORE` fallback snapshots (returns HTTP `403` on mismatch).
- **Path Traversal & Unsafe Filenames:** `is_safe_filename()` rejects `/`, `\`, `\x00`, `.`, `..`, and temp suffixes (`.part`, `.tmp`, `.meta.json`); `LocalDiskStorage.resolve_local_path()` verifies `os.path.realpath`.
- **Credential Safety:** `S3CompatibleStorage.health()` never exposes access keys or secrets.
- **Duplicate Click Protection:** Frontend tracks in-flight actions in `pendingButtons`.

## 4. Required Environment Variables

- **Core (Required in production):**
  - `FLASK_SECRET_KEY` — consistent signing key across instances/restarts.
  - `INFOJOY_SITE_URL` — `https://infojoy.vercel.app`.
- **Optional Shared Job State (Redis):**
  - `INFOJOY_REDIS_URL` (or `REDIS_URL`) + optional `redis` Python package.
- **Optional External Object Storage (S3 / Cloudflare R2 / Backblaze B2):**
  - `INFOJOY_S3_BUCKET`
  - `INFOJOY_S3_ACCESS_KEY_ID`
  - `INFOJOY_S3_SECRET_ACCESS_KEY`
  - `INFOJOY_S3_ENDPOINT` (optional, required for R2/B2/MinIO)
  - `INFOJOY_S3_REGION` (default: `auto`)
  - `INFOJOY_S3_PREFIX` (default: `infojoy/`)
  - Requires optional `boto3` package.

## 5. Browser Delivery Note

Browsers intentionally control where downloaded files are physically saved for security. INFOJOY keeps all job management, history, progress, status filtering, retries, and availability checks inside `/downloads`, and provides standard browser-compatible Download buttons when files are actually available.
