# INFOJOY — Deployment & Infrastructure Recommendations

**Date:** 2027-01-02  
**Scope:** Evaluation of current Vercel serverless hosting vs. persistent multi-worker deployment for independent download sessions.

---

## 1. Current Vercel Serverless Limitations (`vercel.json`)

- **Execution Timeout:** `vercel.json` sets `maxDuration: 60` on `api/index.py`; long-running movie downloads cannot survive serverless function termination.
- **No Persistent Background Workers:** Serverless functions freeze or terminate after returning an HTTP response, so `FairUserJobScheduler` and `MovieDownloader` cannot run reliably as background daemons on Vercel.
- **Ephemeral Local Filesystem:** `/tmp` is per-invocation/ephemeral and not shared across instances (`EphemeralCloudStorage` in `storage.py`).

---

## 2. Recommended Production Topology

| Layer | Recommended Hosting | Purpose |
|---|---|---|
| **Frontend & API** | Vercel or Render/Fly.io/VPS (Gunicorn/Waitress) | Serves UI, movie search, auth, `/api/download/create`, and `/<download_id>` status pages. |
| **Shared Job & Session State** | Managed Redis (`INFOJOY_REDIS_URL`) | Coordinates `infojoy:job:*`, `infojoy:job:session:*`, active-key dedup, per-user slots, and cancel flags across instances. |
| **Background Download Workers** | Dedicated Linux VM / Container (Docker / systemd) | Runs persistent Python workers executing `FairUserJobScheduler`, `FairConnectionBudget`, and `MovieDownloader`. |
| **Persistent File Storage** | S3-Compatible Object Storage (Cloudflare R2 / AWS S3 / B2) | Configured via `INFOJOY_S3_*` env vars so completed files survive worker restarts and are served via presigned URLs. |
| **User Database** | PostgreSQL or SQLite on local POSIX volume | Avoid network/DrvFS mounts for SQLite WAL mode. |

---

## 3. Environment Variables for Dedicated Worker Deployment

```bash
INFOJOY_MAX_CONCURRENT_DOWNLOADS=24
INFOJOY_MAX_USER_DOWNLOADS=4
INFOJOY_GLOBAL_STREAM_BUDGET=24
INFOJOY_DOWNLOAD_WORKERS=12
INFOJOY_REDIS_URL=redis://127.0.0.1:6379/0
INFOJOY_REDIS_MAX_CONNECTIONS=64
INFOJOY_DB_PATH=/var/lib/infojoy/infojoy_users.db
```
