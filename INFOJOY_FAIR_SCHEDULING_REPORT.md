# INFOJOY — Fair Scheduling & Resource Management Report

**Date:** 2027-01-02  
**Objective:** Implement genuine per-user fairness, bounded resource consumption, dynamic rebalancing, and atomic multi-worker coordination while preserving all existing Flask endpoints, UI, search pipeline, and storage behavior.

---

## 1. Files Changed

| File | Summary of Changes |
|---|---|
| [download_engine/fair_scheduler.py](file:///mnt/d/git_movie_project_4b5907d/download_engine/fair_scheduler.py) *(new)* | Implemented `FairUserJobScheduler` (Deficit Round-Robin job queue) and `FairConnectionBudget` (3-tier global → per-user → per-job dynamic stream allocator with water-filling fairness). |
| [downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py) | Integrated `FairConnectionBudget` (`register_job`/`unregister_job`, per-segment `acquire_stream`/`release_stream`, user-fair `_choose_worker_count`); reduced `READ_CHUNK_SIZE` (`256 KB`) and `WRITE_BUFFER_SIZE` (`512 KB`, 8× RAM reduction). |
| [job_store.py](file:///mnt/d/git_movie_project_4b5907d/job_store.py) | Added atomic `claim_user_slot()` and `release_user_slot()` to `BaseJobStore`, `InMemoryJobStore`, and `RedisJobStore` (Lua `zremrangebyscore` + `zcard` + `zadd`). |
| [api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py) | Wired `_DOWNLOAD_SCHEDULER` into `_launch_download_job()`, `run_download()`, `cancel_download()` (including queued-job cancellation), and `/api/health` telemetry. |
| [tests/multiuser_benchmark.py](file:///mnt/d/git_movie_project_4b5907d/tests/multiuser_benchmark.py) *(new)* | Controlled local HTTP Range benchmark (1–50 users + asymmetric 1-heavy-vs-3-light scenario). |
| [tests/test_fair_scheduling.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_fair_scheduling.py) *(new)* | Regression tests for DRR scheduling, 3-tier connection budgets, failure/cancel release, and Redis fallback. |

---

## 2. Architecture Improvements

### 2.1 Deficit Round-Robin (DRR) Job Scheduling (`FairUserJobScheduler`)
- Each `owner_id` has an isolated pending queue (`_user_queues[uid]`) and a deficit counter (`_user_deficits[uid]`).
- When global slots (`max_global_active = 24`) are contested, `_dispatch_locked()` advances round-robin across active users, ensuring a heavy user with 4 queued jobs **never** starves a light user's single job.
- `_run_and_release()` wraps every job in `try ... finally: release_job(...)` so failed or cancelled jobs immediately return worker capacity.

### 2.2 Three-Tier Dynamic Connection Budget (`FairConnectionBudget`)
- **Global Budget (`global_budget = 24`):** Hard `threading.Condition` cap across all users and jobs.
- **Per-User Fair Share:** Computed by **active users** (`global_budget // active_users`), then divided across that user's active jobs (`user_share // user_jobs`).
- **Water-Filling & Dynamic Rebalancing:** Workers acquire/release stream slots around each segment (`2–4 MB`). A user with more active streams yields to waiting users with fewer active streams (`waiting_with_fewer`), preventing a single user from holding excess connections when new users arrive.

---

## 3. Recommended Production Configuration

```bash
# Single-process multi-threaded WSGI (or multi-worker with Redis)
INFOJOY_MAX_CONCURRENT_DOWNLOADS=24
INFOJOY_MAX_USER_DOWNLOADS=4
INFOJOY_GLOBAL_STREAM_BUDGET=24
INFOJOY_DOWNLOAD_WORKERS=12
INFOJOY_CONNECT_TIMEOUT=8.0
INFOJOY_READ_TIMEOUT=20.0
INFOJOY_DOWNLOAD_TIMEOUT=1800

# Required for multi-worker Gunicorn / multi-instance deployments:
INFOJOY_REDIS_URL=redis://127.0.0.1:6379/0
INFOJOY_REDIS_MAX_CONNECTIONS=64
```

---

## 4. Regression & Fairness Test Results

Executed `INFOJOY_DB_PATH=/tmp/infojoy_test_users.db PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py`:
- **168 passed, 0 failed** in `33.27s` (including [tests/test_fair_scheduling.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_fair_scheduling.py), [tests/test_download_engine.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_download_engine.py), [tests/test_scalability_and_isolation.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_scalability_and_isolation.py), [tests/test_multiuser_and_watermark.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_multiuser_and_watermark.py), and [tests/test_download_integration.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_download_integration.py)).
