"""Progressive load test script for INFOJOY (stdlib only, no external deps).

Starts a local HTTP server (Waitress when installed) serving the INFOJOY Flask app
and progressively tests 10 -> 50 -> 100 -> 250 -> 500 -> 1,000 concurrent virtual users
against safe, read-only endpoints (/, /features, /about, /robots.txt, /sitemap.xml, /health).

Never hits external movie providers.

Usage:
    python tests/load_test.py
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import threading
import time
import tracemalloc
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.index import app

PATHS = ("/", "/features", "/about", "/robots.txt", "/sitemap.xml", "/health")
TIERS = (10, 25, 50, 100, 250, 500, 1000)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(round((pct / 100.0) * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def _run_server(port: int, server_mode: str = "waitress"):
    if server_mode == "waitress":
        from waitress import serve
        serve(
            app,
            host="127.0.0.1",
            port=port,
            threads=64,
            connection_limit=1024,
            backlog=1024,
            channel_timeout=60,
        )
        return
    app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False)


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _single_request(base_url: str, path: str, timeout: float = 10.0) -> tuple[bool, bool, float]:
    url = base_url + path
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            resp.read()
            ok = 200 <= resp.status < 400
            return ok, False, (time.perf_counter() - t0) * 1000.0
    except urllib.error.URLError as exc:
        is_timeout = "timed out" in str(exc).lower()
        return False, is_timeout, (time.perf_counter() - t0) * 1000.0
    except Exception as exc:
        is_timeout = "timed out" in str(exc).lower()
        return False, is_timeout, (time.perf_counter() - t0) * 1000.0


def run_load_test(port: int = 5055, tiers=TIERS) -> list[dict]:
    try:
        import waitress  # noqa: F401
        server_mode = "waitress"
    except ImportError:
        server_mode = "werkzeug"

    tracemalloc.start()
    server_thread = threading.Thread(target=_run_server, args=(port, server_mode), daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{port}"

    # Wait until ready
    for _ in range(40):
        ok, _, _ = _single_request(base_url, "/health", timeout=2.0)
        if ok:
            break
        time.sleep(0.1)

    results = []
    for users in tiers:
        latencies = []
        errors = 0
        timeouts = 0
        t_start = time.perf_counter()

        # Cap client thread pool at 200 so local OS doesn't exhaust threads before measuring server
        worker_threads = min(users, 200)
        with ThreadPoolExecutor(max_workers=worker_threads) as pool:
            futures = [
                pool.submit(_single_request, base_url, PATHS[i % len(PATHS)], 10.0)
                for i in range(users)
            ]
            for fut in as_completed(futures):
                ok, is_to, ms = fut.result()
                latencies.append(ms)
                if not ok:
                    errors += 1
                if is_to:
                    timeouts += 1

        # Track HTTP errors cleanly
        elapsed = max(time.perf_counter() - t_start, 0.001)
        latencies.sort()
        cur_mem, peak_mem = tracemalloc.get_traced_memory()
        row = {
            "server": server_mode,
            "virtual_users": users,
            "requests": users,
            "elapsed_s": round(elapsed, 3),
            "rps": round(users / elapsed, 1),
            "avg_ms": round(statistics.mean(latencies), 2),
            "median_ms": round(statistics.median(latencies), 2),
            "p95_ms": round(_percentile(latencies, 95), 2),
            "p99_ms": round(_percentile(latencies, 99), 2),
            "error_rate_pct": round((errors / users) * 100.0, 2),
            "timeout_rate_pct": round((timeouts / users) * 100.0, 2),
            "peak_mem_mb": round(peak_mem / (1024 * 1024), 2),
        }
        results.append(row)
        sys.stdout.write(json.dumps(row) + "\n")
        sys.stdout.flush()

    tracemalloc.stop()
    return results


if __name__ == "__main__":
    run_load_test()
