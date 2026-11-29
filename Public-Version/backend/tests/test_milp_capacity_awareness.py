"""Tests for first-principles MILP capacity awareness using concurrency_limit & queue_capacity."""

from __future__ import annotations

from collections import Counter

from app.core.live_stats import live_dispatch_tracker
from app.core.profiles import TaskType
from app.models.schemas import Task, TaskRequest, Telemetry
from app.schedulers.base import InFlightTracker
from app.schedulers.ortools_milp import ORToolsMILPScheduler


def _worker(
    wid: str,
    cpu: float = 20.0,
    active: int = 0,
    queue: int = 0,
    concurrency_limit: int | None = None,
    queue_capacity: int | None = None,
    mem_used: float = 512.0,
    mem_total: float = 4096.0,
) -> Telemetry:
    return Telemetry(
        worker_id=wid,
        ip_address="127.0.0.1",
        port=8001,
        cpu_percent=cpu,
        memory_total_mb=mem_total,
        memory_used_mb=mem_used,
        memory_percent=round((mem_used / mem_total) * 100.0, 2),
        load_avg_1m=cpu / 25.0,
        active_task_count=active,
        queue_length=queue,
        concurrency_limit=concurrency_limit,
        queue_capacity=queue_capacity,
    )


def _task(t_type: TaskType = TaskType.LIGHT, client_id: str = "cap-test") -> Task:
    return Task.from_request(TaskRequest(client_id=client_id, task_type=t_type))


def test_a_prefers_higher_concurrency_worker_at_equal_cpu_and_active(monkeypatch) -> None:
    """(a) Limit-1 with 1 active (occ=1.0) vs limit-2 with 1 active (occ=0.5) at same CPU: prefers limit-2."""
    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker())
    # Bias _rr_tie_break so after +1 % 2 -> 0, index 0 (worker-1, limit=1) wins any tie
    milp._rr_tie_break = 1

    workers = [
        _worker("worker-1", cpu=40.0, active=1, queue=0, concurrency_limit=1, queue_capacity=4),
        _worker("worker-2", cpu=40.0, active=1, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)
    assert res.meta.degraded is False
    assert res.assignments[t.task_id] == "worker-2"

    # Identical occupancy rule inside _degraded_fallback
    live_dispatch_tracker.reset_current_test()
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    milp._rr_tie_break = 1
    t_fb = _task(TaskType.LIGHT)
    res_fb = milp.assign([t_fb], workers, record_in_flight=False)
    assert res_fb.meta.degraded is True
    assert res_fb.assignments[t_fb.task_id] == "worker-2"


def test_near_queue_capacity_shed_penalty_in_milp_and_fallback(monkeypatch) -> None:
    """Near-503 worker (queue_length >= queue_capacity - 1) receives strong penalty even if CPU is much cooler."""
    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker())
    milp._rr_tie_break = 1

    workers = [
        # Only 20% CPU, but queue=3 on queue_capacity=4 -> next task risks 503 shedding
        _worker("worker-1", cpu=20.0, active=1, queue=3, concurrency_limit=1, queue_capacity=4),
        # 65% CPU (+45% higher CPU!) but queue=0 on queue_capacity=4 -> plenty of headroom
        _worker("worker-2", cpu=65.0, active=2, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)
    assert res.meta.degraded is False
    assert res.assignments[t.task_id] == "worker-2"

    # Must match inside _degraded_fallback
    live_dispatch_tracker.reset_current_test()
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    milp._rr_tie_break = 1
    t_fb = _task(TaskType.LIGHT)
    res_fb = milp.assign([t_fb], workers, record_in_flight=False)
    assert res_fb.meta.degraded is True
    assert res_fb.assignments[t_fb.task_id] == "worker-2"


def test_b_legacy_heartbeat_without_capacity_fields_behaves_unchanged(monkeypatch) -> None:
    """(b) Legacy or mixed heartbeats missing concurrency_limit/queue_capacity preserve legacy choices."""
    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker())
    milp._rr_tie_break = 1

    # Same setup as test_a, except capacity fields are omitted (None) -> tie breaks to worker-1 as before
    legacy_workers = [
        _worker("worker-1", cpu=40.0, active=1, queue=0, concurrency_limit=None, queue_capacity=None),
        _worker("worker-2", cpu=40.0, active=1, queue=0, concurrency_limit=None, queue_capacity=None),
    ]
    t_tie = _task(TaskType.LIGHT)
    res_tie = milp.assign([t_tie], legacy_workers, record_in_flight=False)
    assert res_tie.assignments[t_tie.task_id] == "worker-1"

    # Mixed cluster (one missing queue_capacity) also falls back to unchanged behavior without false occupancy skew
    mixed_workers = [
        _worker("worker-1", cpu=30.0, active=3, queue=0, concurrency_limit=None, queue_capacity=None),
        _worker("worker-2", cpu=35.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t_mix = _task(TaskType.LIGHT)
    res_mix = milp.assign([t_mix], mixed_workers, record_in_flight=False)
    assert res_mix.assignments[t_mix.task_id] == "worker-1"

    # Legacy fallback path unchanged (active=3 vs active=0 never penalized when fields are missing)
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    t_fb = _task(TaskType.LIGHT)
    res_fb = milp.assign([t_fb], mixed_workers, record_in_flight=False)
    assert res_fb.assignments[t_fb.task_id] == "worker-1"


def test_c_equal_workers_stay_symmetric_with_capacity_fields() -> None:
    """(c) Equal workers with concurrency_limit & queue_capacity preserve exact 10/10/10 symmetry over 30 runs."""
    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker())

    workers = [
        _worker(wid, cpu=15.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4)
        for wid in ("worker-1", "worker-2", "worker-3")
    ]
    picks: Counter[str] = Counter()
    for _ in range(30):
        t = _task(TaskType.HEAVY)
        res = milp.assign([t], workers, record_in_flight=False)
        assert res.meta.degraded is False
        chosen = res.assignments[t.task_id]
        live_dispatch_tracker.record_dispatch(chosen)
        picks[chosen] += 1

    assert picks == Counter({"worker-1": 10, "worker-2": 10, "worker-3": 10})
