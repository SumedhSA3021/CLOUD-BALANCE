"""Regression coverage for live worker cards during paired replay."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.models.schemas import Telemetry, WorkerSnapshotItem, compute_worker_status
from app.schedulers import test_hooks
from app.schedulers.base import InFlightTracker
from app.services.broadcaster import WebSocketBroadcaster
from app.services.cluster_state import ClusterStateService


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ortools_milp", "round_robin"])
@pytest.mark.parametrize("paired,source", [(True, "simulator"), (True, "external"),
                                           (False, "simulator"), (False, "external")])
@pytest.mark.parametrize("running,queued", [(2, 0), (4, 0), (2, 4)])
async def test_worker_display_isolation(monkeypatch, mode, paired, source, running, queued):
    meta = {"mode": mode, "load_source": source}
    if paired:
        meta["pair_id"] = "pair-1"
    monkeypatch.setattr(test_hooks, "_TEST_METADATA", meta)
    worker = Telemetry(
        worker_id="worker-2", ip_address="127.0.0.1", cpu_percent=65,
        memory_total_mb=1000, memory_used_mb=500, memory_percent=50,
        active_task_count=running, queue_length=queued, load_avg_1m=1,
        concurrency_limit=running, queue_capacity=4,
    )
    tracker = InFlightTracker()
    for i in range(5):
        tracker.increment(worker.worker_id, str(i), 10, 120)
    state = ClusterStateService(Mock(), tracker)
    monkeypatch.setattr(state, "get_active_workers", AsyncMock(return_value=[worker]))
    history = Mock(degraded_mode=False, degraded_warning=None)
    history.get_recent_assignments.return_value = []
    clients = Mock()
    clients.get_client_stats.return_value = []
    clients.get_lambda_total.return_value = 0
    broadcaster = WebSocketBroadcaster(state, Mock(), history, clients)
    loads = tracker.get_worker_in_flight(worker.worker_id)
    legacy = WorkerSnapshotItem.from_telemetry(worker, *loads)
    snapshot = await broadcaster.build_snapshot()
    card, = snapshot.workers
    if paired and source == "simulator":
        assert (card.cpu_percent, card.memory_percent, card.memory_used_mb) == (65, 50, 500)
        assert (card.active_tasks, card.queue_length, card.queue_capacity) == (running, queued, 4)
        assert card.status == compute_worker_status(65, 50)
    else:
        assert card == legacy
    assert snapshot.queue_depth == card.queue_length
    assert tracker.get_worker_in_flight(worker.worker_id) == loads
    meta.clear()
    assert await state.get_worker_snapshots() == [legacy]
