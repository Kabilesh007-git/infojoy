# INFOJOY — Vercel Compatibility Report

**Date:** 2026-12-25
**Target:** `https://infojoy.vercel.app/` (`vercel.json` `maxDuration: 60`)

## 1. Compatibility Matrix

| Capability | Vercel Serverless Status | Notes |
| --- | --- | --- |
| Public SEO pages (`/`, `/features`, `/about`, `/robots.txt`, `/sitemap.xml`, Google verification HTML) | ✅ Compatible | Cached in memory with gzip & `Cache-Control` headers |
| Movie search & quality selection | ✅ Compatible | Stateless HMAC-signed compressed tokens (`FLASK_SECRET_KEY` required) |
| `/api/download_jobs` & `/downloads` UI | ✅ Compatible | Honestly shows `Ephemeral cloud mode` when object storage is unset |
| Browser-direct streaming downloads | ✅ Compatible | Subject to upstream CORS and `/web_stream_chunk` `3 MB` chunk cap (under Vercel's `4.5 MB` payload limit) |
| Server-side background download threads (`/start_download`, `/retry_download`) | ❌ Not suitable for serverless | Serverless functions terminate after response (`60s` max); safely returns `vercel_mode: true` |
| Persistent local disk storage (`/download_file`, `/delete_file`) | ❌ Not available on Vercel | `/tmp` is ephemeral; returns clear `503` JSON/HTML unless `S3CompatibleStorage` is configured |
| Shared job state across instances | ⚠️ Requires Redis | `InMemoryJobStore` is per-instance; set `INFOJOY_REDIS_URL` + install `redis` for shared state |

## 2. Recommended Architecture for Full Cloud-Persistent Downloads

1. **Web/API Tier (Vercel):** Serve UI, SEO pages, search, quality selection, and `/downloads` management UI.
2. **Shared Job State (Upstash Redis / Redis):** Configure `INFOJOY_REDIS_URL` so job status and cancel flags persist across all Vercel invocations and workers.
3. **External Worker Tier (VPS / Fly.io / Railway / Render):** Run dedicated Python workers running `MovieDownloader` with persistent network/disk access (no 60s timeout).
4. **Object Storage (Cloudflare R2 / AWS S3 / Backblaze B2):** Workers upload completed files and store metadata; `/download_file/<filename>` redirects to short-lived presigned URLs.

## 3. Pre-Deployment Checklist (Manual Approval Required)

1. Set `FLASK_SECRET_KEY` in Vercel Project Settings → Environment Variables.
2. Optionally configure `INFOJOY_REDIS_URL` and `INFOJOY_S3_*` variables if deploying external workers + object storage.
3. Review `my-working-branch` changes before merging into `main` or deploying.
4. No automatic commit, push, merge, or deployment has been performed.
