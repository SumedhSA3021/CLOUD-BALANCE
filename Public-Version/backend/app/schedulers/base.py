"""Abstract Scheduler Base Class and In-Flight Resource Reservation Tracker."""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.models.schemas import SchedulerDecisionMeta, Task, Telemetry


def _to_utc_epoch(ts: datetime | float | int | None) -> float | None:
    """Convert a datetime or numeric epoch timestamp to UTC float seconds."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC).timestamp()
    return ts.timestamp()


@dataclass(frozen=True, slots=True)
class InFlightReservation:
    """Immutable record of a task dispatched to a worker whose load is not yet in telemetry."""

    task_id: str
    worker_id: str
    cpu_demand_pct: float
    mem_demand_mb: float
    duration_sec: float
    created_at_mono: float
    expires_at_mono: float
    created_at_utc: float = field(default_factory=lambda: datetime.now(UTC).timestamp())

    def decay_factor(self, now_mono: float) -> float:
        """Compute linear decay weight in [0.0, 1.0] based on remaining duration."""
        if now_mono >= self.expires_at_mono:
            return 0.0
        if self.duration_sec <= 0.0:
            return 0.0
        remaining = self.expires_at_mono - now_mono
        return max(0.0, min(1.0, remaining / self.duration_sec))


class InFlightTracker:
    """Tracks in-flight task reservations per worker with time-based decay and atomic counters."""

    def __init__(self) -> None:
        self._reservations: dict[str, InFlightReservation] = {}
        self._worker_counts: dict[str, int] = {}
        self._active_loads: dict[str, list[tuple[str, float, float, float, float, bool]]] = {}
        self._last_heartbeat_mono: dict[str, float] = {}
        self._lock = threading.Lock()

    def record_heartbeat(
        self,
        worker_id: str,
        received_at_mono: float | None = None,
    ) -> float:
        """Record the controller monotonic receive timestamp for `worker_id`'s latest heartbeat."""
        recv_mono = received_at_mono if received_at_mono is not None else time.monotonic()
        with self._lock:
            self._last_heartbeat_mono[worker_id] = recv_mono
        return recv_mono

    def get_last_heartbeat_mono(self, worker_id: str) -> float | None:
        """Return the controller monotonic receive timestamp of the latest heartbeat, if any."""
        with self._lock:
            return self._last_heartbeat_mono.get(worker_id)

    def increment(
        self,
        worker_id: str,
        task_id: str | None = None,
        cpu_demand_pct: float = 0.0,
        mem_demand_mb: float = 0.0,
        dispatched_at: datetime | float | None = None,
    ) -> int:
        """Increment in-flight counter (with controller monotonic/UTC timestamps and weights)."""
        mono_ts = time.monotonic()
        ts_epoch = _to_utc_epoch(dispatched_at)
        if ts_epoch is None:
            ts_epoch = datetime.now(UTC).timestamp()
        has_weights = cpu_demand_pct > 0.0 or mem_demand_mb > 0.0
        with self._lock:
            val = self._worker_counts.get(worker_id, 0) + 1
            self._worker_counts[worker_id] = val
            self._active_loads.setdefault(worker_id, []).append(
                (task_id or "", float(cpu_demand_pct), float(mem_demand_mb), mono_ts, ts_epoch, has_weights)
            )
            return val

    def decrement(self, worker_id: str, task_id: str | None = None) -> int:
        """Decrement in-flight counter (removing matching task weight/timestamp if tracked) under lock."""
        with self._lock:
            val = max(0, self._worker_counts.get(worker_id, 0) - 1)
            self._worker_counts[worker_id] = val
            loads = self._active_loads.get(worker_id)
            if loads:
                if task_id:
                    removed = False
                    for idx in range(len(loads) - 1, -1, -1):
                        if loads[idx][0] == task_id:
                            loads.pop(idx)
                            removed = True
                            break
                    if not removed and len(loads) > val:
                        loads.pop(0)
                elif len(loads) > val:
                    loads.pop(0)
                if val == 0 and not loads:
                    self._active_loads.pop(worker_id, None)
            return val

    def get_unreflected_load(
        self,
        worker_id: str,
        active_task_count: int = 0,
        queue_length: int = 0,
        default_cpu_pct: float = 15.0,
        default_mem_mb: float = 128.0,
        now_mono: float | None = None,
        heartbeat_timestamp: datetime | float | None = None,
        heartbeat_received_mono: float | None = None,
    ) -> tuple[float, float, int]:
        """Estimate `(cpu_pct, mem_mb, count)` for dispatched tasks not yet reflected in telemetry.

        Uses the controller's monotonic heartbeat receive timestamp (`record_heartbeat` /
        `heartbeat_received_mono`) when available so worker VM vs controller clock skew never
        distorts pending-load detection; falls back to `heartbeat_timestamp` when no controller
        receive timestamp exists (e.g., standalone unit tests). Tasks dispatched strictly after
        the heartbeat cutoff are always counted in full.
        """
        reported_cnt = max(0, int(active_task_count or 0)) + max(0, int(queue_length or 0))
        now = now_mono if now_mono is not None else time.monotonic()
        hb_epoch = _to_utc_epoch(heartbeat_timestamp)
        with self._lock:
            self._prune(now)
            hb_mono = (
                heartbeat_received_mono
                if heartbeat_received_mono is not None
                else self._last_heartbeat_mono.get(worker_id)
            )
            ctrl_cnt = max(0, self._worker_counts.get(worker_id, 0))
            if ctrl_cnt > 0:
                loads = self._active_loads.get(worker_id, [])
                extra_untracked = max(0, ctrl_cnt - len(loads))
                if hb_mono is not None:
                    post_hb = [e for e in loads if e[3] > hb_mono]
                    pre_hb = [e for e in loads if e[3] <= hb_mono]
                elif hb_epoch is not None:
                    post_hb = [e for e in loads if e[4] > hb_epoch]
                    pre_hb = [e for e in loads if e[4] <= hb_epoch]
                else:
                    post_hb = []
                    pre_hb = loads

                pre_total = len(pre_hb) + extra_untracked
                unreflected_pre_cnt = max(0, pre_total - reported_cnt)
                kept_pre = pre_hb[-unreflected_pre_cnt:] if unreflected_pre_cnt > 0 and pre_hb else []
                pre_extra_slots = max(0, unreflected_pre_cnt - len(kept_pre))

                pending = kept_pre + post_hb
                cpu_sum = sum(e[1] if e[5] else float(default_cpu_pct) for e in pending)
                mem_sum = sum(e[2] if e[5] else float(default_mem_mb) for e in pending)
                if pre_extra_slots > 0:
                    cpu_sum += float(pre_extra_slots) * float(default_cpu_pct)
                    mem_sum += float(pre_extra_slots) * float(default_mem_mb)
                return round(cpu_sum, 3), round(mem_sum, 3), len(pending) + pre_extra_slots

            # Support direct `reserve()` callers (unit tests using `record_in_flight=True`)
            active_res = sorted(
                (
                    r
                    for r in self._reservations.values()
                    if r.worker_id == worker_id and r.decay_factor(now) > 0.0
                ),
                key=lambda r: r.created_at_mono,
            )
            if hb_mono is not None:
                post_res = [r for r in active_res if r.created_at_mono > hb_mono]
                pre_res = [r for r in active_res if r.created_at_mono <= hb_mono]
            elif hb_epoch is not None:
                post_res = [r for r in active_res if r.created_at_utc > hb_epoch]
                pre_res = [r for r in active_res if r.created_at_utc <= hb_epoch]
            else:
                post_res = []
                pre_res = active_res

            unreflected_pre_res = max(0, len(pre_res) - reported_cnt)
            kept_pre_res = pre_res[-unreflected_pre_res:] if unreflected_pre_res > 0 else []
            pending_res = kept_pre_res + post_res
            cpu_sum = sum(r.cpu_demand_pct * r.decay_factor(now) for r in pending_res)
            mem_sum = sum(r.mem_demand_mb * r.decay_factor(now) for r in pending_res)
            return round(cpu_sum, 3), round(mem_sum, 3), len(pending_res)

    def get_count(self, worker_id: str) -> int:
        """Return raw active in-flight count for worker_id."""
        with self._lock:
            return max(0, self._worker_counts.get(worker_id, 0))

    def _prune(self, now_mono: float) -> None:
        expired = [
            tid
            for tid, res in self._reservations.items()
            if res.expires_at_mono <= now_mono
        ]
        for tid in expired:
            self._reservations.pop(tid, None)

    def reserve(
        self,
        task: Task,
        worker_id: str,
        now_mono: float | None = None,
    ) -> InFlightReservation:
        """Record an in-flight reservation for `task` on `worker_id`."""
        now = now_mono if now_mono is not None else time.monotonic()
        reservation = InFlightReservation(
            task_id=task.task_id,
            worker_id=worker_id,
            cpu_demand_pct=task.cpu_demand_pct,
            mem_demand_mb=task.mem_demand_mb,
            duration_sec=task.duration_sec,
            created_at_mono=now,
            expires_at_mono=now + max(0.2, task.duration_sec),
        )
        with self._lock:
            self._prune(now)
            self._reservations[task.task_id] = reservation
        return reservation

    def release(self, task_id: str) -> None:
        """Remove a reservation when a task completes or fails early."""
        with self._lock:
            self._reservations.pop(task_id, None)

    def release_worker(self, worker_id: str) -> None:
        """Remove in-flight reservations for `worker_id` once reflected in live worker telemetry."""
        with self._lock:
            to_remove = [
                tid for tid, res in self._reservations.items() if res.worker_id == worker_id
            ]
            for tid in to_remove:
                self._reservations.pop(tid, None)

    def clear(self) -> None:
        """Clear all reservations and worker counters."""
        with self._lock:
            self._reservations.clear()
            self._worker_counts.clear()
            self._active_loads.clear()

    def get_worker_in_flight(
        self,
        worker_id: str,
        now_mono: float | None = None,
    ) -> tuple[float, float, int]:
        """Return `(decayed_cpu_pct, decayed_mem_mb, active_in_flight_count)` for `worker_id`."""
        now = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            self._prune(now)
            ctrl_cnt = max(0, self._worker_counts.get(worker_id, 0))
            if ctrl_cnt > 0:
                loads = self._active_loads.get(worker_id, [])
                cpu_sum = sum(e[1] if e[5] else 15.0 for e in loads)
                mem_sum = sum(e[2] if e[5] else 128.0 for e in loads)
                extra = max(0, ctrl_cnt - len(loads))
                if extra > 0:
                    cpu_sum += float(extra) * 15.0
                    mem_sum += float(extra) * 128.0
                return round(cpu_sum, 3), round(mem_sum, 3), ctrl_cnt

            cpu_sum = 0.0
            mem_sum = 0.0
            count = 0
            for res in self._reservations.values():
                if res.worker_id == worker_id:
                    weight = res.decay_factor(now)
                    if weight > 0.0:
                        cpu_sum += res.cpu_demand_pct * weight
                        mem_sum += res.mem_demand_mb * weight
                        count += 1
        return round(cpu_sum, 3), round(mem_sum, 3), count


