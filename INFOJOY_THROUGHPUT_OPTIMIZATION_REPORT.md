# INFOJOY — Throughput Profiling & Optimization Report

**Date:** 2027-01-02  
**Scope:** CPU, Network, Disk, and Scheduler profiling of INFOJOY's download pipeline (`MovieDownloader`, `FairConnectionBudget`, `FairUserJobScheduler`, `MediaValidationEngine`, `LocalDiskStorage`), targeted evidence-backed optimization, and 1–50 user verification.

---

## 1. Profiling Findings (Phases 1–4)

Executed [tests/profile_pipeline.py](file:///mnt/d/git_movie_project_4b5907d/tests/profile_pipeline.py) (`cProfile` + `pstats` + disk/network/scheduler probes, 10 concurrent users × 4 MB Range files = 40 MB):

### Phase 1: CPU Profiling (`cProfile` Top Bottlenecks)
1. **Session Creation & Teardown Churn (`3.493s` cumtime):**
   - `requests.sessions.Session.close` (`3.493s` cumtime), `requests.adapters.HTTPAdapter.close` (`3.492s`), `urllib3.poolmanager.PoolManager.clear` (`3.487s`), and `MovieDownloader._close_all_sessions` (`2.298s`) dominated cumulative time.
   - Each `MovieDownloader` instantiated a new `requests.Session()` plus per-thread `threading.local()` sessions, destroying all 33 sessions at job completion.
   - `run_download()` (`api/index.py`) also instantiated a fresh `MediaValidationEngine()` (`requests.Session()`) on every download (`65.6 ms` avg validation time).
2. **Synchronous HTTP Logging (`0.678s` cumtime):**
   - `logging.StreamHandler.emit()` / `TextIOWrapper.write()` logged every Range request/response synchronously.

### Phase 2: Network Profiling
- Unthrottled 10-user local Range pipeline achieved **`73.74 MB/s`** aggregate throughput (`wall_s = 0.542s`, `avg_dl_ms = 420.7 ms`), with `10` `HEAD` requests and `23` `GET 206` Range requests (`41,943,040` bytes transferred, zero wasted retries).
- With the `16 MB/s` controlled server token bucket in [tests/real_world_verification.py](file:///mnt/d/git_movie_project_4b5907d/tests/real_world_verification.py), aggregate throughput was `10.00–10.78 MB/s` (~67% of the `16 MB/s` cap) due to per-job validation round-trips (`~65–79 ms`) and server-side `_TokenBucket` `20 ms` sleep quantization across 24 concurrent streams.

### Phase 3: Disk Profiling
- Raw buffered disk write throughput on `/tmp`: **`677.52–769.28 MB/s`** (`0.083–0.094s` for 64 MB).
- Disk I/O is **not** the bottleneck.

### Phase 4: Scheduler Profiling
- `FairConnectionBudget.acquire_stream()`: `23` acquisitions, **`0.060 ms` avg**, **`0.100 ms` max** wait under unthrottled 10-user load.
- Lock contention in `FairConnectionBudget` and `FairUserJobScheduler` is negligible (`< 0.15 ms`).

---

## 2. Optimizations Applied (Phase 5)

1. **Persistent Thread-Local Keep-Alive Sessions ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):**
   - Replaced per-job `threading.local()` with module-level `_PERSISTENT_THREAD_LOCAL` (`pool_connections=32, pool_maxsize=32`) so worker threads reuse persistent HTTP keep-alive connections across jobs instead of closing and recreating sessions after every download.
2. **Shared `MediaValidationEngine` Pool ([api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py)):**
   - Added `_SHARED_MEDIA_VALIDATOR` reused across `run_download()` calls instead of instantiating a new `requests.Session()` per job.

*All fairness controls (`FairUserJobScheduler`, `FairConnectionBudget`, `GLOBAL_STREAM_BUDGET = 24`), per-user isolation, and UI behavior were preserved.*

---

## 3. Before / After Benchmark Comparison (Phase 6)

Executed [tests/real_world_verification.py](file:///mnt/d/git_movie_project_4b5907d/tests/real_world_verification.py) (`1, 5, 10, 20, 50` independent user sessions, `2 MB` Range files, `16 MB/s` server cap, `8 MB/s` per-connection cap):

| Users | Before Agg (MB/s) | After Agg (MB/s) | Before Avg (MB/s) | After Avg (MB/s) | Before P95 (s) | After P95 (s) | Before RAM (MB) | After RAM (MB) | Failed | Peak Streams |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 5.16 | **5.27** | 8.60 | **8.84** | 0.232 | **0.226** | 8.38 | 8.50 | 0 | 4 |
| 5 | 10.44 | **10.82** | 2.25 | **2.36** | 0.944 | **0.917** | 37.09 | **35.17** | 0 | 20 |
| 10 | 10.00 | **10.28** | 1.10 | **1.26** | 1.978 | **1.890** | 47.86 | **46.74** | 0 | 24 |
| 20 | 10.78 | 10.58 | 0.68 | 0.62 | 3.662 | 3.697 | 47.86 | **46.74** | 0 | 21 |
| 50 | 10.78 | 10.39 | 0.36 | 0.35 | 8.996 | 9.312 | 47.86 | **46.99** | 0 | 24 |

### Honest Assessment
- Eliminating per-job session teardown improved **1–10 user** throughput (**+2.1% to +3.6%** aggregate, **+14.5%** avg speed at 10 users) and trimmed peak RAM (**47.86 → 46.74–46.99 MB**).
- Under the `16 MB/s` server-side token bucket, aggregate throughput remains bounded around `10.3–10.8 MB/s` because the server-side `_TokenBucket` sleeps in `20 ms` intervals across 24 streams and `MediaValidationEngine` still performs a `HEAD` probe per job before `MovieDownloader` starts.
- On unthrottled local I/O (`tests/profile_pipeline.py`), the Python engine already sustains **`64.79–73.74 MB/s`** aggregate throughput with **`0.060–0.075 ms`** scheduler acquisition latency and **`677–769 MB/s`** disk write throughput.

---

## 4. Regression Verification

Executed `INFOJOY_DB_PATH=/tmp/infojoy_test_users.db PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py`:
- **172 passed, 0 failed** in `31.53s`.
