"""Part 1b MILP Correctness Tests (TDD RED -> GREEN).

Confirms and locks in fixes for all 4 MILP problems:
1. Double counting (CPU + inflight * 15) & unweighted flat 15.0 vs task-weighted unreflected pending load.
2. Hard 85% CPU / 90% RAM caps & x==0 block forcing INFEASIBLE + DEGRADED_FALLBACK above threshold -> soft slacks.
3. Unnormalized/saturating queue/cumul/fallback weights + (queue_length or active_task_count) conflation.
4. Explicit MILP fallback counter (get_fallback_call_count/reset_fallback_call_count) & milp_fallback_count summary col.
"""

from __future__ import annotations

import csv
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.live_stats import live_dispatch_tracker
from app.core.logger import TEST_SUMMARY_COLUMNS, CSVTaskLogger, write_test_summary
from app.core.profiles import TaskType
from app.core.redis_client import DualRedisClient
from app.models.schemas import Task, TaskRequest, Telemetry
from app.schedulers.base import InFlightTracker
from app.schedulers.ortools_milp import (
    ORToolsMILPScheduler,
    get_fallback_call_count,
    get_solver_call_count,
    reset_fallback_call_count,
    reset_solver_call_count,
)
from app.schedulers.round_robin import RoundRobinScheduler
from app.schedulers.test_hooks import end_test, start_test
from app.services.cluster_state import ClusterStateService


def _worker(
    wid: str,
    cpu: float = 15.0,
    mem_used: float = 512.0,
    mem_total: float = 4096.0,
    active: int = 0,
    queue: int = 0,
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
    )


def _task(t_type: TaskType = TaskType.LIGHT, client_id: str = "c-1") -> Task:
    return Task.from_request(TaskRequest(client_id=client_id, task_type=t_type))


