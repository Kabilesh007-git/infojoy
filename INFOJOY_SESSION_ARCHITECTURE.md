# INFOJOY — Independent Download Session Architecture

**Date:** 2027-01-02  
**Scope:** Architectural transformation of INFOJOY into an isolated, session-based multi-user download platform while preserving 100% of existing APIs, UI theme, and search/download components.

---

## 1. Existing vs. New Architecture

### Previous Architecture
- Downloads were launched via `POST /start_download` and tracked by an internal 32-hex `job_id` in process-local `_download_jobs` and `JobStore`.
- Files were stored in `downloads/u_<owner_hash>/<movie>.mp4` without per-download session URLs or isolated session directories.

### New Session-Based Architecture
Every download now creates an independent session with a cryptographically secure 16-hex `download_id` (`secrets.token_hex(8)` = 64 bits entropy):
- **Unique Session URL:** `/<download_id>` (e.g., `/a81f29c7e4b241d8`), rendered via [templates/session.html](file:///mnt/d/git_movie_project_4b5907d/templates/session.html) and restored from backend state on browser refresh.
- **Isolated Storage Layout ([download_engine/sessions.py](file:///mnt/d/git_movie_project_4b5907d/download_engine/sessions.py)):**
  - `downloads/sessions/<download_id>/session.json` — lifecycle state, ownership, worker heartbeat, timestamps
  - `downloads/sessions/<download_id>/metadata.json` — sanitized public movie metadata (private source URLs omitted)
  - `downloads/sessions/<download_id>/progress.json` — live percentage, downloaded MB, total MB, speed, ETA
  - `downloads/sessions/<download_id>/<sanitized_movie>.mp4` — final completed media file
  - `downloads/temp/<download_id>.part` — isolated partial download file
- **Shared Fair Infrastructure:** All sessions share `FairUserJobScheduler` (DRR queue), `FairConnectionBudget` (`GLOBAL_STREAM_BUDGET = 24`), `MediaValidationEngine` (`_SHARED_MEDIA_VALIDATOR`), `MovieDownloader`, and `JobStore` (`InMemoryJobStore` / `RedisJobStore`).

---

## 2. Session Lifecycle & State Machine

```text
created -> queued -> preparing -> running -> completed
   │         │          │           │
   │         │          │           +-> paused -> running
   ▼         ▼          ▼           ▼
cancelling -> cancelled        failed -> queued (explicit retry only)
                                 │
                                 +-> expired
```

- Implemented in `can_transition_session()` and `validate_session_transition()` in [download_engine/sessions.py](file:///mnt/d/git_movie_project_4b5907d/download_engine/sessions.py).
- Illegal transitions (`completed -> running`, `cancelled -> completed`, `failed -> running`) are blocked.

---

## 3. Session API Endpoints (Preserving All Legacy Routes)

| Method & Path | Purpose |
|---|---|
| `POST /api/download/create` | Create an independent download session and enqueue it in `FairUserJobScheduler`. |
| `GET /<download_id>` | Render the independent session page (404 on unknown/invalid ID, 403 on cross-user access). |
| `GET /api/download/<download_id>/status` | Return live session status & progress (owner-verified). |
| `POST /api/download/<download_id>/cancel` | Request immediate cancellation for a specific session (owner-verified). |
| `GET /api/download/<download_id>/metadata` | Return sanitized movie metadata for the session (never exposes `f_link`). |
| `GET /api/download/history` | Return all sessions belonging strictly to the current user. |
| `GET /api/download/<download_id>/file` | Stream/download the completed media file from the session's isolated directory. |
| *Legacy routes preserved:* | `/start_download`, `/retry_download`, `/cancel_download`, `/download_status`, `/status`, `/api/download_jobs`, `/downloads`, `/download_file/<filename>`, `/delete_file` (now also returning `download_id` and `session_url`). |
