"""Phases 1-4 CPU, Network, Disk, and Scheduler profiler for INFOJOY's download pipeline.

Profiles 10 concurrent users downloading 4 MB files from an unthrottled local Range server
(to expose Python/disk/network/scheduler bottlenecks without artificial server-side throttling).
Usage:
    INFOJOY_DB_PATH=/tmp/infojoy_prof.db PYTHONPATH=.venv/Lib/site-packages python3 tests/profile_pipeline.py
"""

from __future__ import annotations

import cProfile
import io
import os
import pstats
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("INFOJOY_DB_PATH", "/tmp/infojoy_prof.db")

from api import index as web
from download_engine.fair_scheduler import get_fair_connection_budget
from download_engine.media_validator import MediaValidationEngine
import downloader as dl_mod
import security

PAYLOAD_SIZE = 4 * 1024 * 1024
PAYLOAD = (b"INFOJOY_PROFILE_STREAM_0123456789ABCDEF" * ((PAYLOAD_SIZE // 39) + 1))[:PAYLOAD_SIZE]

NET_STATS_LOCK = threading.Lock()
NET_STATS = {"head": 0, "get_200": 0, "get_206": 0, "bytes_sent": 0}


class _FastRangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def do_HEAD(self):
        with NET_STATS_LOCK:
            NET_STATS["head"] += 1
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
            with NET_STATS_LOCK:
                NET_STATS["get_206"] += 1
                NET_STATS["bytes_sent"] += len(chunk)
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{PAYLOAD_SIZE}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(chunk)
        else:
            with NET_STATS_LOCK:
                NET_STATS["get_200"] += 1
                NET_STATS["bytes_sent"] += len(PAYLOAD)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(PAYLOAD_SIZE))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(PAYLOAD)


def run_profile() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FastRangeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"

    # Instrument FairConnectionBudget.acquire_stream wait time
    budget = get_fair_connection_budget()
    orig_acquire = budget.acquire_stream
    acquire_times: list[float] = []
    acq_lock = threading.Lock()

    def timed_acquire(*a, **kw):
        t0 = time.perf_counter()
        res = orig_acquire(*a, **kw)
        dt = time.perf_counter() - t0
        with acq_lock:
            acquire_times.append(dt)
        return res

    # Measure raw disk write throughput on tmpdir
    with tempfile.TemporaryDirectory() as tmpdir:
        disk_file = os.path.join(tmpdir, "disk_bench.bin")
        t_d0 = time.perf_counter()
        with open(disk_file, "wb", buffering=512 * 1024) as f:
            for _ in range(16):
                f.write(PAYLOAD)
        disk_write_s = max(time.perf_counter() - t_d0, 0.001)
        os.remove(disk_file)
        print(f"DISK_RAW_64MB_MBPS={(64.0 / disk_write_s):.2f} elapsed_s={disk_write_s:.3f}")

        pr = cProfile.Profile()
        with patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(budget, "acquire_stream", side_effect=timed_acquire), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):

            def _job(idx: int):
                t0 = time.perf_counter()
                val = MediaValidationEngine(resolve_dns=False, url_validator=lambda u, **kw: (True, "")).validate(
                    f"{base_url}/m_{idx}.mp4"
                )
                t_val = time.perf_counter() - t0
                target = SimpleNamespace(
                    f_link=f"{base_url}/m_{idx}.mp4",
                    movie_name=f"ProfMovie_{idx}",
                    quality="1080p",
                    details={"Movie": f"ProfMovie_{idx}"},
                    pre_validated=val,
                )
                dl = dl_mod.MovieDownloader(target, owner_id=f"prof_u_{idx}", job_id=f"prof_j_{idx}")
                st = {}
                t_dl0 = time.perf_counter()
                dl.download(st, threading.Lock())
                t_dl = time.perf_counter() - t_dl0
                return t_val, t_dl, bool(st.get("completed"))

            pr.enable()
            t_wall0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=10) as pool:
                futs = [pool.submit(_job, i) for i in range(10)]
                res = [f.result() for f in as_completed(futs)]
            wall_s = time.perf_counter() - t_wall0
            pr.disable()

        val_times = [r[0] for r in res]
        dl_times = [r[1] for r in res]
        print(f"E2E_10USERS wall_s={wall_s:.3f} agg_mbps={(40.0/wall_s):.2f} avg_validate_ms={1000*sum(val_times)/len(val_times):.1f} avg_dl_ms={1000*sum(dl_times)/len(dl_times):.1f}")
        print(f"NET_STATS {NET_STATS}")
        print(f"SCHED_ACQUIRE count={len(acquire_times)} avg_ms={1000*sum(acquire_times)/max(1,len(acquire_times)):.3f} max_ms={1000*max(acquire_times or [0]):.3f}")

        s = io.StringIO()
        pstats.Stats(pr, stream=s).sort_stats("tottime").print_stats(25)
        print("CPROFILE_TOTTIME_TOP25:")
        print(s.getvalue())

        s2 = io.StringIO()
        pstats.Stats(pr, stream=s2).sort_stats("cumtime").print_stats(25)
        print("CPROFILE_CUMTIME_TOP25:")
        print(s2.getvalue())

    srv.shutdown()
    srv.server_close()


if __name__ == "__main__":
    run_profile()
