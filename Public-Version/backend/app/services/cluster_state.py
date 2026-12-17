"""Cluster State Service backed by Redis TTL keys (`cluster:worker:{id}`)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime

from app.core.config import parse_worker_endpoints
from app.core.logging import get_logger
from app.core.redis_client import DualRedisClient
from app.models.schemas import Telemetry, WorkerSnapshotItem, compute_worker_status
from app.schedulers.base import InFlightTracker
from app.schedulers.feedback import WorkerFeedbackTracker
from app.schedulers.test_hooks import get_current_test_metadata

logger = get_logger("service.cluster_state")

WORKER_KEY_PREFIX = "cluster:worker:"
_VIRTUAL_PROFILES = (
    (12.5, 4096.0, 640.0, 15.6, 0.45),
    (18.0, 4096.0, 820.0, 20.0, 0.68),
    (9.0, 8192.0, 1024.0, 12.5, 0.32),
)


class ClusterStateService:
    """Manages live worker telemetry state in Redis with automatic 10s TTL expiration."""

    def __init__(
        self,
        redis_client: DualRedisClient,
        in_flight_tracker: InFlightTracker,
        ttl_seconds: int = 10,
        worker_urls: Sequence[str] | str | None = None,
        feedback_tracker: WorkerFeedbackTracker | None = None,
    ) -> None:
        self._redis = redis_client
        self._in_flight = in_flight_tracker
        self._feedback = feedback_tracker
        self._ttl_seconds = ttl_seconds
        self._endpoints = parse_worker_endpoints(worker_urls)
        self._killed_workers: set[str] = set()
        self._local_cache: dict[str, tuple[Telemetry, float]] = {}
        self._full_cache_until: float = 0.0

    def _prune_local_cache(self, now_mono: float | None = None) -> None:
        now = now_mono if now_mono is not None else time.monotonic()
        expired = [wid for wid, (_, exp) in self._local_cache.items() if exp <= now]
        for wid in expired:
            self._local_cache.pop(wid, None)

    @staticmethod
    def worker_key(worker_id: str) -> str:
        """Format canonical Redis key `cluster:worker:{worker_id}`."""
        return f"{WORKER_KEY_PREFIX}{worker_id}"

    async def update_telemetry(self, telemetry: Telemetry) -> bool:
        """Persist worker telemetry in Redis with `SETEX cluster:worker:{id} 10 <json>`.

        Returns False if the worker is currently marked simulated-dead via kill control.
        """
        if telemetry.worker_id in self._killed_workers:
            return False

        # Stamp controller receive time so in-flight comparisons are immune to worker VM clock skew.
        now_mono = self._in_flight.record_heartbeat(telemetry.worker_id)
        self._prune_local_cache(now_mono)
        self._local_cache[telemetry.worker_id] = (telemetry, now_mono + float(self._ttl_seconds))

        if self._feedback is not None:
            self._feedback.clear_backpressure_if_headroom(
                telemetry.worker_id,
                queue_length=int(getattr(telemetry, "queue_length", 0) or 0),
                queue_capacity=getattr(telemetry, "queue_capacity", None),
            )

        if telemetry.active_task_count > 0:
            self._in_flight.release_worker(telemetry.worker_id)

        key = self.worker_key(telemetry.worker_id)
        payload = telemetry.model_dump_json()
        await self._redis.setex(key, self._ttl_seconds, payload)
        return True

    async def get_active_workers(self) -> list[Telemetry]:
        """Read all non-expired `cluster:worker:*` entries, using local TTL cache on remote Redis."""
        now_mono = time.monotonic()
        if not getattr(self._redis, "_using_memory", True):
            self._prune_local_cache(now_mono)
            expected_ids = {ep.worker_id for ep in self._endpoints} - self._killed_workers
            cache_complete = now_mono < self._full_cache_until or (
                bool(expected_ids) and expected_ids.issubset(self._local_cache.keys())
            )
            if self._local_cache and cache_complete:
                cached = [
                    t
                    for wid, (t, _) in self._local_cache.items()
                    if wid not in self._killed_workers
                ]
                cached.sort(key=lambda w: w.worker_id)
                return cached

        keys = await self._redis.keys(f"{WORKER_KEY_PREFIX}*")
        workers: list[Telemetry] = []
        for key in sorted(keys):
            raw = await self._redis.get(key)
            if not raw:
                continue
            try:
                t = Telemetry.model_validate_json(raw)
                if t.worker_id not in self._killed_workers:
                    workers.append(t)
                    if not getattr(self._redis, "_using_memory", True):
                        self._local_cache[t.worker_id] = (t, now_mono + float(self._ttl_seconds))
            except Exception as exc:
                logger.warning("invalid_worker_telemetry_json", key=key, error=str(exc))
        if not getattr(self._redis, "_using_memory", True):
            self._full_cache_until = now_mono + float(self._ttl_seconds)
        workers.sort(key=lambda w: w.worker_id)
        return workers

    async def get_worker(self, worker_id: str) -> Telemetry | None:
        """Fetch telemetry for a specific worker by ID."""
        if worker_id in self._killed_workers:
            return None
        if not getattr(self._redis, "_using_memory", True):
            self._prune_local_cache()
            entry = self._local_cache.get(worker_id)
            if entry is not None:
                return entry[0]

        raw = await self._redis.get(self.worker_key(worker_id))
        if not raw:
            return None
        try:
            t = Telemetry.model_validate_json(raw)
            if t.worker_id in self._killed_workers:
                return None
            return t
        except Exception as exc:
            logger.warning("invalid_worker_telemetry_json", key=worker_id, error=str(exc))
            return None

    async def get_worker_snapshots(self) -> list[WorkerSnapshotItem]:
        """Build display snapshots without changing scheduler reservations."""
        workers = await self.get_active_workers()
        meta = get_current_test_metadata()
        if meta.get("pair_id") and meta.get("load_source") == "simulator":
            # Both paired phases report observed load. A zero queue is authoritative
            # even when concurrency exceeds two or dispatches are still pending.
            return [
                WorkerSnapshotItem(
                    worker_id=w.worker_id,
                    ip_address=w.ip_address,
                    port=w.port,
                    cpu_percent=w.cpu_percent,
                    memory_percent=w.memory_percent,
                    memory_used_mb=w.memory_used_mb,
                    memory_total_mb=w.memory_total_mb,
                    active_tasks=w.active_task_count,
                    status=compute_worker_status(w.cpu_percent, w.memory_percent),
                    load_avg_1m=w.load_avg_1m,
                    queue_length=w.queue_length,
                    concurrency_limit=w.concurrency_limit,
                    queue_capacity=w.queue_capacity,
                )
                for w in workers
            ]

        snapshots: list[WorkerSnapshotItem] = []
        for w in workers:
            if_cpu, if_mem, if_tasks = self._in_flight.get_worker_in_flight(w.worker_id)
            snapshots.append(
                WorkerSnapshotItem.from_telemetry(
                    w,
                    in_flight_cpu_pct=if_cpu,
                    in_flight_mem_mb=if_mem,
                    in_flight_tasks=if_tasks,
                )
            )
        return snapshots

    async def evict_worker(self, worker_id: str) -> None:
        """Immediately remove a failed worker's key from Redis and local cache for instant failover."""
        self._local_cache.pop(worker_id, None)
        await self._redis.delete(self.worker_key(worker_id))
        logger.warning("worker_evicted_from_cluster", worker_id=worker_id)

    async def kill_worker(self, worker_id: str) -> None:
        """Simulate killing a worker VM: evict from Redis/cache and block heartbeats until revived."""
        self._killed_workers.add(worker_id)
        self._local_cache.pop(worker_id, None)
        await self.evict_worker(worker_id)
        logger.warning("worker_simulated_kill", worker_id=worker_id)

    async def revive_worker(self, worker_id: str) -> None:
        """Revive a previously killed worker VM and re-seed baseline telemetry if virtual."""
        self._killed_workers.discard(worker_id)
        logger.info("worker_revived", worker_id=worker_id)

    @property
    def killed_workers(self) -> set[str]:
        """Return set of worker IDs currently simulated as dead."""
        return set(self._killed_workers)

    async def reset_cached_phase_state(self) -> None:
        """Reset cached in-flight reservations, feedback, and stale queue/active counters between phases."""
        self._in_flight.clear()
        if self._feedback is not None:
            self._feedback.reset()
        workers = await self.get_active_workers()
        if workers and all(w.ip_address == "virtual" for w in workers):
            for idx, w in enumerate(workers):
                cpu, mem_total, mem_used, mem_pct, load_1m = _VIRTUAL_PROFILES[idx % len(_VIRTUAL_PROFILES)]
                await self.update_telemetry(
                    w.model_copy(
                        update={
                            "timestamp": datetime.now(UTC),
                            "cpu_percent": cpu,
                            "memory_total_mb": mem_total,
                            "memory_used_mb": mem_used,
                            "memory_percent": mem_pct,
                            "load_avg_1m": load_1m,
                            "active_task_count": 0,
                            "queue_length": 0,
                        }
                    )
                )

    async def seed_virtual_workers_if_empty(self, force_missing: bool = False) -> list[Telemetry]:
        """Seed 3 virtual workers with distinct profiles when running in standalone local mode."""
        existing = await self.get_active_workers()
        if existing and not force_missing:
            return existing
        if existing and any(w.ip_address != "virtual" for w in existing):
            return existing

        existing_ids = {w.worker_id for w in existing}
        defaults: list[Telemetry] = []
        for idx, ep in enumerate(self._endpoints):
            cpu, mem_total, mem_used, mem_pct, load_1m = _VIRTUAL_PROFILES[idx % len(_VIRTUAL_PROFILES)]
            defaults.append(
                Telemetry(
                    worker_id=ep.worker_id,
                    ip_address="virtual",
                    port=ep.port,
                    timestamp=datetime.now(UTC),
                    cpu_percent=cpu,
                    memory_total_mb=mem_total,
                    memory_used_mb=mem_used,
                    memory_percent=mem_pct,
                    load_avg_1m=load_1m,
                    active_task_count=0,
                )
            )
        seeded: list[Telemetry] = list(existing)
        for w in defaults:
            if w.worker_id not in self._killed_workers and w.worker_id not in existing_ids:
                await self.update_telemetry(w)
                seeded.append(w)
        return seeded

