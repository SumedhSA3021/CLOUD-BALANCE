"""Assignment & Benchmark History Service backed by DualMongoClient and Ring Buffer."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from app.core.logging import get_logger
from app.core.mongo_client import DualMongoClient
from app.core.redis_client import DualRedisClient
from app.models.schemas import Assignment, BenchmarkRun

logger = get_logger("service.history")


class HistoryService:
    """Persists task assignments and benchmark runs while keeping a fast in-memory ring buffer."""

    def __init__(
        self,
        mongo_client: DualMongoClient,
        redis_client: DualRedisClient | None = None,
        max_recent: int = 100,
    ) -> None:
        self._mongo = mongo_client
        self._redis = redis_client
        self._recent_assignments: deque[Assignment] = deque(maxlen=max_recent)
        self._solver_latencies_ms: deque[float] = deque(maxlen=100)
        self._benchmark_runs: deque[BenchmarkRun] = deque(maxlen=20)
        self._last_degraded: bool = False
        self._last_warning: str | None = None

    async def _persist_external(self, assignment: Assignment) -> None:
        try:
            if self._redis is not None:
                await self._redis.setex(
                    f"cluster:assignment:{assignment.task_id}",
                    300,
                    assignment.model_dump_json(),
                )
            await self._mongo.insert_assignment(assignment.model_dump(mode="json"))
        except Exception as exc:
            logger.warning("assignment_background_persist_error", task_id=assignment.task_id, error=str(exc))

    async def record_assignment(
        self,
        assignment: Assignment,
        warning: str | None = None,
        *,
        background_tasks: set[asyncio.Task[Any]] | None = None,
    ) -> None:
        """Save assignment in ring buffer, mirror to Redis TTL key, and persist to MongoDB / SQLite."""
        self._recent_assignments.appendleft(assignment)
        sched_name = (assignment.scheduler_used or assignment.scheduler or "").lower()
        if "round_robin" not in sched_name:
            self._solver_latencies_ms.append(assignment.solver_latency_ms)
        self._last_degraded = assignment.degraded
        if warning is not None:
            self._last_warning = warning
        elif not assignment.degraded:
            self._last_warning = None

        remote_store = (
            (self._redis is not None and not getattr(self._redis, "_using_memory", True))
            or not getattr(self._mongo, "_using_sqlite", True)
        )
        if background_tasks is not None and remote_store:
            if len(background_tasks) < 512:
                bg = asyncio.create_task(self._persist_external(assignment))
                background_tasks.add(bg)
                bg.add_done_callback(background_tasks.discard)
            else:
                logger.warning("history_background_queue_full", task_id=assignment.task_id)
            return

        if self._redis is not None:
            await self._redis.setex(
                f"cluster:assignment:{assignment.task_id}",
                300,
                assignment.model_dump_json(),
            )
        await self._mongo.insert_assignment(assignment.model_dump(mode="json"))

    def get_recent_assignments(
        self,
        limit: int = 20,
        client_id: str | None = None,
    ) -> list[Assignment]:
        """Return up to `limit` newest assignments (optionally filtered by `client_id`)."""
        items = list(self._recent_assignments)
        if client_id:
            items = [a for a in items if a.client_id == client_id]
        return items[:limit]

    def get_avg_solver_latency_ms(self) -> float:
        """Return rolling average solver latency in milliseconds."""
        if not self._solver_latencies_ms:
            return 0.0
        return round(sum(self._solver_latencies_ms) / len(self._solver_latencies_ms), 3)

    def clear_solver_latencies(self) -> None:
        """Reset rolling solver latency samples between benchmark phases."""
        self._solver_latencies_ms.clear()

    @property
    def degraded_mode(self) -> bool:
        return self._last_degraded

    @property
    def degraded_warning(self) -> str | None:
        return self._last_warning

    async def record_benchmark_run(self, run: BenchmarkRun) -> None:
        """Persist a benchmark comparison run."""
        self._benchmark_runs.appendleft(run)
        await self._mongo.insert_benchmark_run(run.model_dump(mode="json"))

    async def get_benchmark_runs(self, limit: int = 10) -> list[BenchmarkRun]:
        """Return recent benchmark runs from memory or persistent store."""
        if self._benchmark_runs:
            return list(self._benchmark_runs)[:limit]
        docs = await self._mongo.find_benchmark_runs(limit=limit)
        runs: list[BenchmarkRun] = []
        for doc in docs:
            try:
                runs.append(BenchmarkRun.model_validate(doc))
            except Exception:
                pass
        return runs

