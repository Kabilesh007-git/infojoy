"""Progress calculation and snapshot helper for INFOJOY downloads."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class ProgressSnapshot:
    downloaded_bytes: int
    total_bytes: int
    percentage: float
    speed_bps: float
    eta_seconds: int | None
    elapsed_seconds: float

    def to_dict(self) -> dict:
        return {
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "percentage": self.percentage,
            "speed_bps": round(self.speed_bps, 2),
            "eta_seconds": self.eta_seconds,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


class ProgressManager:
    """Thread-safe tracker that never reports 100% until explicitly finalized."""

    def __init__(self, total_bytes: int = 0) -> None:
        self._lock = threading.Lock()
        self._total_bytes = max(0, int(total_bytes))
        self._downloaded_bytes = 0
        self._start_time = time.monotonic()
        self._verified = False

    def set_total(self, total_bytes: int) -> None:
        with self._lock:
            self._total_bytes = max(0, int(total_bytes))

    def add_bytes(self, count: int) -> ProgressSnapshot:
        with self._lock:
            self._downloaded_bytes += max(0, int(count))
            return self._build_locked()

    def mark_verified(self) -> ProgressSnapshot:
        with self._lock:
            self._verified = True
            return self._build_locked()

    def snapshot(self) -> ProgressSnapshot:
        with self._lock:
            return self._build_locked()

    def _build_locked(self) -> ProgressSnapshot:
        elapsed = max(0.001, time.monotonic() - self._start_time)
        speed = self._downloaded_bytes / elapsed
        if self._verified:
            pct = 100.0
            eta = 0
        elif self._total_bytes > 0:
            pct = min(99.9, round((self._downloaded_bytes / self._total_bytes) * 100.0, 2))
            remaining = max(0, self._total_bytes - self._downloaded_bytes)
            eta = int(remaining / speed) if speed > 0 else None
        else:
            pct = 0.0
            eta = None
        return ProgressSnapshot(
            downloaded_bytes=self._downloaded_bytes,
            total_bytes=self._total_bytes,
            percentage=pct,
            speed_bps=speed,
            eta_seconds=eta,
            elapsed_seconds=elapsed,
        )
