# INFOJOY — Independent Session Performance Report

**Date:** 2027-01-02  
**Scope:** End-to-end performance verification of INFOJOY's independent download session architecture (`1, 5, 10, 20, 50, 100` simultaneous users) plus cancellation latency and HTTP load testing.

---

## 1. Benchmark Methodology

- **End-to-End Session Harness ([tests/real_world_verification.py](file:///mnt/d/git_movie_project_4b5907d/tests/real_world_verification.py)):**
  - Each virtual user uses an independent Flask `test_client()` session (`ij_*` signed cookie), submits `POST /start_download` (creating an isolated `download_id` + `sessions/<download_id>/` directory), runs through `FairUserJobScheduler`, `MediaValidationEngine`, `MovieDownloader`, and `FairConnectionBudget` (`GLOBAL_STREAM_BUDGET = 24`), and polls `GET /download_status` until completion.
  - Controlled local `127.0.0.1` Range server with `16 MB/s` global cap, `8 MB/s` per-connection cap, and `2 MB` deterministic test files (never external production movie sources).
  - *Note:* These are controlled local Flask + loopback benchmarks, not production WAN or Vercel serverless capacity claims.

---

## 2. Measured End-to-End Session Results (1 → 100 Simultaneous Users)

| Simultaneous Users | Avg Speed (MB/s) | Min Speed (MB/s) | P95 Completion (s) | Aggregate Throughput (MB/s) | Failed | CPU % | Peak Traced RAM (MB) | Peak Active Streams | Wall Time (s) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 5.66 | 5.66 | 0.354 | 3.34 | 0 | 58.2% | 8.51 | 4 | 0.598 |
| 5 | 1.51 | 1.43 | 1.396 | 7.11 | 0 | 118.6% | 27.43 | 18 | 1.406 |
| 10 | 1.02 | 0.89 | 2.258 | 8.70 | 0 | 116.1% | 49.59 | 22 | 2.298 |
| 20 | 0.57 | 0.45 | 4.434 | 8.88 | 0 | 119.3% | 49.59 | 20 | 4.502 |
| 50 | 0.32 | 0.19 | 10.227 | 9.44 | 0 | 117.8% | 49.59 | 23 | 10.594 |
| 100 | 0.22 | 0.14 | 14.106 | 8.33 | 0 | 125.9% | 49.59 | 21 | 24.007 |

- **Cancellation Latency:** `POST /cancel_download` aborted an active stream and reached `cancelled` state in **`62.7 ms`**.
- **Memory Stability:** Peak traced memory plateaued at **`49.59 MB`** across `10, 20, 50, and 100` concurrent users.
- **Connection Budget Enforcement:** Peak active streams stayed strictly `<= 23` (`<= GLOBAL_STREAM_BUDGET = 24`) across all tiers, with **`0` failed downloads**.

---

## 3. Regression & Load Test Summary

- **Full Pytest Suite:** `INFOJOY_DB_PATH=/tmp/infojoy_test_users.db PYTHONPATH=.venv/Lib/site-packages python3 -m pytest -q --ignore=tests/load_test.py --ignore=tests/locustfile.py` — **178 passed, 0 failed** in `48.01s`.
- **HTTP Load Test (`tests/load_test.py`, Waitress):** `10 → 1,000` virtual users completed with **0.0% errors**, **0.0% timeouts**, `116.3 rps`, and `31.62 MB` peak RAM at 1,000 virtual users.
