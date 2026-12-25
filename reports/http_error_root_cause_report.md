# INFOJOY — HTTP 403 & 404 Root-Cause Report

**Date:** 2026-12-25

## 1. Root Causes Discovered & Fixed

| Endpoint / Flow | Code | Exact Cause | Fix Implemented |
| --- | --- | --- | --- |
| `/web_stream_chunk` | `403` | Invalid/expired signed `details` token — primarily caused on Vercel when `FLASK_SECRET_KEY` is unset and each cold start generates a new random secret. | Returns structured JSON `{ ok: false, error_code: "session_expired", source: "infojoy_auth", error: "..." }`. `/api/health` marks `overall_status: "degraded"` and warns when `IS_VERCEL` and `FLASK_SECRET_KEY` is unset. |
| `/web_stream_chunk` | `403` | SSRF / blocked host validation in `_is_safe_proxy_url()` | Preserved protection; returns structured `{ error_code: "ssrf_blocked", source: "infojoy_security" }`. |
| `/web_stream_chunk` (probe & stream) | `502` (upstream `403`/`404`) | Provider link expiration, hotlink block, or removed file previously returned a generic HTTP 502 message. | Distinguishes `upstream_403` and `upstream_404` with `source: "upstream_media"` and actionable guidance to search again for a fresh link. |
| `/status` | `404` / `403` | Unlike `/download_status`, `/status` did not fall back to `_JOB_STORE.get_snapshot(job_id)` for jobs missing from local memory. | Added `_JOB_STORE` fallback with `owner_id` enforcement (`403` on mismatch, structured `404` with `status: "expired"` when missing). |
| `/downloads`, `/api/download_jobs` | Missing jobs | `_get_owner_jobs()` only read in-memory `_download_jobs`, losing persisted jobs across restarts/workers. | Merges `_JOB_STORE.list_owner_snapshots(owner_id)` while deduplicating by `job_id`. |
| `movie_details.html` polling | Client loop | `checkStatus()` retried every `1800ms` forever after HTTP `403`/`404`. | Stops polling immediately on `403`, `404`, and `410` (and caps transient network retries at 5 with backoff) and displays clear feedback. |

## 2. Protections Preserved

- All 403 responses remain 403; no authorization or SSRF check was relaxed.
- Verified by `test_security_ssrf_and_traversal`, `test_job_store_fallback_and_idor_protection`, `test_status_endpoint_job_store_fallback_and_403`, and `test_web_stream_chunk_structured_403_session_expired`.

## 3. Remaining Production Requirement

- Configure a persistent **`FLASK_SECRET_KEY`** in Vercel Project Settings → Environment Variables so signed tokens and session cookies remain consistent across serverless invocations.
