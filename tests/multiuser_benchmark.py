"""Controlled multi-user fairness & scalability benchmark for INFOJOY.

Measures:
1. Progressive multi-user concurrency: 1, 2, 5, 10, 20, 50 simultaneous users.
2. Asymmetric fairness scenario: 1 heavy user (4 concurrent jobs) vs 3 light users (1 job each).

Uses a local bandwidth-throttled HTTP Range server on 127.0.0.1 (never external hosts).
Usage:
    PYTHONPATH=.venv/Lib/site-packages python3 tests/multiuser_benchmark.py
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import downloader as dl_mod
import security

PAYLOAD_SIZE = 2 * 1024 * 1024  # 2 MB deterministic Range-capable test file
PAYLOAD = (b"INFOJOY_MULTIUSER_BENCH_STREAM_0123456789ABCDEF" * ((PAYLOAD_SIZE // 47) + 1))[:PAYLOAD_SIZE]
USER_TIERS = (1, 2, 5, 10, 20, 50, 100)
SERVER_CAP_BYTES_PER_SEC = 16 * 1024 * 1024  # 16 MB/s controlled global upstream cap
PER_CONN_CAP_BYTES_PER_SEC = 8 * 1024 * 1024  # 8 MB/s per-connection cap


class _TokenBucket:
    """Thread-safe token bucket to simulate a fixed upstream bandwidth cap without multi-MB bursts."""

    def __init__(self, rate_bytes_per_sec: float, burst_bytes: float = 65536.0):
        self._rate = float(rate_bytes_per_sec)
        self._capacity = float(burst_bytes)
        self._tokens = 0.0
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._tokens = 0.0
            self._last = time.monotonic()

    def consume(self, nbytes: int) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                if self._tokens >= nbytes:
                    self._tokens -= nbytes
                    return
                wait_s = (nbytes - self._tokens) / self._rate
            time.sleep(min(wait_s, 0.02))


_BUCKET = _TokenBucket(SERVER_CAP_BYTES_PER_SEC, burst_bytes=65536.0)


class _ThrottledRangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(PAYLOAD_SIZE))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            s_str, e_str = spec.split("-", 1)
            start = int(s_str) if s_str else 0
            end = int(e_str) if e_str else PAYLOAD_SIZE - 1
            end = min(end, PAYLOAD_SIZE - 1)
            data = PAYLOAD[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{PAYLOAD_SIZE}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        else:
            data = PAYLOAD
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(PAYLOAD_SIZE))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        # Stream in 64 KB chunks through both per-connection and global upstream token buckets
        conn_bucket = _TokenBucket(PER_CONN_CAP_BYTES_PER_SEC, burst_bytes=65536.0)
        step = 65536
        for off in range(0, len(data), step):
            chunk = data[off : off + step]
            conn_bucket.consume(len(chunk))
            _BUCKET.consume(len(chunk))
            self.wfile.write(chunk)


def _jains_fairness(values: list[float]) -> float:
    if not values or sum(values) <= 0:
        return 0.0
    n = len(values)
    s = sum(values)
    sq = sum(v * v for v in values)
    return (s * s) / (n * sq)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil((p / 100.0) * len(ordered))) - 1))
    return ordered[idx]


def _run_job(base_url: str, owner_id: str, job_idx: int) -> dict:
    target = SimpleNamespace(
        f_link=f"{base_url}/movie_{owner_id}_{job_idx}.mp4",
        movie_name=f"Movie_{owner_id}_{job_idx}",
        quality="1080p",
        details={"Movie": f"Movie_{owner_id}_{job_idx}"},
    )
    status_data: dict = {}
    lock = threading.Lock()
    cancel_ev = threading.Event()
    dl = dl_mod.MovieDownloader(target, owner_id=owner_id, job_id=f"{owner_id}_{job_idx:03d}")

    t0 = time.perf_counter()
    ttfb_s = None
    peak_conns = 0

    def _poll_ttfb():
        nonlocal ttfb_s, peak_conns
        while not cancel_ev.is_set():
            with lock:
                dl_bytes = status_data.get("downloaded", 0)
                conns = int(status_data.get("connections") or 0)
                done = bool(status_data.get("completed") or status_data.get("cancelled") or status_data.get("error"))
            if conns > peak_conns:
                peak_conns = conns
            if dl_bytes > 0 and ttfb_s is None:
                ttfb_s = time.perf_counter() - t0
            if done:
                return
            time.sleep(0.01)

    poller = threading.Thread(target=_poll_ttfb, daemon=True)
    poller.start()
    try:
        dl.download(status_data, lock, cancel_event=cancel_ev)
        elapsed = max(time.perf_counter() - t0, 0.001)
        ok = bool(status_data.get("completed"))
        conns = max(peak_conns, int(status_data.get("connections") or 1))
        return {
            "owner_id": owner_id,
            "ok": ok,
            "elapsed_s": elapsed,
            "ttfb_s": ttfb_s if ttfb_s is not None else elapsed,
            "mbps": (PAYLOAD_SIZE / (1024 * 1024)) / elapsed if ok else 0.0,
            "connections": conns,
        }
    except Exception:
        elapsed = max(time.perf_counter() - t0, 0.001)
        return {
            "owner_id": owner_id,
            "ok": False,
            "elapsed_s": elapsed,
            "ttfb_s": elapsed,
            "mbps": 0.0,
            "connections": peak_conns,
        }
    finally:
        cancel_ev.set()
        poller.join(timeout=0.5)


def run_suite() -> dict:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ThrottledRangeHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    tier_rows = []
    asymmetric_row = {}
    tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):

            from download_engine.fair_scheduler import get_fair_connection_budget
            budget = get_fair_connection_budget()

            for users in USER_TIERS:
                _BUCKET.reset()
                budget.reset_peak()
                cpu_t0 = time.process_time()
                wall_t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=users) as pool:
                    futs = [pool.submit(_run_job, base_url, f"user_{u:02d}", 0) for u in range(users)]
                    outcomes = [f.result() for f in as_completed(futs)]
                wall_s = max(time.perf_counter() - wall_t0, 0.001)
                cpu_s = max(time.process_time() - cpu_t0, 0.0)
                _, peak_mem = tracemalloc.get_traced_memory()
                b_stats = budget.stats()

                ok_items = [o for o in outcomes if o["ok"]]
                speeds = [o["mbps"] for o in ok_items]
                elapsed_list = [o["elapsed_s"] for o in ok_items]
                ttfb_list = [o["ttfb_s"] for o in ok_items]
                failures = len(outcomes) - len(ok_items)
                wall_agg_mbps = ((len(ok_items) * PAYLOAD_SIZE) / (1024 * 1024)) / wall_s

                row = {
                    "users": users,
                    "avg_user_mbps": round(statistics.mean(speeds), 2) if speeds else 0.0,
                    "aggregate_wall_mbps": round(wall_agg_mbps, 2),
                    "avg_ttfb_ms": round(statistics.mean(ttfb_list) * 1000.0, 1) if ttfb_list else 0.0,
                    "avg_completion_s": round(statistics.mean(elapsed_list), 3) if elapsed_list else 0.0,
                    "p95_completion_s": round(_percentile(elapsed_list, 95), 3),
                    "cpu_pct": round((cpu_s / wall_s) * 100.0, 1),
                    "peak_mem_mb": round(peak_mem / (1024 * 1024), 2),
                    "peak_active_streams": b_stats["peak_total_streams"],
                    "leaked_streams": b_stats["total_streams"],
                    "failed_jobs": failures,
                    "jains_fairness": round(_jains_fairness(speeds), 4),
                    "wall_s": round(wall_s, 3),
                }
                tier_rows.append(row)
                print("TIER", json.dumps(row), flush=True)

            # Asymmetric scenario: 1 heavy user (4 concurrent jobs) vs 3 light users (1 job each)
            _BUCKET.reset()
            budget.reset_peak()
            tasks = [("heavy_user", j) for j in range(4)] + [(f"light_{i}", 0) for i in range(3)]
            wall_t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futs = [pool.submit(_run_job, base_url, uid, jid) for uid, jid in tasks]
                asym_outcomes = [f.result() for f in as_completed(futs)]
            asym_wall = max(time.perf_counter() - wall_t0, 0.001)

            per_user_mbps: dict[str, float] = {}
            per_user_conns: dict[str, int] = {}
            for o in asym_outcomes:
                uid = o["owner_id"]
                per_user_mbps[uid] = per_user_mbps.get(uid, 0.0) + o["mbps"]
                per_user_conns[uid] = per_user_conns.get(uid, 0) + o["connections"]

            heavy_mbps = per_user_mbps.get("heavy_user", 0.0)
            light_speeds = [v for k, v in per_user_mbps.items() if k.startswith("light_")]
            asymmetric_row = {
                "scenario": "1_heavy_4jobs_vs_3_light_1job",
                "heavy_user_mbps": round(heavy_mbps, 2),
                "heavy_user_conns": per_user_conns.get("heavy_user", 0),
                "light_user_avg_mbps": round(statistics.mean(light_speeds), 2) if light_speeds else 0.0,
                "light_user_avg_conns": round(statistics.mean([v for k, v in per_user_conns.items() if k.startswith("light_")]), 2),
                "user_jains_fairness": round(_jains_fairness(list(per_user_mbps.values())), 4),
                "heavy_to_light_ratio": round(heavy_mbps / max(statistics.mean(light_speeds), 0.01), 2),
                "wall_s": round(asym_wall, 3),
            }
            print("ASYM", json.dumps(asymmetric_row), flush=True)
    finally:
        tracemalloc.stop()
        server.shutdown()
        server.server_close()

    return {"tiers": tier_rows, "asymmetric": asymmetric_row}


if __name__ == "__main__":
    run_suite()
