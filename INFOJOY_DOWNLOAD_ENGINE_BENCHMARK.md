# INFOJOY — Download Engine Benchmark Report (Python vs. Go Prototype)

**Date:** 2027-01-02  
**Test Harness:**
- **Python:** [tests/download_benchmark.py](file:///mnt/d/git_movie_project_4b5907d/tests/download_benchmark.py) (`ThreadingHTTPServer` on `127.0.0.1`, 4 MB deterministic Range-capable payload, `INFOJOY_GLOBAL_STREAM_BUDGET=24`).
- **Go Prototype:** [services/go_downloader/cmd/bench/main.go](file:///mnt/d/git_movie_project_4b5907d/services/go_downloader/cmd/bench/main.go) (`net/http` Range server on `127.0.0.1`, identical 4 MB deterministic payload, `globalStreamBudget=24`).

---

## 1. Environment Status

- **Python Runtime:** `Python 3.14.4` — **Executed** in this session.
- **Python Regression Subset:** `tests/test_download_engine.py` + `tests/test_scalability_and_isolation.py` — **20 passed in 17.65s**.
- **Go Toolchain:** **Not installed** on this host (`which go` returned nothing; `apt-cache policy golang-go` reports `Installed: (none)`). Consequently, the Go prototype and benchmark were **built as source code** in [services/go_downloader/](file:///mnt/d/git_movie_project_4b5907d/services/go_downloader/go.mod) but **could not be compiled or executed** in this environment.

---

## 2. Controlled Concurrency Benchmark Results (1, 2, 5, 10, 20 Simultaneous Jobs)

### 2.1 Measured Python `MovieDownloader` Results

Executed via `PYTHONPATH=.venv/Lib/site-packages python3 tests/download_benchmark.py`:

| Simultaneous Jobs | Avg Job Speed (MB/s) | Aggregate Throughput (MB/s) | Completion Time (s) | Peak Traced Memory (MB) | CPU Usage (%) | Avg Streams / Job | Failure % | Timeout % |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 27.66 | 27.66 | 0.149 | 27.34 | 105.6% | 6 | 0.0% | 0.0% |
| 2 | 21.06 | 42.13 | 0.197 | 53.36 | 127.5% | 6 | 0.0% | 0.0% |
| 5 | 11.13 | 55.63 | 0.382 | 85.19 | 139.1% | 4 | 0.0% | 0.0% |
| 10 | 6.56 | 65.58 | 0.665 | 89.98 | 171.9% | 2 | 0.0% | 0.0% |
| 20 | 4.56 | 91.30 | 1.096 | 131.60 | 142.3% | 2 | 0.0% | 0.0% |

### 2.2 Go Prototype Results

| Simultaneous Jobs | Avg Job Speed (MB/s) | Aggregate Throughput (MB/s) | Completion Time (s) | Peak Heap Memory (MB) | CPU Usage (%) | Avg Streams / Job | Failure % | Timeout % |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | *Pending (`go` not installed)* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* |
| 2 | *Pending (`go` not installed)* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* |
| 5 | *Pending (`go` not installed)* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* |
| 10 | *Pending (`go` not installed)* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* |
| 20 | *Pending (`go` not installed)* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* |

---

## 3. Observations from Python Measurements

1. **Throughput Scaling:** Aggregate throughput scales from **27.66 MB/s** (1 job) to **91.30 MB/s** (20 jobs) with **0.0% failures** and **0.0% timeouts**.
2. **Memory Growth:** Peak traced memory grows ~4.8× from 1 job (**27.34 MB**) to 20 jobs (**131.60 MB**), driven by per-worker `requests.Session` objects and `WRITE_BUFFER_SIZE = 4 MB` file handles.
3. **CPU Overhead:** CPU usage stays above 100% across all tiers (**105.6%–171.9%**) due to multi-threaded Python HTTP streaming and `urllib3` overhead.

---

## 4. How to Run the Go Prototype Benchmark

Once Go 1.21+ is installed (`sudo apt-get install -y golang-go`), run the unit tests (covering HTTP `429` retry, immediate `context.Context` cancellation, SHA-256 integrity, and per-user isolation) and the 1–20 concurrency benchmark:

```bash
cd services/go_downloader
go test -v ./...
go run ./cmd/bench
```

To run the standalone Go download microservice against a local Redis instance:

```bash
cd services/go_downloader
INFOJOY_REDIS_ADDR=127.0.0.1:6379 INFOJOY_DOWNLOAD_DIR=../../downloads go run ./cmd/server
```
