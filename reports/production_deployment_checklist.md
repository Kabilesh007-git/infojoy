# INFOJOY — Production Deployment Checklist

**Date:** 2026-12-25
**Target Branch:** `my-working-branch` (do NOT merge into `main` or deploy automatically)

## 1. Required Environment Variables (Vercel / Production)

| Variable | Required? | Purpose |
| --- | --- | --- |
| `FLASK_SECRET_KEY` | **YES (Critical)** | Persistent signing key for session cookies (`infojoy_uid`) and compressed state tokens. Without it, multi-instance serverless cold starts cause HTTP `403` errors on `/web_stream_chunk` and job-status routes. |
| `INFOJOY_SITE_URL` | Recommended | Canonical base URL for SEO tags and sitemap (default: `https://infojoy.vercel.app`). |

## 2. Optional Environment Variables (Shared State & Persistent Storage)

| Variable | Purpose |
| --- | --- |
| `INFOJOY_REDIS_URL` (or `REDIS_URL`) | Enables `RedisJobStore` (requires optional `redis` package) so independent web instances and external workers share job status and cancel flags. |
| `INFOJOY_S3_BUCKET` | Enables `S3CompatibleStorage` (requires optional `boto3` package) for persistent completed files (e.g., Cloudflare R2, AWS S3, Backblaze B2). |
| `INFOJOY_S3_ACCESS_KEY_ID` | S3-compatible access key ID (set in secret env vars; never commit). |
| `INFOJOY_S3_SECRET_ACCESS_KEY` | S3-compatible secret access key (set in secret env vars; never commit). |
| `INFOJOY_S3_ENDPOINT` | Custom S3 endpoint URL (required for R2 / B2 / MinIO). |
| `INFOJOY_S3_REGION` | Region name (default: `auto`). |
| `INFOJOY_S3_PREFIX` | Object key prefix (default: `infojoy/`). |
| `INFOJOY_MAX_CONCURRENT_DOWNLOADS` | Server-side download cap (default: `24`). |
| `INFOJOY_REQUIRE_SECRET_KEY` | Set to `1` to fail fast at startup if `FLASK_SECRET_KEY` is missing. |

## 3. Manual Steps Before Production Release

1. Verify changes on `origin/my-working-branch` (PR / preview deployment).
2. Set `FLASK_SECRET_KEY` in Vercel Project Settings → Environment Variables.
3. Verify `/api/health` on the preview URL reports `secret_key_configured: true` and `overall_status` is not degraded due to missing secret key.
4. Test search → quality selection → movie details → download/relay flow on the actual preview deployment.
5. Only merge `my-working-branch` into `main` after manual review and preview verification.

## 4. Known Hosting Limitations

- Vercel's `/tmp` storage is ephemeral and `maxDuration` is `60s` (`vercel.json`). For persistent server-side multi-stream downloads, deploy a dedicated Python worker alongside Redis and S3-compatible object storage.
