"""Real-Time Closed-Loop Worker Feedback Tracker for OR-Tools MILP.

Fuses per-response worker execution telemetry (active_task_count, current_queue_length,
exec_ms, queue_ms) and HTTP 503 backpressure signals between 1.5s psutil heartbeats.
Thread-safe, immutable snapshot outputs, reset cleanly between test phases.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

_DEFAULT_EWMA_ALPHA: float = 0.25
_DEFAULT_BACKPRESSURE_SEC: float = 1.5
_MAX_TRACKED_WORKERS: int = 128


def _normalize_task_bucket(task_type: str | None) -> str:
    cleaned = str(task_type or "light").strip().lower()
    if cleaned in ("heavy", "hash", "hashing", "cpu_intensive", "memory_intensive", "balanced_compute"):
        return "heavy"
    return "light"


@dataclass(frozen=True, slots=True)
class WorkerFeedbackSnapshot:
    """Immutable real-time feedback snapshot for a single worker."""

    worker_id: str
    live_active: int | None
    live_queue: int | None
    live_ts_mono: float | None
    ewma_exec_ms: float | None
    ewma_samples: int
    ewma_queue_ms: float | None
    busy_ms: float
    is_backpressured: bool


class WorkerFeedbackTracker:
    """Tracks real-time per-worker execution feedback and 503 backpressure signals."""

    def __init__(self, ewma_alpha: float = _DEFAULT_EWMA_ALPHA) -> None:
        self._alpha = max(0.05, min(0.95, float(ewma_alpha)))
        self._lock = threading.Lock()
        self._live_counts: dict[str, tuple[int, int, float]] = {}
        self._ewma_exec: dict[tuple[str, str], float] = {}
        self._ewma_counts: dict[tuple[str, str], int] = {}
        self._ewma_queue: dict[str, float] = {}
        self._busy_ms: dict[str, float] = {}
        self._backpressure_until: dict[str, float] = {}

    def _evict_if_over_cap(self, worker_id: str) -> None:
        """Bound tracked workers to prevent unbounded memory growth under worker ID churn."""
        if worker_id in self._busy_ms or len(self._busy_ms) < _MAX_TRACKED_WORKERS:
            return
        oldest = next(iter(self._busy_ms))
        self._busy_ms.pop(oldest, None)
        self._live_counts.pop(oldest, None)
        self._ewma_queue.pop(oldest, None)
        self._backpressure_until.pop(oldest, None)
        self._ewma_exec.pop((oldest, "light"), None)
        self._ewma_exec.pop((oldest, "heavy"), None)
        self._ewma_counts.pop((oldest, "light"), None)
        self._ewma_counts.pop((oldest, "heavy"), None)

    def record_success(
        self,
        worker_id: str,
        *,
        task_type: str,
        exec_ms: float,
        queue_ms: float = 0.0,
        active_task_count: int | None = None,
        queue_length: int | None = None,
        queue_capacity: int | None = None,
        now_mono: float | None = None,
    ) -> None:
        """Fuse a completed worker HTTP 200 response into real-time feedback state."""
        ts = now_mono if now_mono is not None else time.monotonic()
        bucket = _normalize_task_bucket(task_type)
        raw_exec = float(exec_ms)
        raw_queue = float(queue_ms)
        safe_exec = max(0.0, raw_exec) if math.isfinite(raw_exec) else 0.0
        safe_queue = max(0.0, raw_queue) if math.isfinite(raw_queue) else 0.0

        with self._lock:
            self._evict_if_over_cap(worker_id)
            if active_task_count is not None and queue_length is not None:
                safe_active = max(0, int(active_task_count))
                safe_qlen = max(0, int(queue_length))
                self._live_counts[worker_id] = (safe_active, safe_qlen, ts)

                # Clear 503 backpressure immediately once worker reports free queue headroom
                if queue_capacity is None or queue_capacity < 2:
                    if safe_qlen == 0:
                        self._backpressure_until.pop(worker_id, None)
                elif safe_qlen < int(queue_capacity) - 1:
                    self._backpressure_until.pop(worker_id, None)
            else:
                self._backpressure_until.pop(worker_id, None)

            key = (worker_id, bucket)
            prev_exec = self._ewma_exec.get(key)
            if prev_exec is None:
                self._ewma_exec[key] = safe_exec
            else:
                self._ewma_exec[key] = (
                    self._alpha * safe_exec + (1.0 - self._alpha) * prev_exec
                )
            self._ewma_counts[key] = self._ewma_counts.get(key, 0) + 1

            prev_q = self._ewma_queue.get(worker_id)
            if prev_q is None:
                self._ewma_queue[worker_id] = safe_queue
            else:
                self._ewma_queue[worker_id] = (
                    self._alpha * safe_queue + (1.0 - self._alpha) * prev_q
                )

            self._busy_ms[worker_id] = self._busy_ms.get(worker_id, 0.0) + safe_exec

    def record_rejection_503(
        self,
        worker_id: str,
        *,
        now_mono: float | None = None,
        cooldown_sec: float = _DEFAULT_BACKPRESSURE_SEC,
    ) -> None:
        """Immediately flag `worker_id` as queue-saturated upon HTTP 503."""
        ts = now_mono if now_mono is not None else time.monotonic()
        raw_cd = float(cooldown_sec)
        safe_cd = (
            min(30.0, max(0.1, raw_cd))
            if math.isfinite(raw_cd)
            else _DEFAULT_BACKPRESSURE_SEC
        )
        until = ts + safe_cd
        with self._lock:
            self._evict_if_over_cap(worker_id)
            existing = self._backpressure_until.get(worker_id, 0.0)
            self._backpressure_until[worker_id] = max(existing, until)

    def clear_backpressure_if_headroom(
        self,
        worker_id: str,
        *,
        queue_length: int,
        queue_capacity: int | None,
    ) -> None:
        """Clear 503 backpressure when a fresh psutil heartbeat confirms queue headroom."""
        safe_q = max(0, int(queue_length))
        has_headroom = (
            safe_q == 0
            if (queue_capacity is None or int(queue_capacity) < 2)
            else safe_q < int(queue_capacity) - 1
        )
        if not has_headroom:
            return
        with self._lock:
            self._backpressure_until.pop(worker_id, None)

    def get_worker_signals(
        self,
        worker_id: str,
        task_type: str = "light",
        *,
        now_mono: float | None = None,
    ) -> WorkerFeedbackSnapshot:
        """Return an immutable real-time feedback snapshot for `worker_id`."""
        ts = now_mono if now_mono is not None else time.monotonic()
        bucket = _normalize_task_bucket(task_type)
        with self._lock:
            live = self._live_counts.get(worker_id)
            bp_until = self._backpressure_until.get(worker_id, 0.0)
            if bp_until > 0.0 and ts >= bp_until:
                self._backpressure_until.pop(worker_id, None)
                bp_until = 0.0
            ewma_exec = self._ewma_exec.get((worker_id, bucket))
            ewma_cnt = self._ewma_counts.get((worker_id, bucket), 0)
            ewma_q = self._ewma_queue.get(worker_id)
            busy = self._busy_ms.get(worker_id, 0.0)

        return WorkerFeedbackSnapshot(
            worker_id=worker_id,
            live_active=live[0] if live is not None else None,
            live_queue=live[1] if live is not None else None,
            live_ts_mono=live[2] if live is not None else None,
            ewma_exec_ms=round(ewma_exec, 3) if ewma_exec is not None else None,
            ewma_samples=ewma_cnt,
            ewma_queue_ms=round(ewma_q, 3) if ewma_q is not None else None,
            busy_ms=round(busy, 3),
            is_backpressured=ts < bp_until,
        )

    def reset(self) -> None:
        """Clear all per-phase execution feedback, EWMA stats, and 503 backpressure flags."""
        with self._lock:
            self._live_counts.clear()
            self._ewma_exec.clear()
            self._ewma_counts.clear()
            self._ewma_queue.clear()
            self._busy_ms.clear()
            self._backpressure_until.clear()
