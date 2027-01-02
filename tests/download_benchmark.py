"""Controlled local HTTP Range benchmark for MovieDownloader (1, 2, 5, 10, 20 simultaneous jobs).

Never uses external production movie sources.
Usage:
    PYTHONPATH=.venv/Lib/site-packages python3 tests/download_benchmark.py
"""

from __future__ import annotations

import json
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

PAYLOAD_SIZE = 4 * 1024 * 1024  # 4 MB deterministic test file
PAYLOAD = (b"INFOJOY_BENCHMARK_VIDEO_STREAM_0123456789ABCDEF" * ((PAYLOAD_SIZE // 46) + 1))[:PAYLOAD_SIZE]
TIERS = (1, 2, 5, 10, 20)


class _RangeHandler(BaseHTTPRequestHandler):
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
            chunk = PAYLOAD[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{PAYLOAD_SIZE}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(PAYLOAD_SIZE))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(PAYLOAD)


def _run_one(base_url: str, idx: int) -> dict:
    target = SimpleNamespace(
        f_link=f"{base_url}/bench_{idx}.mp4",
        movie_name=f"BenchMovie_{idx}",
        quality="1080p",
        details={"Movie": f"BenchMovie_{idx}"},
    )
    status_data = {}
    lock = threading.Lock()
    cancel_ev = threading.Event()
    dl = dl_mod.MovieDownloader(target, owner_id=f"bench_user_{idx}", job_id=f"job_{idx:02d}")
    t0 = time.perf_counter()
    try:
        dl.download(status_data, lock, cancel_event=cancel_ev)
        elapsed = max(time.perf_counter() - t0, 0.001)
        ok = bool(status_data.get("completed"))
        return {
            "ok": ok,
            "timeout": False,
            "mbps": (PAYLOAD_SIZE / (1024 * 1024)) / elapsed,
            "connections": int(status_data.get("connections") or 1),
        }
    except Exception as exc:
        elapsed = max(time.perf_counter() - t0, 0.001)
        return {
            "ok": False,
            "timeout": "timed out" in str(exc).lower(),
            "mbps": 0.0,
            "connections": 0,
        }


def run_benchmark() -> list[dict]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{port}"

    results = []
    tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):
            for tier in TIERS:
                cpu_t0 = time.process_time()
                wall_t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=tier) as pool:
                    futs = [pool.submit(_run_one, base_url, i) for i in range(tier)]
                    outcomes = [f.result() for f in as_completed(futs)]
                wall_elapsed = max(time.perf_counter() - wall_t0, 0.001)
                cpu_elapsed = max(time.process_time() - cpu_t0, 0.0)

                ok_speeds = [o["mbps"] for o in outcomes if o["ok"]]
                conns = [o["connections"] for o in outcomes if o["ok"]]
                failures = sum(1 for o in outcomes if not o["ok"])
                timeouts = sum(1 for o in outcomes if o["timeout"])
                _, peak_mem = tracemalloc.get_traced_memory()

                row = {
                    "concurrent_jobs": tier,
                    "avg_job_mbps": round(statistics.mean(ok_speeds), 2) if ok_speeds else 0.0,
                    "aggregate_mbps": round(sum(ok_speeds), 2),
                    "failure_pct": round((failures / tier) * 100.0, 2),
                    "timeout_pct": round((timeouts / tier) * 100.0, 2),
                    "cpu_pct": round((cpu_elapsed / wall_elapsed) * 100.0, 1),
                    "peak_mem_mb": round(peak_mem / (1024 * 1024), 2),
                    "avg_streams_per_job": round(statistics.mean(conns), 2) if conns else 0.0,
                    "elapsed_s": round(wall_elapsed, 3),
                }
                results.append(row)
                sys.stdout.write(json.dumps(row) + "\n")
                sys.stdout.flush()
    finally:
        tracemalloc.stop()
        server.shutdown()
        server.server_close()

    return results


if __name__ == "__main__":
    run_benchmark()
