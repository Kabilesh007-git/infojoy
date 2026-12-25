# INFOJOY — HTTP 403 & 404 Root-Cause Report

**Date:** 2026-12-25

## 1. Root Causes Identified

1. **Ephemeral `FLASK_SECRET_KEY` on Vercel (Primary cause of 403 & intermittent 404):**
   - When `FLASK_SECRET_KEY` is unset, each serverless cold start/instance generates a new random secret key (`secrets.token_hex(32)`).
   - Signed state tokens (`_encode_state` / `_decode_state`) created on instance A fail verification on instance B, causing `/web_stream_chunk` to return **HTTP 403**.
   - Session cookies (`session["infojoy_uid"]`) also fail verification across instances, generating a new `owner_id` and causing job-ownership checks to return **HTTP 403**.
   - *Fix / Mitigation:* `/api/health` now explicitly flags `overall_status: "degraded"` and emits a warning when `IS_VERCEL` is true and `FLASK_SECRET_KEY` is unset. **Production deployment must set `FLASK_SECRET_KEY` in Vercel Environment Variables.**

2. **Missing shared `JobStore` fallback in `/status` (Intermittent 404):**
   - `/download_status` already checked `_JOB_STORE.get_snapshot(job_id)` when a job was absent from local memory, but `/status` returned 404 immediately.
   - `_get_owner_jobs()` also only read local `_download_jobs`, hiding persisted jobs on `/downloads` and `/api/download_jobs`.
   - *Fix:* Added `_JOB_STORE` fallback with ownership verification (`403` on mismatch, structured `404` with `status: "expired"` when missing) to `/status`, and merged `_JOB_STORE.list_owner_snapshots()` into `_get_owner_jobs()`.

3. **Indistinguishable upstream `403`/`404` errors on `/web_stream_chunk`:**
   - Upstream provider HTTP `403` (expired link / hotlink denial) and HTTP `404` (removed file) previously returned generic `502` messages.
   - *Fix:* Added structured `error_code` (`session_expired`, `ssrf_blocked`, `upstream_403`, `upstream_404`) and `source` (`infojoy_auth`, `infojoy_security`, `upstream_media`) fields with actionable user-facing messages, without weakening any security or SSRF protections.

4. **Infinite polling on `403`/`404` in `movie_details.html`:**
   - `checkStatus()` retried every `1800ms` forever on `403`/`404`.
   - *Fix:* Stops polling immediately on HTTP `403`, `404`, and `410` (and caps transient network retries at 5 with backoff) and renders clear feedback.

## 2. Security Verification

- SSRF blocking, redirect validation, `is_safe_filename()` traversal checks, and job-ownership (`owner_id`) enforcement remain fully intact.
- Verified by `test_security_ssrf_and_traversal`, `test_job_store_fallback_and_idor_protection`, `test_status_endpoint_job_store_fallback_and_403`, and `test_web_stream_chunk_structured_403_session_expired`.

## 3. Deployment Requirement

- Set a strong, persistent `FLASK_SECRET_KEY` in Vercel Project Settings → Environment Variables.
- Optionally configure `INFOJOY_REDIS_URL` (with `redis` package) for shared job state across multiple instances.
