# INFOJOY — Real-World End-to-End Performance Verification Report

**Date:** 2027-01-02  
**Verification Harness:** [tests/real_world_verification.py](file:///mnt/d/git_movie_project_4b5907d/tests/real_world_verification.py)  
**Scope:** End-to-end verification of the deployed Flask application (`api/index.py`) — independent user sessions (`ij_*` signed cookies), `POST /start_download`, `FairUserJobScheduler` (DRR), `MediaValidationEngine`, `MovieDownloader`, `FairConnectionBudget` (`GLOBAL_STREAM_BUDGET = 24`), `LocalDiskStorage` (`u_<hash>` isolation), `GET /download_status`, and `POST /cancel_download` against a controlled `127.0.0.1` Range server (`16 MB/s` global cap, `8 MB/s` per-connection cap, `2 MB` deterministic test files).

---

## 1. End-to-End Multi-User Performance Results

| Simultaneous Users | Avg Speed (MB/s) | Min Speed (MB/s) | P95 Completion (s) | Aggregate Throughput (MB/s) | Failed | CPU % | Peak Traced RAM (MB) | Peak Active Streams | Wall Time (s) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 8.60 | 8.60 | 0.232 | 5.16 | 0 | 44.2% | 8.38 | 4 | 0.388 |
| 5 | 2.25 | 2.12 | 0.944 | 10.44 | 0 | 102.6% | 37.09 | 20 | 0.958 |
| 10 | 1.10 | 1.01 | 1.978 | 10.00 | 0 | 116.4% | 47.86 | 21 | 2.000 |
| 20 | 0.68 | 0.54 | 3.662 | 10.78 | 0 | 114.7% | 47.86 | 22 | 3.710 |
| 50 | 0.36 | 0.22 | 8.996 | 10.78 | 0 | 114.8% | 47.86 | 24 | 9.273 |

### Key Observations
- **Zero Failures:** 86/86 end-to-end download jobs completed with `0` failures across all tiers.
- **Strict Connection & Memory Ceiling:** Peak active streams stayed strictly `<= 24` (`4 → 20 → 21 → 22 → 24`) and peak traced memory plateaued at **`47.86 MB`** across 10, 20, and 50 concurrent users.
- **Tight Min/Avg Spread:** At 5 and 10 users, minimum per-user speed (`2.12` and `1.01 MB/s`) stayed within **6–8%** of the average (`2.25` and `1.10 MB/s`), confirming no user starved another.
- **Per-User Isolation:** Cross-user `GET /download_status?job_id=...` requests returned HTTP **`403`** across all multi-user tiers, and each session wrote exclusively to its `u_<sha256[:16]>` folder.

---

## 2. Cancellation Responsiveness

- **Scenario:** Started a slow-streaming `20 MB` download via `POST /start_download`, waited for `status == "downloading"`, then issued `POST /cancel_download`.
- **Measured Result:** `cancelled = true` in **`32.3 ms`** (`cancel_latency_ms = 32.3`), immediately aborting the active HTTP stream and cleaning up `.part` files.

---

## 3. Redis Multi-Instance Coordination Status

- **Environment Finding:** Neither `redis-server` nor the Python `redis` package is installed on this host (`no redis pkg`, `no redis-server`). Live end-to-end verification therefore ran against `InMemoryJobStore`.
- **Contract Verification:** `RedisJobStore` (`job_store.py`) implements atomic Lua `claim_active_key` / `release_active_key` and `claim_user_slot` / `release_user_slot`, cross-instance `save_snapshot` / `get_snapshot`, and `request_cancel` / `is_cancel_requested` (verified via simulated shared-store and mocked Lua tests in [tests/test_production_readiness.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_production_readiness.py) and [tests/test_fair_scheduling.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_fair_scheduling.py)).

---

## 4. Remaining Bottlenecks & Recommendations

1. **Process-Local `FairUserJobScheduler` & `FairConnectionBudget`:** In single-worker multi-threaded WSGI (`waitress` / `gunicorn -w 1 --threads 64`), all threads share one DRR scheduler and one `24`-stream budget. Multi-process deployments (`-w > 1`) enforce budgets per worker process and cannot migrate in-flight downloads across processes on crash.
2. **Queuing Tail at `users > GLOBAL_STREAM_BUDGET` (50+ users):** When 50 users run concurrently against a `24`-stream cap, users 25–50 wait in `FairUserJobScheduler` / `FairConnectionBudget`, increasing `P95` (`8.996s`) and reducing minimum speed (`0.22 MB/s` vs `0.36 MB/s` avg).
3. **Production Deployment Checklist:**
   - Run `wsgi.py` with `INFOJOY_GLOBAL_STREAM_BUDGET=24`, `INFOJOY_MAX_CONCURRENT_DOWNLOADS=24`, `INFOJOY_MAX_USER_DOWNLOADS=4`.
   - Enable Redis (`INFOJOY_REDIS_URL`) and `pip install redis` if running multiple app instances.
   - Keep `INFOJOY_DB_PATH` on a local POSIX filesystem (not a network/DrvFS mount) for SQLite WAL reliability.
