# INFOJOY — Download Performance & Reliability Report

**Date:** 2027-01-02  
**Scope:** Download engine optimization, multi-user isolation, structured error diagnostics, controlled concurrency benchmarking, and regression testing.

---

## 1. Root Causes Identified

1. **Duplicate Probe Round-Trip per Download:** `run_download()` (`api/index.py`) ran `MediaValidationEngine.validate()` (creating a fresh `requests.Session()` and issuing `HEAD`/`GET`), and then `MovieDownloader.download()` (`downloader.py`) ran `_probe_url()` again on a new session, adding extra latency before transfer started.
2. **Unbounded Concurrent Streams Across Jobs:** `MovieDownloader._choose_worker_count()` selected up to 12 streams per job without considering how many other download jobs were active simultaneously. Under 10–20 concurrent downloads, total upstream connections could spike to 120–240 simultaneous TCP/TLS streams, triggering upstream HTTP 429/503 throttling and thread contention.
3. **Misclassified Download Errors:** `run_download()` (`api/index.py`) mapped all `requests.exceptions.HTTPError` exceptions to `RESOURCE_UNAVAILABLE` and `ConnectionError` to a generic message, hiding HTTP `403`, `404`, `429`, `5xx`, DNS failures, incomplete-download verification failures, and storage errors. `MovieDownloader.set_error()` also omitted `error_code`.
4. **Wall-Clock & List Overhead in Speed/ETA:** `MovieDownloader._compute_metrics()` used `time.time()` (subject to wall-clock adjustments) and `list.pop(0)` instead of `time.monotonic()` and `collections.deque`.

---

## 2. Optimizations Implemented

- **Adaptive Concurrency ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):** Added thread-safe active job tracking (`get_active_download_count()`) and `GLOBAL_STREAM_BUDGET` (`24` default, configurable via `INFOJOY_GLOBAL_STREAM_BUDGET`) so single/dual downloads use full 6–12x parallel streams while 5–20 simultaneous downloads scale down smoothly (`24 // active`, minimum 2 streams/job) to prevent upstream throttling.
- **Probe Reuse ([api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py), [downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):** `run_download()` passes the `MediaValidationResult` via `target_data.pre_validated`, allowing `MovieDownloader._probe_url()` to skip the redundant second `HEAD` + `GET 0-0` probe when size and range support are already confirmed.
- **Configurable Timeouts & Monotonic Metrics ([downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py)):** Added `INFOJOY_CONNECT_TIMEOUT` (default `8.0s`) and `INFOJOY_READ_TIMEOUT` (default `20.0s`), and switched `_compute_metrics()` to `time.monotonic()` + `collections.deque`.
- **Structured Error Diagnostics ([download_engine/errors.py](file:///mnt/d/git_movie_project_4b5907d/download_engine/errors.py), [downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py), [api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py)):**
  - Added `DNS_FAILURE`, `RATE_LIMITED`, `UPSTREAM_SERVER_ERROR`, and `WORKER_QUEUE_EXHAUSTED` to `DownloadErrorCode`.
  - Added `classify_download_error()` to accurately classify timeouts, DNS failures, HTTP `403`/`404`/`429`/`5xx`, incomplete downloads (`FILE_VERIFICATION_FAILED`), and disk/storage errors (`STORAGE_ERROR`).

---

## 3. Multi-User & Multi-Browser Isolation

Verified via [tests/test_scalability_and_isolation.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_scalability_and_isolation.py) and [tests/test_multiuser_and_watermark.py](file:///mnt/d/git_movie_project_4b5907d/tests/test_multiuser_and_watermark.py):
- Independent sessions (simulating Edge, Opera, Chrome, and authenticated users) receive distinct `ij_*` owner IDs and isolated `u_<hash>` storage folders.
- Cross-user `/download_status` and `/cancel_download` requests are rejected with HTTP `403`.
- Duplicate active downloads for the same `(owner_id, content_key)` are atomically deduplicated via `JobStore.claim_active_key()`.

---

## 4. Controlled Concurrency Benchmark Results

Executed `PYTHONPATH=.venv/Lib/site-packages python3 tests/download_benchmark.py` against a local `ThreadingHTTPServer` serving 4 MB Range-capable test files (`PAYLOAD_SIZE = 4 MB`), measuring `1, 2, 5, 10, 20` simultaneous downloads:

| Simultaneous Jobs | Avg Speed / Job (MB/s) | Aggregate Throughput (MB/s) | Avg Streams / Job | Failure % | Timeout % | CPU % | Peak Memory (MB) | Elapsed (s) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 21.10 | 21.10 | 6 | 0.0% | 0.0% | 128.4% | 26.52 | 0.200 |
| 2 | 14.39 | 28.78 | 6 | 0.0% | 0.0% | 169.2% | 51.25 | 0.288 |
| 5 | 8.20 | 41.02 | 4 | 0.0% | 0.0% | 158.9% | 89.41 | 0.515 |
| 10 | 5.56 | 55.61 | 2 | 0.0% | 0.0% | 168.9% | 91.21 | 0.827 |
| 20 | 3.04 | 60.83 | 2 | 0.0% | 0.0% | 152.1% | 129.33 | 1.608 |

*Note: Benchmarks were conducted against a controlled local HTTP Range server rather than external production movie hosts.*

---

## 5. Regression Testing

- **Compilation Check:** `python3 -m py_compile` passed on all modified modules.
- **Full Test Suite:** Executed `PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py` — **160 passed, 0 failed** in `36.28s`, covering movie search, details, quality selection, download initiation/progress/pause-resume/cancellation, error diagnostics, user auth, and multi-user isolation.