@dataclass(frozen=True, slots=True)
class BatchAssignmentResult:
    """Result of assigning a micro-batch of tasks across active workers.

    Supports both attribute access (`.assignments`, `.meta`) and tuple unpacking
    (`assignments, meta = scheduler.assign(batch, workers)`).
    """

    assignments: dict[str, str]
    meta: SchedulerDecisionMeta

    def __iter__(self) -> Iterator[Any]:
        yield self.assignments
        yield self.meta


class BaseScheduler(ABC):
    """Abstract interface for all CloudBalance task schedulers."""

    def __init__(
        self,
        name: str,
        in_flight_tracker: InFlightTracker | None = None,
    ) -> None:
        self.name = name
        self.in_flight = in_flight_tracker if in_flight_tracker is not None else InFlightTracker()

    @abstractmethod
    def assign(
        self,
        batch: Sequence[Task],
        workers: Sequence[Telemetry],
        record_in_flight: bool = True,
    ) -> BatchAssignmentResult:
        """Assign each task in `batch` to a worker in `workers`.

        Args:
            batch: Micro-batch of tasks waiting for placement.
            workers: Live worker telemetry snapshots from Redis.
            record_in_flight: Whether to immediately register in-flight reservations.

        Returns:
            BatchAssignmentResult containing `{task_id: worker_id}` and `SchedulerDecisionMeta`.
        """