def test_p1_no_double_counting_when_telemetry_reflects_active_tasks() -> None:
    """Problem 1a/1b: Active tasks already in worker telemetry must NOT be double-counted by controller in-flight."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # Worker 1 runs 2 active tasks -> 70% CPU already reported; Worker 2 runs 1 -> 74% CPU reported.
    # Controller still has HTTP requests open (in_flight=2 on w1, 1 on w2), zero unreflected tasks.
    tracker.increment("worker-1")
    tracker.increment("worker-1")
    tracker.increment("worker-2")

    workers = [
        _worker("worker-1", cpu=70.0, active=2, queue=0),
        _worker("worker-2", cpu=74.0, active=1, queue=0),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)

    assert res.meta.degraded is False
    assert res.meta.status == "OPTIMAL"
    assert res.assignments[t.task_id] == "worker-1"


def test_p1_unreflected_pending_load_is_weighted_by_task_type() -> None:
    """Problem 1b: Tasks dispatched not yet reflected in telemetry must be weighted by task type, not flat 15%."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # Both workers last reported identical idle 20% CPU, 0 active, 0 queue.
    # Controller just dispatched a HEAVY task (35% CPU) to worker-1 and a LIGHT task (10% CPU) to worker-2.
    tracker.increment("worker-1", task_id="t-h", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-2", task_id="t-l", cpu_demand_pct=10.0, mem_demand_mb=64.0)

    workers = [
        _worker("worker-1", cpu=20.0, active=0, queue=0),
        _worker("worker-2", cpu=20.0, active=0, queue=0),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)

    assert res.meta.degraded is False
    assert res.assignments[t.task_id] == "worker-2"


def test_p2_all_workers_above_cap_solve_without_fallback_and_stay_balanced() -> None:
    """Problem 2: All workers above 85% CPU must solve via soft slacks without DEGRADED_FALLBACK."""
    live_dispatch_tracker.reset_current_test()
    reset_fallback_call_count()

    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    workers = [
        _worker("worker-1", cpu=86.0, active=1, queue=0),
        _worker("worker-2", cpu=88.0, active=1, queue=0),
        _worker("worker-3", cpu=90.0, active=1, queue=0),
    ]
    batch = [_task(TaskType.LIGHT) for _ in range(6)]
    res = milp.assign(batch, workers, record_in_flight=False)

    assert res.meta.degraded is False
    assert res.meta.status == "OPTIMAL"
    assert len(res.assignments) == 6
    counts = Counter(res.assignments.values())
    assert set(counts.keys()) == {"worker-1", "worker-2", "worker-3"}
    assert max(counts.values()) - min(counts.values()) <= 1
    assert get_fallback_call_count() == 0


def test_p3_active_task_count_not_conflated_as_queue_length() -> None:
    """Problem 3: queue_length=0 with active_task_count>0 must not trigger synthetic queue penalty."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # worker-1 has 30% CPU, 3 active tasks running cleanly (0 queued).
    # worker-2 has 35% CPU, 0 active, 0 queued.
    # Lower-CPU worker-1 must be preferred because queue_length is 0 on both.
    workers = [
        _worker("worker-1", cpu=30.0, active=3, queue=0),
        _worker("worker-2", cpu=35.0, active=0, queue=0),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)

    assert res.assignments[t.task_id] == "worker-1"


def test_p3_cumul_tiebreak_does_not_swamp_real_cpu_or_fallback_skew(monkeypatch) -> None:
    """Problem 3: Normalized cumul tie-break & fallback slack must not override 10% CPU diffs or queue=2."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # Give worker-1 three prior dispatches ahead of worker-2, while worker-1 is 10% cooler.
    for _ in range(3):
        live_dispatch_tracker.record_dispatch("worker-1")
    workers = [
        _worker("worker-1", cpu=50.0, active=0, queue=0),
        _worker("worker-2", cpu=60.0, active=0, queue=0),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)
    assert res.assignments[t.task_id] == "worker-1"

    # Also check _degraded_fallback (when solver unavailable) doesn't let 10x over_cpu amplify 1% jitter over queue=2.
    live_dispatch_tracker.reset_current_test()
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    fb_workers = [
        _worker("worker-1", cpu=84.0, active=1, queue=0),
        _worker("worker-2", cpu=83.0, active=1, queue=2),
    ]
    t_fb = _task(TaskType.LIGHT)
    res_fb = milp.assign([t_fb], fb_workers, record_in_flight=False)
    assert res_fb.assignments[t_fb.task_id] == "worker-1"


def test_p3_queue_pressure_uncapped_and_concurrency_limit_one_gets_fewer() -> None:
    """Problem 3 & (d): Queue penalty does not clip at 4 tasks; queued limit=1 worker gets fewer tasks."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)
    # Bias _rr_tie_break toward worker-b (index 1 -> rr_order=0 next call)
    milp._rr_tie_break = 0

    # Part A: q=4 vs q=8 with identical CPU must strictly prefer q=4 (no clip at 20.0 / 4 tasks)
    workers_deep = [
        _worker("worker-a", cpu=45.0, active=1, queue=4),
        _worker("worker-b", cpu=45.0, active=1, queue=8),
    ]
    t_deep = _task(TaskType.LIGHT)
    res_deep = milp.assign([t_deep], workers_deep, record_in_flight=False)
    assert res_deep.assignments[t_deep.task_id] == "worker-a"

    # Part B: worker-1 at WORKER_CONCURRENCY_LIMIT=1 with queue pressure gets fewer assignments
    live_dispatch_tracker.reset_current_test()
    workers_cluster = [
        _worker("worker-1", cpu=45.0, active=1, queue=4),
        _worker("worker-2", cpu=45.0, active=1, queue=0),
        _worker("worker-3", cpu=45.0, active=1, queue=0),
    ]
    picks: Counter[str] = Counter()
    for _ in range(12):
        ti = _task(TaskType.HEAVY)
        ri = milp.assign([ti], workers_cluster, record_in_flight=False)
        chosen = ri.assignments[ti.task_id]
        live_dispatch_tracker.record_dispatch(chosen)
        picks[chosen] += 1

    assert picks["worker-1"] < picks["worker-2"]
    assert picks["worker-1"] < picks["worker-3"]


def test_p3_equal_workers_symmetry_preserved() -> None:
    """Test (c): Equal idle/loaded workers maintain strict 1/3 symmetry under sequential MILP calls."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    workers = [_worker(wid, cpu=15.0, active=0, queue=0) for wid in ("worker-1", "worker-2", "worker-3")]
    picks: Counter[str] = Counter()
    for _ in range(30):
        ti = _task(TaskType.HEAVY)
        ri = milp.assign([ti], workers, record_in_flight=False)
        assert ri.meta.degraded is False
        chosen = ri.assignments[ti.task_id]
        live_dispatch_tracker.record_dispatch(chosen)
        picks[chosen] += 1

    assert picks == Counter({"worker-1": 10, "worker-2": 10, "worker-3": 10})


def test_p4_fallback_counter_reset_and_summary_column(tmp_path: Path, monkeypatch) -> None:
    """Problem 4: Fallback counter increments on fallback, resets on start_test, and is logged as 25th summary col."""
    reset_fallback_call_count()
    assert get_fallback_call_count() == 0

    milp = ORToolsMILPScheduler()
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    workers = [
        _worker("worker-1", cpu=25.0),
        _worker("worker-2", cpu=10.0),
    ]
    t = _task(TaskType.LIGHT)
    res = milp.assign([t], workers, record_in_flight=False)
    assert res.meta.degraded is True
    assert res.meta.status == "DEGRADED_FALLBACK"
    assert res.assignments[t.task_id] == "worker-2"
    assert get_fallback_call_count() == 1

    end_test()
    start_test(mode="milp", redis_client=DualRedisClient(), test_id="tid-p4")
    assert get_fallback_call_count() == 0
    end_test()

    # Check 25th column stays at index 24 without disturbing first 25 columns (tail cols appended after)
    assert len(TEST_SUMMARY_COLUMNS) == 37
    assert TEST_SUMMARY_COLUMNS[24] == "milp_fallback_count"

    log_path = tmp_path / "log.csv"
    sum_path = tmp_path / "summary.csv"
    tl = CSVTaskLogger(log_path=log_path)
    try:
        tl.log_task({
            "test_id": "tid-p4", "mode": "milp", "seed": 42, "duration_s": 10.0,
            "lambda_per_client": 2.0, "heavy_ratio": 0.3, "client_id": "c1",
            "task_id": "tsk-1", "task_type": "light", "sent_at": "1",
            "scheduler_used": "ortools_milp", "dispatch_seq": "none",
            "assigned_worker": "worker-1", "worker_inflight_at_dispatch": 1,
            "worker_cpu_pct_at_dispatch": 15.0, "queue_ms": 1.0, "exec_ms": 10.0,
            "total_ms": 11.0, "status": "ok", "failover": False,
            "client_rate": 2.0, "client_task_type": "light",
        })
        tl.flush()
        row = write_test_summary(
            test_id="tid-p4",
            mode="milp",
            seed=42,
            duration_s=10.0,
            lambda_per_client=2.0,
            heavy_ratio=0.3,
            log_path=log_path,
            summary_path=sum_path,
            milp_fallback_count=3,
        )
        assert row["milp_fallback_count"] == 3
        with open(sum_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            assert reader.fieldnames == TEST_SUMMARY_COLUMNS
            rows = list(reader)
            assert len(rows) == 1
            assert rows[0]["milp_fallback_count"] == "3"
    finally:
        tl.close()


def test_rr_remains_completely_untouched_and_isolated() -> None:
    """Test (f): RR stays strictly sequential and never invokes MILP solver or fallback."""
    reset_solver_call_count()
    rr = RoundRobinScheduler()
    workers = [
        _worker("worker-1", cpu=95.0, active=5, queue=10),
        _worker("worker-2", cpu=10.0, active=0, queue=0),
        _worker("worker-3", cpu=10.0, active=0, queue=0),
    ]
    picks = []
    for _ in range(6):
        ti = _task(TaskType.HEAVY)
        ri = rr.assign([ti], workers, record_in_flight=False)
        picks.append(ri.assignments[ti.task_id])

    assert picks == ["worker-1", "worker-2", "worker-3", "worker-1", "worker-2", "worker-3"]
    assert get_solver_call_count() == 0


def test_a_staleness_dispatched_after_heartbeat_t0_counts_as_pending() -> None:
    """Check A: Tasks finished before new dispatches after stale t0 heartbeat must still count as pending load."""
    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # 2 old tasks dispatched before heartbeat timestamp t0
    tracker.increment("worker-1", task_id="old-1", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-1", task_id="old-2", cpu_demand_pct=35.0, mem_demand_mb=128.0)

    time.sleep(0.02)
    t0 = datetime.now(UTC)
    stale_w1 = Telemetry(
        worker_id="worker-1",
        ip_address="127.0.0.1",
        port=8001,
        timestamp=t0,
        cpu_percent=50.0,
        memory_total_mb=4096.0,
        memory_used_mb=512.0,
        memory_percent=12.5,
        load_avg_1m=2.0,
        active_task_count=2,
        queue_length=0,
    )
    fresh_w2 = Telemetry(
        worker_id="worker-2",
        ip_address="127.0.0.1",
        port=8002,
        timestamp=t0 + timedelta(milliseconds=50),
        cpu_percent=65.0,
        memory_total_mb=4096.0,
        memory_used_mb=512.0,
        memory_percent=12.5,
        load_avg_1m=2.6,
        active_task_count=0,
        queue_length=0,
    )

    # Old 2 tasks finish, controller records receipt of stale t0 heartbeat,
    # then 2 NEW heavy tasks are dispatched strictly after t0 (in-flight count == 2).
    tracker.decrement("worker-1", task_id="old-1")
    tracker.decrement("worker-1", task_id="old-2")
    tracker.record_heartbeat("worker-1")
    time.sleep(0.02)
    tracker.increment("worker-1", task_id="new-1", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-1", task_id="new-2", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    assert tracker.get_count("worker-1") == 2

    # MILP sees worker-1 at 50 + 70 = 120% vs worker-2 at 65%, so must route next task to worker-2
    t_next = _task(TaskType.LIGHT)
    res = milp.assign([t_next], [stale_w1, fresh_w2], record_in_flight=False)
    assert res.assignments[t_next.task_id] == "worker-2"

    # Direct check: both new tasks dispatched after controller receipt count as unreflected pending load
    unref_cpu, unref_mem, unref_cnt = tracker.get_unreflected_load(
        "worker-1",
        active_task_count=stale_w1.active_task_count,
        queue_length=stale_w1.queue_length,
        default_cpu_pct=10.0,
        default_mem_mb=64.0,
        heartbeat_timestamp=stale_w1.timestamp,
    )
    assert unref_cnt == 2
    assert unref_cpu == 70.0
    assert unref_mem == 256.0


async def test_a_clock_skew_uses_controller_receive_time_via_cluster_state() -> None:
    """Requirement 1: Controller receive time overrides worker VM Telemetry.timestamp under +/-60s clock skew."""
    redis_client = DualRedisClient()
    tracker = InFlightTracker()
    cluster = ClusterStateService(redis_client=redis_client, in_flight_tracker=tracker)

    # 1) Worker clock is +60s ahead of controller: 2 old tasks finish, 2 new tasks dispatched after
    # heartbeat ingestion on controller. Comparing against worker timestamp (+60s) would falsely think
    # new tasks predated the heartbeat; controller receive time counts both new tasks.
    tracker.increment("worker-1", task_id="old-a", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-1", task_id="old-b", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    skewed_ahead = Telemetry(
        worker_id="worker-1",
        ip_address="127.0.0.1",
        port=8001,
        timestamp=datetime.now(UTC) + timedelta(seconds=60),
        cpu_percent=50.0,
        memory_total_mb=4096.0,
        memory_used_mb=512.0,
        memory_percent=12.5,
        load_avg_1m=2.0,
        active_task_count=2,
        queue_length=0,
    )
    await cluster.update_telemetry(skewed_ahead)
    tracker.decrement("worker-1", task_id="old-a")
    tracker.decrement("worker-1", task_id="old-b")
    time.sleep(0.01)
    tracker.increment("worker-1", task_id="new-a", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-1", task_id="new-b", cpu_demand_pct=35.0, mem_demand_mb=128.0)

    workers = await cluster.get_active_workers()
    assert len(workers) == 1
    cpu_ahead, mem_ahead, cnt_ahead = tracker.get_unreflected_load(
        "worker-1",
        active_task_count=workers[0].active_task_count,
        queue_length=workers[0].queue_length,
        heartbeat_timestamp=workers[0].timestamp,
    )
    assert (cnt_ahead, cpu_ahead, mem_ahead) == (2, 70.0, 256.0)

    # 2) Worker clock is -60s behind controller while tasks are still running:
    # controller receive time knows the heartbeat arrived AFTER those 2 dispatches -> 0 double count.
    tracker.clear()
    tracker.increment("worker-2", task_id="run-a", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    tracker.increment("worker-2", task_id="run-b", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    skewed_behind = Telemetry(
        worker_id="worker-2",
        ip_address="127.0.0.1",
        port=8002,
        timestamp=datetime.now(UTC) - timedelta(seconds=60),
        cpu_percent=70.0,
        memory_total_mb=4096.0,
        memory_used_mb=512.0,
        memory_percent=12.5,
        load_avg_1m=2.8,
        active_task_count=2,
        queue_length=0,
    )
    await cluster.update_telemetry(skewed_behind)
    w2 = await cluster.get_worker("worker-2")
    assert w2 is not None
    cpu_behind, mem_behind, cnt_behind = tracker.get_unreflected_load(
        "worker-2",
        active_task_count=w2.active_task_count,
        queue_length=w2.queue_length,
        heartbeat_timestamp=w2.timestamp,
    )
    assert (cnt_behind, cpu_behind, mem_behind) == (0, 0.0, 0.0)


def test_b_weights_cooler_cpu_vs_cumulative_ahead_and_non_peak() -> None:
    """Check B: Compare 10% cooler CPU vs 1 or 2 cumulative dispatches ahead (peak-setting and non-peak)."""
    tracker = InFlightTracker()
    milp = ORToolsMILPScheduler(in_flight_tracker=tracker)

    # (i) worker-1 is 10% cooler (50% vs 60%), 1 dispatch ahead, peak-setting -> worker-1 wins
    live_dispatch_tracker.reset_current_test()
    live_dispatch_tracker.record_dispatch("worker-1")
    workers_i = [
        _worker("worker-1", cpu=50.0, active=0, queue=0),
        _worker("worker-2", cpu=60.0, active=0, queue=0),
    ]
    t_i = _task(TaskType.LIGHT)
    res_i = milp.assign([t_i], workers_i, record_in_flight=False)
    assert res_i.assignments[t_i.task_id] == "worker-1"

    # (ii) worker-1 is 10% cooler (50% vs 60%), 2 dispatches ahead, peak-setting -> worker-1 wins
    live_dispatch_tracker.reset_current_test()
    live_dispatch_tracker.record_dispatch("worker-1")
    live_dispatch_tracker.record_dispatch("worker-1")
    t_ii = _task(TaskType.LIGHT)
    res_ii = milp.assign([t_ii], workers_i, record_in_flight=False)
    assert res_ii.assignments[t_ii.task_id] == "worker-1"

    # (iii) Task does NOT land on peak-CPU worker (worker-3=80% fixes Z=80%).
    # With _W_BASE_CPU=1.0 and _W_CUMUL_STEP=0.09 (_W_CUMUL_CAP=0.14):
    # - 1 dispatch ahead: 10% non-peak CPU advantage (0.10) > 0.09 -> cooler worker-1 wins
    # - 2 dispatches ahead: 2-dispatch cumul cap (0.14) > 0.10 -> worker-2 catches up
    workers_iii = [
        _worker("worker-1", cpu=40.0, active=0, queue=0),
        _worker("worker-2", cpu=50.0, active=0, queue=0),
        _worker("worker-3", cpu=80.0, active=0, queue=0),
    ]
    live_dispatch_tracker.reset_current_test()
    live_dispatch_tracker.record_dispatch("worker-1")
    t_iii_1 = _task(TaskType.LIGHT)
    chosen_1 = milp.assign([t_iii_1], workers_iii, record_in_flight=False).assignments[t_iii_1.task_id]
    assert chosen_1 != "worker-3"
    assert chosen_1 == "worker-1"

    live_dispatch_tracker.reset_current_test()
    live_dispatch_tracker.record_dispatch("worker-1")
    live_dispatch_tracker.record_dispatch("worker-1")
    t_iii_2 = _task(TaskType.LIGHT)
    chosen_2 = milp.assign([t_iii_2], workers_iii, record_in_flight=False).assignments[t_iii_2.task_id]
    assert chosen_2 != "worker-3"
    assert chosen_2 == "worker-2"


def test_unequal_workers_hot_node_gets_fewer_than_rr_one_third() -> None:
    """Req 3: With 1 worker at 60% CPU and 2 at 20%, MILP sends fewer tasks than RR's 1/3 over 30 runs."""
    workers = [
        _worker("worker-1", cpu=60.0, active=0, queue=0),
        _worker("worker-2", cpu=20.0, active=0, queue=0),
        _worker("worker-3", cpu=20.0, active=0, queue=0),
    ]

    rr = RoundRobinScheduler()
    rr_counts: Counter[str] = Counter()
    for _ in range(30):
        t_rr = _task(TaskType.LIGHT)
        assigned = rr.assign([t_rr], workers, record_in_flight=False).assignments[t_rr.task_id]
        rr_counts[assigned] += 1

    assert rr_counts["worker-1"] == 10

    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker())
    milp_counts: Counter[str] = Counter()
    for _ in range(30):
        t_m = _task(TaskType.LIGHT)
        assigned = milp.assign([t_m], workers, record_in_flight=False).assignments[t_m.task_id]
        live_dispatch_tracker.record_dispatch(assigned)
        milp_counts[assigned] += 1

    assert milp_counts["worker-1"] < rr_counts["worker-1"]
    assert milp_counts["worker-1"] == 0
