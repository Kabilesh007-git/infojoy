# INFOJOY — Go Download Engine Migration Analysis

**Date:** 2027-01-02  
**Scope:** Architectural evaluation of replacing Python `MovieDownloader` (`downloader.py`) with a dedicated Go download microservice (`services/go_downloader/`), preserving the existing Flask API, frontend, movie search/details/quality selection, authentication, Redis job management, progress UI, and download history.

---

## 1. Executive Summary & Recommendation

**Current Verdict: Do NOT migrate yet — complete Go benchmark verification first.**

In this environment, the Go toolchain (`golang-go`) is not installed (`apt-cache policy golang-go` reports `Installed: (none)`), so the standalone Go prototype in [services/go_downloader/](file:///mnt/d/git_movie_project_4b5907d/services/go_downloader/go.mod) could not be compiled or executed against the controlled local HTTP Range benchmark. Per migration safety rules, **migration is only recommended if measurable improvements justify the additional operational complexity**.

### What We Observed in the Existing Python Pipeline
1. **Recent Python Optimizations Already Mitigated Major Bottlenecks:**
   - [downloader.py](file:///mnt/d/git_movie_project_4b5907d/downloader.py) enforces `GLOBAL_STREAM_BUDGET = 24` (`_choose_worker_count`), scaling per-job parallel streams from 6 down to 2 under 10–20 concurrent downloads.
   - [api/index.py](file:///mnt/d/git_movie_project_4b5907d/api/index.py) passes `pre_validated` metadata from `MediaValidationEngine.validate()` to skip duplicate probe round-trips.
   - [job_store.py](file:///mnt/d/git_movie_project_4b5907d/job_store.py) provides `RedisJobStore` with `ConnectionPool` (up to 64 connections), atomic `claim_active_key` / `release_active_key` (Lua CAS), and stale-key pruning in `list_owner_snapshots()`.
   - Controlled Python benchmarks (`tests/download_benchmark.py`, 4 MB Range files, 1–20 concurrent jobs) achieved **0.0% failures**, **0.0% timeouts**, and **91.30 MB/s** aggregate throughput at 20 concurrent jobs.
2. **Remaining Structural Limitations in Python `MovieDownloader`:**
   - **Memory Footprint per Job:** Each `MovieDownloader` instantiates a `requests.Session()` plus per-thread `threading.local()` `requests.Session()` (`pool_connections=16, pool_maxsize=16`) and opens `.part` files with `WRITE_BUFFER_SIZE = 4 MB` per worker thread. At 20 concurrent jobs, `tracemalloc` peak memory reached **131.60 MB** for 4 MB payloads.
   - **CPU & GIL Contention:** Python CPU utilization reached **105.6%–171.9%** across 1–20 jobs due to `urllib3`/`requests` chunk iteration (`512 KB` reads), thread context switching, and GIL contention.
   - **Unbounded Thread Spawning in Flask:** `api/index.py` still spawns raw `threading.Thread` instances per download job rather than a bounded worker queue, and runs a separate `_watch_external_cancel` polling thread (`1.0s` interval) when Redis is enabled.

---

## 2. Preserved Architecture vs. Proposed Architecture

### Preserved Components (Zero Breaking Changes)
- **Flask API & Frontend:** `api/index.py`, `templates/`, `public/static/js/` remain the single entrypoint for UI, auth, search, movie details, quality selection, `/status`, `/api/download_jobs`, and download history.
- **Job & Auth Stores:** `job_store.py` (`RedisJobStore` key schema `infojoy:job:*`) and `user_store.py` (`infojoy_users.db`) remain intact.
- **Storage Isolation:** `storage.py` (`u_<sha256[:16]>` per-owner directories) is matched identically by the Go prototype's `OwnerStorageTag()`.

### Proposed Microservice Topology
```text
Flask API (api/index.py)
  ├─ Movie Search / Details / Auth / Quality Selection
  ├─ Pipeline Stage 1–5 URL Resolution & SSRF Validation
  └─ Enqueue Job -> Redis (infojoy:queue:downloads + infojoy:job:<id>)
                        │
                        ▼
               Go Download Service (services/go_downloader)
                 ├─ Bounded Worker Pool (INFOJOY_GO_MAX_JOBS)
                 ├─ Shared http.Transport + Global Stream Budget
                 ├─ Range Downloader (WriteAt to pre-allocated .part)
                 ├─ Redis Snapshot & Cancel Sync (infojoy:job:*)
                 └─ Persistent Storage (downloads/u_<hash>/)
```

---

## 3. Technical Comparison: Python `MovieDownloader` vs. Go Prototype

| Dimension | Existing Python (`downloader.py`) | Go Prototype (`services/go_downloader/`) |
|---|---|---|
| **HTTP Connection Management** | Per-thread `requests.Session()` (`pool_maxsize=16`) via `threading.local()`; no cross-job connection sharing. | Single shared `http.Transport` (`MaxIdleConns: 128`, `MaxIdleConnsPerHost: 32`, HTTP/2 enabled) across all jobs and workers. |
| **Streaming & Disk I/O** | `resp.raw.read(512 KB)` + per-worker `open(..., buffering=4 MB)` handle. | Fixed `256 KB` reusable buffer per goroutine + `os.File.WriteAt` into pre-truncated `.part` file (no 4 MB user-space write buffer per worker). |
| **Concurrent HTTP Requests** | OS `threading.Thread` workers (`GLOBAL_STREAM_BUDGET = 24`). | Lightweight goroutines (`GLOBAL_STREAM_BUDGET = 24`) + bounded job channel (`WorkerPool`). |
| **Range Request Handling** | `HEAD` / `GET 0-0` probe + dynamic `2–8 MB` segment queue (`MAX_SEGMENTS = 256`). | `HEAD` / `GET 0-0` probe + dynamic `2–8 MB` segment channel; falls back to single-stream `GET` if `Accept-Ranges` is absent or size `< 2 MB`. |
| **Memory Consumption** | Measured **27.34 MB** (1 job) → **131.60 MB** (20 jobs) via `tracemalloc`. | Expected lower baseline (no interpreter/GIL, shared transport, `256 KB` buffer/worker); **requires live measurement**. |
| **CPU Utilization** | Measured **105.6%–171.9%** on 4 MB local Range benchmark. | Compiled native I/O loop; **requires live measurement**. |
| **Cancellation** | `threading.Event` + closing tracked `requests.Response` objects + 1s Redis poll thread. | `context.Context` propagation immediately aborts `http.Client.Do` and `Body.Read`, cleaning `.part` files deterministically. |
| **Retry Handling** | Up to 5 retries on `429`/`503` (`Retry-After` + backoff), 4 retries per segment with session reset. | Up to 5 retries on `429`/`503` (`Retry-After` + jittered exponential backoff), 4 retries per segment. |
| **Download Integrity** | Size check against `Content-Length` + atomic `os.replace` on finalize. | Size check (`os.Stat`) + optional SHA-256 verification (`VerifySHA`) + atomic `os.Rename` under `finalizeMu`. |
| **Multi-User Isolation** | `u_<sha256[:16]>` folder + `<file>.<owner_tag>.part` + `JobStore.claim_active_key`. | Identical `u_<sha256[:16]>` folder + `<file>.<owner_tag>.part` naming in `resolvePaths()`. |

---

## 4. Operational Complexity & Risks of Migration

1. **Deployment Footprint:** Introduces a second runtime/binary (`infojoy-go-downloader`) alongside Gunicorn/Waitress and requires Redis (`INFOJOY_REDIS_URL`) to be mandatory rather than optional.
2. **Serverless Incompatibility:** Vercel (`vercel.json`) cannot run a persistent Go background daemon; the Go service would need a dedicated VM/container (e.g., Docker/systemd/Fly.io).
3. **SSRF & Pipeline Coupling:** Stage 1–5 resolution (`download_engine/pipeline/`) and `security.validate_safe_url` currently live in Python. In the proposed architecture, Flask must still perform URL resolution/validation before enqueuing to Redis, or SSRF IP pinning must be duplicated in Go.
4. **S3 / Object Storage:** `storage.py` supports `S3CompatibleStorage` via `boto3`. If S3 is used in production, the Go service would also need S3 multipart upload support.

---

## 5. Next Steps Before Any Migration Decision

1. Install Go 1.21+ on the target host (`sudo apt-get install golang-go`).
2. Run the Go unit tests and benchmark (`cd services/go_downloader && go test ./... && go run ./cmd/bench`).
3. Populate the Go columns in [INFOJOY_DOWNLOAD_ENGINE_BENCHMARK.md](file:///mnt/d/git_movie_project_4b5907d/INFOJOY_DOWNLOAD_ENGINE_BENCHMARK.md) and verify whether Go delivers sufficient throughput, memory, and CPU gains to justify operating a separate microservice.
