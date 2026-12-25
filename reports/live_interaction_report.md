# INFOJOY — Live Interaction Report

**Date:** 2026-12-25

## 1. Live System Status Indicator

- Implemented in `templates/_header.html` and `public/static/js/app.js`.
- Polls `GET /api/health` (never hardcodes `Online` on load; initial state is `Connecting`).
- Supported states:
  - `Online` — API, search, storage, and job store healthy and persistent.
  - `Degraded` — Operational, but e.g. `FLASK_SECRET_KEY` is ephemeral on Vercel or storage is ephemeral (`browser delivery` only).
  - `Service unavailable` / `Offline` — Backend unreachable, browser offline, or storage/job store unhealthy.
- Clickable popover displays live per-component status (`Connection`, `API Server`, `Search Service`, `Storage`, `Job Store`), environment (`Local` / `Cloud`), active warning if any, and manual `Refresh` button.
- Polling pauses down to 60s when the tab is hidden and refreshes immediately on `visibilitychange`, `online`, and `offline` events.

## 2. Live Search Suggestions

- Backend endpoint: `GET /api/suggestions?q=<query>` in `api/index.py`, backed by `get_cached_titles()` in `processing_unit.py` and optional live `ExtractBG(query).prefetch_search()`.
- Never fabricates or hardcodes movie data.
- Debounced at `220ms`, aborts stale in-flight requests with `AbortController`, displays skeleton shimmer while loading, and shows an explicit empty state when no suggestions match.
- Supports keyboard navigation (`ArrowUp`, `ArrowDown`, `Enter`, `Escape`) and click-outside dismissal.

## 3. Download Status & Dashboard Interactions

- Duplicate download requests for the same `(owner_id, movie_key)` now reuse the existing active job ID in `_launch_download_job()` instead of launching duplicate threads.
- `_get_owner_jobs()` merges snapshots persisted in `_JOB_STORE` (memory or Redis) so `/downloads` and `/api/download_jobs` preserve history across restarts/instances.
- `templates/movie_details.html` stops polling immediately on HTTP `403`, `404`, or `410` and after 5 consecutive network failures, displaying actionable feedback instead of retrying forever.

## 4. Verification

- `node --check public\static\js\app.js` passed (exit code `0`).
- Full `pytest` suite passed: `40 passed, 1 warning in 9.42s`.
