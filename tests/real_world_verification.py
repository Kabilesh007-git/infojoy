"""Final real-world end-to-end performance verification for INFOJOY.

Exercises the actual Flask application (api/index.py):
- Independent user sessions (signed cookies -> distinct ij_* owner_ids)
- Signed details_token -> POST /start_download -> FairUserJobScheduler -> run_download -> MovieDownloader
- Polling GET /download_status?job_id=... until terminal state
- Mid-flight POST /cancel_download latency measurement
- Cross-user 403 isolation check

Uses a controlled local HTTP Range server on 127.0.0.1 (never external movie hosts).
Usage:
    INFOJOY_DB_PATH=/tmp/infojoy_rw_users.db PYTHONPATH=.venv/Lib/site-packages python3 tests/real_world_verification.py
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
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Ensure DB path is on local POSIX filesystem before importing api.index
os.environ.setdefault("INFOJOY_DB_PATH", "/tmp/infojoy_rw_users.db")

from api import index as web
from download_engine.fair_scheduler import get_fair_connection_budget
from download_engine.media_validator import MediaValidationResult
import downloader as dl_mod
import security

PAYLOAD_SIZE = 2 * 1024 * 1024  # 2 MB deterministic Range-capable test file
PAYLOAD = (b"INFOJOY_REAL_WORLD_VERIFY_0123456789ABCDEF" * ((PAYLOAD_SIZE // 42) + 1))[:PAYLOAD_SIZE]
TIERS = (1, 5, 10, 20, 50, 100)
SERVER_CAP_BPS = 16 * 1024 * 1024  # 16 MB/s controlled global cap
PER_CONN_CAP_BPS = 8 * 1024 * 1024  # 8 MB/s per-connection cap


class _TokenBucket:
    def __init__(self, rate_bps: float, burst_bytes: float = 65536.0):
        self._rate = float(rate_bps)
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


_BUCKET = _TokenBucket(SERVER_CAP_BPS)


class _ControlledMediaHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def do_HEAD(self):
        if self.path.startswith("/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(20 * 1024 * 1024))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(PAYLOAD_SIZE))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(20 * 1024 * 1024))
            self.end_headers()
            chunk = b"S" * 65536
            try:
                for _ in range(320):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return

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

        conn_bucket = _TokenBucket(PER_CONN_CAP_BPS)
        for off in range(0, len(data), 65536):
            chunk = data[off : off + 65536]
            conn_bucket.consume(len(chunk))
            _BUCKET.consume(len(chunk))
            self.wfile.write(chunk)


def _percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    ordered = sorted(vals)
    idx = min(len(ordered) - 1, max(0, int(math.ceil((p / 100.0) * len(ordered))) - 1))
    return ordered[idx]


def _make_details_token(url: str, title: str, quality: str = "1080p") -> str:
    return web._encode_state(
        {
            "id": title.lower(),
            "t": title,
            "q": quality,
            "qs": [quality],
            "l": url,
            "ct": "movie",
        },
        "details",
    )


def _run_user_download(base_url: str, user_idx: int) -> dict:
    client = web.app.test_client()
    url = f"{base_url}/movie_{user_idx}.mp4"
    token = _make_details_token(url, f"VerifyMovie_{user_idx}")

    t0 = time.perf_counter()
    r = client.post("/start_download", json={"details_token": token})
    if r.status_code != 200 or not (r.get_json() or {}).get("success"):
        return {"ok": False, "elapsed_s": time.perf_counter() - t0, "mbps": 0.0, "job_id": None, "client": client}

    job_id = r.get_json()["job_id"]
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        sr = client.get(f"/download_status?job_id={job_id}")
        data = sr.get_json() or {}
        if data.get("completed"):
            elapsed = max(time.perf_counter() - t0, 0.001)
            return {
                "ok": True,
                "elapsed_s": elapsed,
                "mbps": (PAYLOAD_SIZE / (1024 * 1024)) / elapsed,
                "job_id": job_id,
                "client": client,
            }
        if data.get("status") in ("failed", "error", "cancelled"):
            return {"ok": False, "elapsed_s": time.perf_counter() - t0, "mbps": 0.0, "job_id": job_id, "client": client}
        time.sleep(0.03)

    return {"ok": False, "elapsed_s": time.perf_counter() - t0, "mbps": 0.0, "job_id": job_id, "client": client}


def _fake_validate(url: str) -> MediaValidationResult:
    is_slow = "/slow" in url
    return MediaValidationResult(
        final_url=url,
        status_code=200,
        content_type="video/mp4",
        content_length=(20 * 1024 * 1024) if is_slow else PAYLOAD_SIZE,
        accept_ranges=not is_slow,
        etag="",
    )


def run_verification() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ControlledMediaHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    budget = get_fair_connection_budget()

    tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"INFOJOY_DOWNLOAD_DIR": tmpdir}), \
             patch.object(web, "validate_safe_url", return_value=(True, "")), \
             patch("download_integration.validate_safe_url", return_value=(True, "")), \
             patch("download_engine.media_validator.validate_safe_url", return_value=(True, "")), \
             patch("processing_unit.validate_safe_url", return_value=(True, "")), \
             patch.object(web, "_check_rate_limit", return_value=(True, 0)), \
             patch.object(dl_mod, "assert_safe_url", side_effect=lambda u, **kw: u), \
             patch.object(security, "assert_safe_url", side_effect=lambda u, **kw: u):

            for users in TIERS:
                _BUCKET.reset()
                budget.reset_peak()
                cpu0 = time.process_time()
                wall0 = time.perf_counter()

                with ThreadPoolExecutor(max_workers=min(users, 50)) as pool:
                    futs = [pool.submit(_run_user_download, base_url, i) for i in range(users)]
                    outcomes = [f.result() for f in as_completed(futs)]

                wall_s = max(time.perf_counter() - wall0, 0.001)
                cpu_s = max(time.process_time() - cpu0, 0.0)
                _, peak_mem = tracemalloc.get_traced_memory()
                b_stats = budget.stats()

                ok_items = [o for o in outcomes if o["ok"]]
                speeds = [o["mbps"] for o in ok_items]
                elapsed_list = [o["elapsed_s"] for o in ok_items]
                agg_mbps = ((len(ok_items) * PAYLOAD_SIZE) / (1024 * 1024)) / wall_s

                # Verify cross-user isolation on 2+ users
                if len(ok_items) >= 2:
                    r_forbid = ok_items[0]["client"].get(f"/download_status?job_id={ok_items[1]['job_id']}")
                    assert r_forbid.status_code == 403, f"Expected 403 cross-user isolation, got {r_forbid.status_code}"

                row = {
                    "users": users,
                    "avg_mbps": round(statistics.mean(speeds), 2) if speeds else 0.0,
                    "min_mbps": round(min(speeds), 2) if speeds else 0.0,
                    "p95_s": round(_percentile(elapsed_list, 95), 3),
                    "aggregate_mbps": round(agg_mbps, 2),
                    "failed": len(outcomes) - len(ok_items),
                    "cpu_pct": round((cpu_s / wall_s) * 100.0, 1),
                    "peak_mem_mb": round(peak_mem / (1024 * 1024), 2),
                    "peak_streams": b_stats["peak_total_streams"],
                    "wall_s": round(wall_s, 3),
                }
                print("VERIFY", json.dumps(row), flush=True)

            # Cancellation responsiveness test: 1 slow user
            slow_client = web.app.test_client()
            slow_tok = _make_details_token(f"{base_url}/slow_cancel.mp4", "SlowCancelTest")
            rs = slow_client.post("/start_download", json={"details_token": slow_tok})
            slow_jid = rs.get_json()["job_id"]

            # Wait until slow job is actively downloading
            for _ in range(50):
                st = (slow_client.get(f"/download_status?job_id={slow_jid}").get_json() or {})
                if st.get("status") == "downloading":
                    break
                time.sleep(0.02)

            t_cancel0 = time.perf_counter()
            rc = slow_client.post("/cancel_download", json={"job_id": slow_jid})
            assert rc.status_code == 200
            cancel_done_s = None
            for _ in range(100):
                st = (slow_client.get(f"/download_status?job_id={slow_jid}").get_json() or {})
                if st.get("cancelled") or st.get("status") == "cancelled":
                    cancel_done_s = time.perf_counter() - t_cancel0
                    break
                time.sleep(0.01)

            print(
                "CANCEL",
                json.dumps({
                    "cancelled": cancel_done_s is not None,
                    "cancel_latency_ms": round((cancel_done_s or 0.0) * 1000.0, 1),
                }),
                flush=True,
            )
    finally:
        tracemalloc.stop()
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    run_verification()
