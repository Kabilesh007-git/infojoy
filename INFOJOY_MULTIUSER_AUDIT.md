# INFOJOY — Multi-User Download Fairness Audit

**Date:** 2027-01-02  
**Scope:** End-to-end investigation of download concurrency, worker management, connection pooling, resource budgeting, and multi-user isolation across `downloader.py`, `download_engine/manager.py`, `job_store.py`, `storage.py`, and `api/index.py`.

---

## 1. Root Cause of the Multi-User Fairness Problem

Before this remediation, a single user running multiple downloads (or starting first) could consume disproportionate network, socket, memory, and worker resources, degrading throughput and time-to-first-byte (TTFB) for other concurrent users. Four specific mechanisms caused this:

1. **Stream Budget Divided by Active *Jobs* Instead of Active *Users* ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):**
   - `MovieDownloader._choose_worker_count()` computed `fair_share = max(2, GLOBAL_STREAM_BUDGET // active)` using `get_active_download_count()` (total active jobs, ignoring `owner_id`).
   - A user with 4 concurrent downloads received `4 × 4 = 16` HTTP streams while a single-job user received `4` streams (measured **4.02×** throughput ratio and **0.6429** Jain's fairness in `tests/multiuser_benchmark.py`).
2. **No Hard Global or Per-User Stream Enforcement ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):**
   - `GLOBAL_STREAM_BUDGET = 24` was only an advisory divisor at job start, not an enforced semaphore/budget.
   - At 20–50 concurrent users, `max(2, ...)` caused total active HTTP connections to spike to **40** (20 users) and **100** (50 users), exceeding the 24-stream budget by **4.17×**.
   - Allocations were static at job startup: an early user kept all 6–12 streams even after other users joined mid-download.
3. **FIFO `ThreadPoolExecutor` Dispatch ([api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py)):**
   - `_launch_download_job()` submitted directly to `_DOWNLOAD_EXECUTOR = ThreadPoolExecutor(max_workers=24)` (a single FIFO queue) and immediately rejected requests with HTTP `429` once 24 global jobs were active instead of queuing fairly per user.
4. **Excessive Per-Worker Memory & Unshared Sessions ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):**
   - Each worker opened `.part` files with `WRITE_BUFFER_SIZE = 4 MB` and read `512 KB` chunks on per-thread `requests.Session()` instances. At 50 concurrent users, `tracemalloc` peak memory reached **342.56 MB**.

---

## 2. Multi-User Isolation Audit

| Isolation Control | Status | Implementation |
|---|---|---|
| **Authenticated / Session Owner ID** | Verified | `_get_owner_id()` (`api/index.py`) assigns signed `ij_<sha256[:24]>` session IDs. |
| **Per-User Storage Isolation** | Verified | `owner_storage_tag()` (`storage.py`) & `MovieDownloader` isolate files under `u_<sha256[:16]>/` with `<owner_tag>.part` temp files. |
| **Job Access Control** | Verified | `_get_job_for_owner()` and `_get_job_snapshot_from_store()` return HTTP `403` on cross-owner `/download_status`, `/status`, or `/cancel_download`. |
| **Atomic Per-User Slot Limits** | Hardened | Added `claim_user_slot()` / `release_user_slot()` to `job_store.py` (Lua script in `RedisJobStore`, lock-protected in `InMemoryJobStore`). |
