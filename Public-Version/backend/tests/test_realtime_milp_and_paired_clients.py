"""TDD Tests for Real-Time Worker Feedback, Controller Cache Optimization, and Fair Random Paired Schedules."""

from __future__ import annotations

import time
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.core.live_stats import live_dispatch_tracker
from app.core.paired_eval import build_frozen_client_schedule
from app.core.profiles import TaskType
from app.core.redis_client import DualRedisClient
from app.main import create_app
from app.models.schemas import Task, TaskRequest, Telemetry
from app.schedulers.base import InFlightTracker
from app.schedulers.ortools_milp import (
    ORToolsMILPScheduler,
    get_solver_call_count,
    reset_solver_call_count,
)
from app.services.cluster_state import ClusterStateService


def _worker(
    wid: str,
    cpu: float = 20.0,
    active: int = 0,
    queue: int = 0,
    concurrency_limit: int | None = 2,
    queue_capacity: int | None = 4,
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


def _task(t_type: TaskType = TaskType.HEAVY, client_id: str = "rt-client") -> Task:
    return Task.from_request(TaskRequest(client_id=client_id, task_type=t_type))


def test_worker_feedback_tracker_ewma_busy_backpressure_and_reset() -> None:
    """WorkerFeedbackTracker tracks live counts, EWMA exec_ms, busy_ms, 503 backpressure, and resets."""
    from app.schedulers.feedback import WorkerFeedbackTracker

    fb = WorkerFeedbackTracker()
    now = 1000.0

    # Initial empty state
    snap0 = fb.get_worker_signals("worker-1", "heavy", now_mono=now)
    assert snap0.live_active is None
    assert snap0.live_queue is None
    assert snap0.ewma_exec_ms is None
    assert snap0.busy_ms == 0.0
    assert snap0.is_backpressured is False

    # Record 503 rejection -> immediate backpressure
    fb.record_rejection_503("worker-1", now_mono=now, cooldown_sec=1.5)
    snap_bp = fb.get_worker_signals("worker-1", "heavy", now_mono=now + 0.5)
    assert snap_bp.is_backpressured is True
    # Expires after cooldown_sec
    snap_exp = fb.get_worker_signals("worker-1", "heavy", now_mono=now + 1.6)
    assert snap_exp.is_backpressured is False

    # Record 200 OK with free queue headroom clears backpressure immediately and updates EWMA/busy_ms
    fb.record_rejection_503("worker-1", now_mono=now + 2.0, cooldown_sec=1.5)
    fb.record_success(
        "worker-1",
        task_type="heavy",
        exec_ms=120.0,
        queue_ms=15.0,
        active_task_count=1,
        queue_length=0,
        queue_capacity=4,
        now_mono=now + 2.1,
    )
    snap_ok = fb.get_worker_signals("worker-1", "heavy", now_mono=now + 2.2)
    assert snap_ok.is_backpressured is False
    assert snap_ok.live_active == 1
    assert snap_ok.live_queue == 0
    assert snap_ok.ewma_exec_ms == pytest.approx(120.0, rel=1e-3)
    assert snap_ok.busy_ms == pytest.approx(120.0, rel=1e-3)

    # Second sample blends EWMA and accumulates busy_ms
    fb.record_success(
        "worker-1",
        task_type="heavy",
        exec_ms=200.0,
        queue_ms=20.0,
        active_task_count=2,
        queue_length=1,
        queue_capacity=4,
        now_mono=now + 2.3,
    )
    snap_ok2 = fb.get_worker_signals("worker-1", "heavy", now_mono=now + 2.4)
    assert snap_ok2.ewma_exec_ms is not None
    assert 120.0 < snap_ok2.ewma_exec_ms < 200.0
    assert snap_ok2.busy_ms == pytest.approx(320.0, rel=1e-3)

    # Reset wipes all state cleanly
    fb.reset()
    snap_rst = fb.get_worker_signals("worker-1", "heavy", now_mono=now + 2.5)
    assert snap_rst.ewma_exec_ms is None
    assert snap_rst.busy_ms == 0.0
    assert snap_rst.is_backpressured is False


def test_milp_avoids_503_backpressured_worker_immediately_in_solver_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Instant 503 backpressure steers MILP away even when stale psutil heartbeat shows low CPU/queue=0."""
    from app.schedulers.feedback import WorkerFeedbackTracker

    live_dispatch_tracker.reset_current_test()
    fb = WorkerFeedbackTracker()
    now = time.monotonic()
    fb.record_rejection_503("worker-1", now_mono=now, cooldown_sec=2.0)

    milp = ORToolsMILPScheduler(in_flight_tracker=InFlightTracker(), feedback_tracker=fb)
    milp._rr_tie_break = 1  # Bias tie toward worker-1

    workers = [
        _worker("worker-1", cpu=15.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
        _worker("worker-2", cpu=45.0, active=1, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t = _task(TaskType.HEAVY)
    res = milp.assign([t], workers, record_in_flight=False)
    assert res.meta.degraded is False
    assert res.assignments[t.task_id] == "worker-2"

    # Matching behavior in _degraded_fallback
    monkeypatch.setattr(milp, "_create_solver", lambda: None)
    milp._rr_tie_break = 1
    t_fb = _task(TaskType.HEAVY)
    res_fb = milp.assign([t_fb], workers, record_in_flight=False)
    assert res_fb.meta.degraded is True
    assert res_fb.assignments[t_fb.task_id] == "worker-2"


def test_milp_fuses_fresher_live_queue_and_steers_away_from_slower_or_busier_worker() -> None:
    """MILP uses fresher worker-response queue, slowness EWMA, and busy_ms balance."""
    from app.schedulers.feedback import WorkerFeedbackTracker

    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    fb = WorkerFeedbackTracker()
    now = time.monotonic()

    # Heartbeat arrived 1.0s ago showing queue=0 on both workers
    tracker.record_heartbeat("worker-1", received_at_mono=now - 1.0)
    tracker.record_heartbeat("worker-2", received_at_mono=now - 1.0)

    # Fresher HTTP response 0.05s ago from worker-1 reported active=2, queue=3 (near 503!)
    fb.record_success(
        "worker-1",
        task_type="heavy",
        exec_ms=100.0,
        queue_ms=50.0,
        active_task_count=2,
        queue_length=3,
        queue_capacity=4,
        now_mono=now - 0.05,
    )
    fb.record_success(
        "worker-2",
        task_type="heavy",
        exec_ms=100.0,
        queue_ms=1.0,
        active_task_count=0,
        queue_length=0,
        queue_capacity=4,
        now_mono=now - 0.05,
    )

    milp = ORToolsMILPScheduler(in_flight_tracker=tracker, feedback_tracker=fb)
    milp._rr_tie_break = 1
    workers = [
        _worker("worker-1", cpu=25.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
        _worker("worker-2", cpu=30.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t1 = _task(TaskType.HEAVY)
    res1 = milp.assign([t1], workers, record_in_flight=False)
    assert res1.assignments[t1.task_id] == "worker-2"

    # Now both workers have queue=0, equal CPU, and >= 3 samples where worker-1 is 2.6x slower on EWMA exec_ms
    fb.reset()
    for step in range(3):
        fb.record_success(
            "worker-1",
            task_type="heavy",
            exec_ms=260.0,
            queue_ms=1.0,
            active_task_count=0,
            queue_length=0,
            queue_capacity=4,
            now_mono=now - 0.1 + step * 0.01,
        )
        fb.record_success(
            "worker-2",
            task_type="heavy",
            exec_ms=100.0,
            queue_ms=1.0,
            active_task_count=0,
            queue_length=0,
            queue_capacity=4,
            now_mono=now - 0.1 + step * 0.01,
        )
    milp._rr_tie_break = 1
    equal_workers = [
        _worker("worker-1", cpu=20.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
        _worker("worker-2", cpu=20.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t2 = _task(TaskType.HEAVY)
    res2 = milp.assign([t2], equal_workers, record_in_flight=False)
    assert res2.assignments[t2.task_id] == "worker-2"


@pytest.mark.asyncio
async def test_cluster_state_local_ttl_cache_avoids_remote_redis_rtt_and_fixes_snapshot_inflight() -> None:
    """Remote Redis mode serves warm workers from local TTL cache, purges on evict/kill, and shows live in-flight."""
    redis_client = DualRedisClient(force_memory=True)
    await redis_client.connect()
    tracker = InFlightTracker()
    cs = ClusterStateService(redis_client=redis_client, in_flight_tracker=tracker, ttl_seconds=10)

    # Simulate remote Redis (not using_memory) with spies on keys/get
    redis_client._using_memory = False
    keys_spy = AsyncMock(return_value=[])
    get_spy = AsyncMock(return_value=None)
    setex_spy = AsyncMock(return_value=True)
    delete_spy = AsyncMock(return_value=1)
    redis_client.keys = keys_spy  # type: ignore[method-assign]
    redis_client.get = get_spy  # type: ignore[method-assign]
    redis_client.setex = setex_spy  # type: ignore[method-assign]
    redis_client.delete = delete_spy  # type: ignore[method-assign]

    await cs.update_telemetry(_worker("worker-1", cpu=22.0))
    await cs.update_telemetry(_worker("worker-2", cpu=18.0))
    await cs.update_telemetry(_worker("worker-3", cpu=15.0))

    # Warm reads with all configured workers present hit local cache with ZERO Redis keys()/get() round-trips!
    active = await cs.get_active_workers()
    assert [w.worker_id for w in active] == ["worker-1", "worker-2", "worker-3"]
    assert keys_spy.call_count == 0
    assert get_spy.call_count == 0

    single = await cs.get_worker("worker-1")
    assert single is not None and single.cpu_percent == 22.0
    assert get_spy.call_count == 0

    # Live InFlightTracker increment() must show up in get_worker_snapshots()
    tracker.increment("worker-1", task_id="tsk-1", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    snaps = await cs.get_worker_snapshots()
    w1_snap = next(s for s in snaps if s.worker_id == "worker-1")
    assert w1_snap.in_flight_cpu_pct >= 35.0
    assert w1_snap.in_flight_mem_mb >= 128.0

    # Kill immediately purges local cache and shrinks expected_ids so remaining workers stay cached
    await cs.kill_worker("worker-1")
    assert [w.worker_id for w in await cs.get_active_workers()] == ["worker-2", "worker-3"]

    await cs.kill_worker("worker-2")
    assert [w.worker_id for w in await cs.get_active_workers()] == ["worker-3"]

    # Evicting last worker clears local cache and forces Redis fallback (0 active workers)
    await cs.evict_worker("worker-3")
    assert await cs.get_active_workers() == []
    assert keys_spy.call_count >= 1


def test_milp_sensor_fusion_preserves_unreflected_cpu_when_fresher_http_200_arrives() -> None:
    """Fresher HTTP 200 active/queue counts must NOT wipe out unreflected_cpu from still-running tasks."""
    from app.schedulers.feedback import WorkerFeedbackTracker

    live_dispatch_tracker.reset_current_test()
    tracker = InFlightTracker()
    fb = WorkerFeedbackTracker()
    now = time.monotonic()

    # Heartbeat at t-1.0s showed worker-1 idle (10% CPU, active=0) and worker-2 with 1 light task (22% CPU, active=1)
    tracker.record_heartbeat("worker-1", received_at_mono=now - 1.0)
    tracker.record_heartbeat("worker-2", received_at_mono=now - 1.0)

    # Worker-1 still has 1 heavy task (35% CPU) running since t-0.5s (not yet in psutil heartbeat!)
    tracker.increment("worker-1", task_id="heavy-still-running", cpu_demand_pct=35.0, mem_demand_mb=128.0)
    # Another task just finished on worker-1 at t-0.01s returning active=1, queue=0 (fresher than heartbeat)
    fb.record_success(
        "worker-1",
        task_type="light",
        exec_ms=1.0,
        queue_ms=0.0,
        active_task_count=1,
        queue_length=0,
        queue_capacity=4,
        now_mono=now - 0.01,
    )

    milp = ORToolsMILPScheduler(in_flight_tracker=tracker, feedback_tracker=fb)
    milp._rr_tie_break = 1  # Bias ties toward worker-1
    workers = [
        _worker("worker-1", cpu=10.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4),
        _worker("worker-2", cpu=22.0, active=1, queue=0, concurrency_limit=2, queue_capacity=4),
    ]
    t = _task(TaskType.HEAVY)
    res = milp.assign([t], workers, record_in_flight=False)
    # Worker-1 effective CPU is 10 + 35 = 45% vs worker-2's 22% (both active=1) -> MUST choose worker-2!
    assert res.assignments[t.task_id] == "worker-2"


@pytest.mark.asyncio
async def test_tasks_endpoint_feeds_worker_200_and_503_into_feedback_while_rr_stays_isolated() -> None:
    """POST /tasks updates WorkerFeedbackTracker on 200 and 503; MILP reacts immediately while RR ignores feedback."""
    calls: list[str] = []

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port = request.url.port or 8001
            wid = f"worker-{port - 8000}"
            calls.append(wid)
            # First hit to worker-1 returns 503 queue full
            if wid == "worker-1" and calls.count("worker-1") == 1:
                return httpx.Response(503, json={"status": "rejected_503", "detail": "Worker queue full"})
            return httpx.Response(
                200,
                json={
                    "task_id": "t-ok",
                    "worker_id": wid,
                    "status": "COMPLETED",
                    "queue_ms": 2.0,
                    "execution_ms": 110.0,
                    "active_task_count": 1,
                    "current_queue_length": 0,
                    "result": {"ok": True},
                },
            )

    worker_http = httpx.AsyncClient(transport=_Transport())
    cfg = Settings(
        local_mode=True,
        seed_demo_workers=False,
        default_scheduler="ortools_milp",
        admin_token="rt-admin-tok",
        worker_secret="rt-worker-sec",
    )
    app = create_app(settings=cfg, worker_http_client=worker_http)
    try:
        # Seed worker-1 cooler than worker-2 so MILP picks worker-1 first -> triggers 503
        await app.state.cluster_state.update_telemetry(
            _worker("worker-1", cpu=10.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4)
        )
        await app.state.cluster_state.update_telemetry(
            _worker("worker-2", cpu=30.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4)
        )
        await app.state.cluster_state.update_telemetry(
            _worker("worker-3", cpu=35.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4)
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rt-test"
        ) as client:
            r1 = await client.post("/tasks", json={"client_id": "c1", "task_type": "heavy"})
            assert r1.status_code == 200
            assert r1.json()["assigned_worker"] == "worker-1"
            assert r1.json()["result"]["status"] == "rejected_503"

            # Very next MILP task MUST immediately avoid worker-1 despite worker-1's stale 10% CPU!
            r2 = await client.post("/tasks", json={"client_id": "c1", "task_type": "heavy"})
            assert r2.status_code == 200
            assert r2.json()["assigned_worker"] != "worker-1"

            # Feedback tracker recorded worker-2's 200 OK exec_ms & live counts
            fb_sig = app.state.worker_feedback.get_worker_signals(r2.json()["assigned_worker"], "heavy")
            assert fb_sig.ewma_exec_ms == pytest.approx(110.0, rel=1e-3)
            assert fb_sig.live_active == 1

            # Switch to Round Robin -> must remain strictly cyclic and call solver 0 times
            reset_solver_call_count()
            await client.post(
                "/api/v1/control/scheduler",
                headers={"Authorization": "Bearer rt-admin-tok"},
                json={"scheduler": "round_robin"},
            )
            await app.state.redis_client.delete("rr_counter")
            rr_workers = []
            for _ in range(3):
                rr_resp = await client.post("/tasks", json={"client_id": "c1", "task_type": "light"})
                assert rr_resp.status_code == 200
                rr_workers.append(rr_resp.json()["assigned_worker"])
            assert rr_workers == ["worker-1", "worker-2", "worker-3"]
            assert get_solver_call_count() == 0
    finally:
        await worker_http.aclose()


def test_fair_random_paired_schedules_are_nonuniform_deterministic_and_exact_count() -> None:
    """Paired random schedules (external & simulator) use seeded random bursts with exact parity."""
    from app.core.simulator import build_paired_random_schedule

    # External client frozen schedule: deterministic, non-uniform random timestamps, exact expected count
    ext_a = build_frozen_client_schedule(
        seed=42, client_id="client-1", duration_s=30.0, lambda_per_client=3.0, heavy_ratio=0.5
    )
    ext_b = build_frozen_client_schedule(
        seed=42, client_id="client-1", duration_s=30.0, lambda_per_client=3.0, heavy_ratio=0.5
    )
    assert ext_a == ext_b
    assert len(ext_a) == 90
    assert sum(1 for x in ext_a if x["task_type"] == "heavy") == 45
    # Verify timestamps are genuinely random (gaps are NOT all identical constant steps)
    gaps = [ext_a[i + 1]["offset_ms"] - ext_a[i]["offset_ms"] for i in range(len(ext_a) - 1)]
    assert len(set(gaps)) > 10
    # Safe tail margin leaves >= 1.0s before 30s cutoff so browser timers never chop final tasks
    assert ext_a[-1]["offset_ms"] <= 29000

    # Simulator paired random schedule: exact count, exact heavy split, non-uniform random gaps
    sim_a = build_paired_random_schedule(
        duration_s=30.0, lambda_rate=3.0, heavy_ratio=0.5, seed=42, client_no=1
    )
    sim_b = build_paired_random_schedule(
        duration_s=30.0, lambda_rate=3.0, heavy_ratio=0.5, seed=42, client_no=1
    )
    assert sim_a == sim_b
    assert len(sim_a) == 90
    assert sum(1 for _, t in sim_a if t == "heavy") == 45
    sim_gaps = [round(sim_a[i + 1][0] - sim_a[i][0], 3) for i in range(len(sim_a) - 1)]
    assert len(set(sim_gaps)) > 10
    assert sim_a[-1][0] < 30.0


def test_milp_symmetry_preserved_with_fresh_feedback_tracker() -> None:
    """Equal workers with an empty WorkerFeedbackTracker preserve exact 10/10/10 symmetry."""
    from app.schedulers.feedback import WorkerFeedbackTracker

    live_dispatch_tracker.reset_current_test()
    milp = ORToolsMILPScheduler(
        in_flight_tracker=InFlightTracker(),
        feedback_tracker=WorkerFeedbackTracker(),
    )
    workers = [
        _worker(wid, cpu=15.0, active=0, queue=0, concurrency_limit=2, queue_capacity=4)
        for wid in ("worker-1", "worker-2", "worker-3")
    ]
    picks: Counter[str] = Counter()
    for _ in range(30):
        t = _task(TaskType.HEAVY)
        res = milp.assign([t], workers, record_in_flight=False)
        chosen = res.assignments[t.task_id]
        live_dispatch_tracker.record_dispatch(chosen)
        picks[chosen] += 1
    assert picks == Counter({"worker-1": 10, "worker-2": 10, "worker-3": 10})


@pytest.mark.asyncio
async def test_broadcaster_reports_true_zero_idle_lambda_and_active_test_scheduler() -> None:
    """WebSocket snapshot never invents fake 12.0 req/s when idle and reflects live RR test mode."""
    from app.schedulers.test_hooks import end_test, start_test

    cfg = Settings(
        local_mode=True,
        seed_demo_workers=False,
        default_scheduler="ortools_milp",
        admin_token="bc-admin",
        worker_secret="bc-worker",
    )
    app = create_app(settings=cfg)
    try:
        idle_snap = await app.state.broadcaster.build_snapshot()
        assert idle_snap.lambda_total == 0.0
        assert idle_snap.active_scheduler == "ortools_milp"

        start_test(
            mode="round_robin",
            redis_client=app.state.redis_client,
            in_flight_tracker=app.state.in_flight_tracker,
            test_id="test-bc-rr",
            metadata={"mode": "round_robin"},
        )
        rr_snap = await app.state.broadcaster.build_snapshot()
        assert rr_snap.active_scheduler == "round_robin"
        assert rr_snap.avg_solver_latency_ms == 0.0
    finally:
        end_test()
