# INFOJOY — Load Test & Scalability Report

**Date:** 2026-12-25
**Script:** `tests/load_test.py` (stdlib `ThreadPoolExecutor` + `urllib`, no external providers hit)
**Target Endpoints:** `/`, `/features`, `/about`, `/robots.txt`, `/sitemap.xml`, `/health` (round-robin, gzip enabled)

## 1. Root Cause of Previous 500/1,000-VU Errors

The previous run hit **14.0% errors at 500 VUs** and **20.3% errors at 1,000 VUs** because `waitress` was **not installed** in `.venv`, so `tests/load_test.py` fell back to Flask's single-process **Werkzeug development server** (small socket listen backlog and weak concurrency handling under burst traffic).

## 2. Before vs. After: Werkzeug Dev Server vs. Waitress WSGI (`threads=64, connection_limit=1024, backlog=1024`)

### Waitress 3.0.2 (Verified Current Run)

| Virtual Users | Requests | Elapsed (s) | RPS | Avg (ms) | Median (ms) | P95 (ms) | P99 (ms) | Error Rate | Timeout Rate | Peak Mem (MB) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 10 | 0.218 | 46.0 | 151.88 | 185.85 | 215.38 | 215.38 | **0.0%** | 0.0% | 3.13 |
| 50 | 50 | 0.214 | 233.4 | 73.50 | 80.72 | 99.22 | 108.61 | **0.0%** | 0.0% | 4.59 |
| 100 | 100 | 0.454 | 220.2 | 162.80 | 193.56 | 228.89 | 231.22 | **0.0%** | 0.0% | 9.51 |
| 250 | 250 | 1.074 | 232.8 | 365.92 | 405.70 | 536.54 | 543.92 | **0.0%** | 0.0% | 22.69 |
| 500 | 500 | 2.186 | 228.7 | 589.20 | 678.45 | 793.97 | 797.36 | **0.0%** | 0.0% | 28.38 |
| 1000 | 1000 | 5.267 | 189.8 | 883.95 | 925.97 | 1096.17 | 1109.42 | **0.0%** | 0.0% | 29.58 |

### Comparison at 500 & 1,000 Virtual Users

| Tier | Werkzeug Errors | Waitress Errors | Werkzeug RPS | Waitress RPS | Werkzeug P99 | Waitress P99 | Werkzeug Peak Mem | Waitress Peak Mem |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 VUs | 14.0% | **0.0%** | 49.5 | **228.7 (4.6x)** | 5,140.07 ms | **797.36 ms** | 47.97 MB | **28.38 MB** |
| 1,000 VUs | 20.3% | **0.0%** | 53.5 | **189.8 (3.5x)** | 5,114.70 ms | **1,109.42 ms** | 49.14 MB | **29.58 MB** |

## 3. Scalability Architecture Added

- Added [job_store.py](file:///d:/git_movie_project_4b5907d/job_store.py) with a pluggable `BaseJobStore` interface:
  - `InMemoryJobStore` (default, zero extra production dependencies, TTL + bounded size) for single-process Waitress/Gunicorn deployments.
  - `RedisJobStore` (optional, activates automatically when `INFOJOY_REDIS_URL` or `REDIS_URL` is set and the optional `redis` package is installed; falls back safely to `InMemoryJobStore` with a warning if unreachable).
- Exposed active job-store health status via `/health` (`job_store: {backend, ok}`).

## 4. Verified Results vs. Estimates

- **Verified:** **1,000 concurrent virtual HTTP users** hitting INFOJOY's cached read-only pages on Waitress 3.0.2 achieved **0.0% errors**, **0.0% timeouts**, **189.8 RPS**, and **29.58 MB peak traced memory**.
- **Verified:** **20 parallel local mock HTTP Range downloads** (3 MB each) completed with zero corruption and zero file overwrites.
- **Not Verified / Separate Concern:** **1,000 simultaneous real movie downloads** are *not* claimed or verified. Real downloads are bound by upstream provider rate limits, outbound bandwidth, disk I/O, and Vercel's `60s` / `4.5 MB` serverless limits. For multi-instance server-side downloads at scale, deploy a Redis instance + dedicated persistent worker queue outside Vercel serverless functions.
- **Locust Ready:** `locust 2.48.0` is now installed in `.venv` for interactive/staged runs via `locust -f tests/locustfile.py --host=http://127.0.0.1:5000`.
