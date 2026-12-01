"""Built-in Deterministic Load Simulator for CloudBalance Automated Tests (Task D1).

Generates seeded Poisson workloads from simulated clients ('sim-1', 'sim-2', 'sim-3')
and dispatches them asynchronously through the exact same task contract pipeline.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from typing import Any, Literal

import numpy as np

from app.core.logging import get_logger

logger = get_logger("core.simulator")

FIXED_LIGHT_COURSES: tuple[dict[str, Any], ...] = (
    {"name": "Math", "credits": 4.0, "grade": 9.0},
    {"name": "Systems", "credits": 3.0, "grade": 8.5},
    {"name": "Algorithms", "credits": 4.0, "grade": 9.5},
    {"name": "Networks", "credits": 3.0, "grade": 8.0},
)
FIXED_HEAVY_INPUT: str = "cloudbalance-fixed-workload"
FIXED_HEAVY_ITERATIONS: int = 150000


def build_paired_random_schedule(
    duration_s: float,
    lambda_rate: float,
    heavy_ratio: float,
    seed: int,
    client_no: int,
) -> list[tuple[float, str]]:
    """Build deterministic seeded random Poisson arrival schedule (order-statistic) with exact parity.

    Produces genuine random bursts and lulls (sorted i.i.d. Uniform timestamps = conditional
    homogeneous Poisson process) with exact task count and heavy/light split replayed identically
    across MILP and Round Robin phases.
    """
    safe_dur = max(0.05, float(duration_s))
    safe_rate = max(0.01, float(lambda_rate))
    safe_heavy = min(1.0, max(0.0, float(heavy_ratio)))

    count = min(5000, max(1, round(safe_dur * safe_rate)))
    heavy_count = round(count * safe_heavy)
    light_count = count - heavy_count

    rng = random.Random(((int(seed) * 1000003) + (int(client_no) * 10007)) & 0xFFFFFFFF)
    types = ["heavy"] * heavy_count + ["light"] * light_count
    rng.shuffle(types)

    margin = min(0.35, safe_dur * 0.05)
    effective_span = max(0.05, safe_dur - margin)
    offsets = sorted(round(rng.uniform(0.0, effective_span), 6) for _ in range(count))
    return list(zip(offsets, types, strict=True))


def build_fixed_uniform_schedule(
    duration_s: float,
    lambda_rate: float,
    heavy_ratio: float,
    seed: int,
    client_no: int,
    num_clients: int = 3,
) -> list[tuple[float, str]]:
    """Build deterministic fixed-count, uniformly spaced, client-staggered schedule."""
    safe_dur = max(0.05, float(duration_s))
    safe_rate = max(0.01, float(lambda_rate))
    safe_heavy = min(1.0, max(0.0, float(heavy_ratio)))
    safe_clients = max(1, int(num_clients))

    count = max(1, round(safe_dur * safe_rate))
    heavy_count = round(count * safe_heavy)
    light_count = count - heavy_count

    types = ["heavy"] * heavy_count + ["light"] * light_count
    rng = random.Random(((int(seed) * 1000003) + (int(client_no) * 10007)) & 0xFFFFFFFF)
    rng.shuffle(types)

    margin = min(0.35, safe_dur * 0.05)
    effective_span = max(0.05, safe_dur - margin)
    step = effective_span / count
    stagger = ((max(1, int(client_no)) - 1) / safe_clients) * step
    return [(round(i * step + stagger, 6), task_type) for i, task_type in enumerate(types)]


def build_deterministic_schedule(
    duration_s: float,
    lambda_rate: float,
    heavy_ratio: float,
    seed: int,
    client_no: int,
) -> list[tuple[float, str]]:
    """Build the full schedule BEFORE starting, deterministically from seed + client_no.

    Matches scripts/load_client.py:
    - Exponential gaps with mean 1 / lambda_rate.
    - Heavy tasks with probability heavy_ratio.
    """
    rng = np.random.default_rng(abs(int(seed) + int(client_no)))
    schedule: list[tuple[float, str]] = []
    curr_time = 0.0
    mean_gap = 1.0 / max(0.001, lambda_rate)

    while curr_time < duration_s:
        gap = float(rng.exponential(scale=mean_gap))
        curr_time += gap
        if curr_time >= duration_s:
            break
        is_heavy = float(rng.random()) < heavy_ratio
        task_type = "heavy" if is_heavy else "light"
        schedule.append((curr_time, task_type))

    return schedule


class AppProxyRequest:
    """Minimal request proxy carrying app.state for internal task dispatch."""

    def __init__(self, app: Any) -> None:
        if hasattr(app, "state"):
            self.app = app
        else:
            class _AppWrapper:
                def __init__(self, st: Any) -> None:
                    self.state = st
            self.app = _AppWrapper(app)


class InternalLoadSimulator:
    """Manages internal client worker loops (sim-1, sim-2, sim-3)."""

    def __init__(self) -> None:
        self._running: bool = False
        self._client_tasks: list[asyncio.Task[None]] = []
        self._dispatch_tasks: set[asyncio.Task[Any]] = set()
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._awaiting_entry: int = 0
        self._all_entered: asyncio.Event | None = None
        self._all_entered_loop: asyncio.AbstractEventLoop | None = None
        self._run_gen: int = 0
        self.counters: dict[str, int] = {"sent": 0, "ok": 0, "failed": 0}

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _get_all_entered_event(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._all_entered is None or self._all_entered_loop is not loop:
            self._all_entered = asyncio.Event()
            self._all_entered_loop = loop
            if self._awaiting_entry <= 0:
                self._all_entered.set()
        return self._all_entered

    def _begin_entry_tracking(self) -> Callable[[], None]:
        self._awaiting_entry += 1
        self._get_all_entered_event().clear()
        run_gen = self._run_gen
        entered = False

        def _mark_entered() -> None:
            nonlocal entered
            if entered:
                return
            entered = True
            if self._run_gen != run_gen:
                return
            self._awaiting_entry = max(0, self._awaiting_entry - 1)
            if self._awaiting_entry <= 0 and self._all_entered is not None:
                self._all_entered.set()

        return _mark_entered

    @property
    def is_running(self) -> bool:
        return self._running

    def get_counters(self) -> dict[str, int]:
        return dict(self.counters)

    def reset_counters(self) -> None:
        self.counters = {"sent": 0, "ok": 0, "failed": 0}

    def _stop_unlocked(self) -> None:
        """Cancel all simulated clients and pending background dispatches without locking."""
        was_active = self._running or bool(self._client_tasks) or bool(self._dispatch_tasks)
        self._running = False
        self._run_gen += 1
        for task in self._client_tasks:
            if not task.done():
                task.cancel()
        self._client_tasks.clear()

        for d_task in list(self._dispatch_tasks):
            if not d_task.done():
                d_task.cancel()
        self._dispatch_tasks.clear()

        self._awaiting_entry = 0
        if self._all_entered is not None:
            self._all_entered.set()

        if was_active:
            logger.info("load_simulator_stopped", counters=self.counters)

    async def start(
        self,
        app: Any,
        duration_s: float,
        lambda_per_client: float,
        heavy_ratio: float,
        seed: int,
        start_at: float,
        num_clients: int = 3,
        on_result: Callable[[str], None] | None = None,
        fixed_uniform: bool = False,
        paired_random: bool = False,
    ) -> None:
        """Start N simulated client workers."""
        async with self._get_lock():
            if self._running or self._client_tasks or self._dispatch_tasks:
                self._stop_unlocked()

            self._running = True
            self._run_gen += 1
            self._awaiting_entry = 0
            self._get_all_entered_event().set()
            self.reset_counters()
            self._client_tasks = []

            exact_replay = fixed_uniform or paired_random
            for i in range(1, num_clients + 1):
                client_id = f"sim-{i}"
                if paired_random:
                    schedule = build_paired_random_schedule(
                        duration_s=duration_s,
                        lambda_rate=lambda_per_client,
                        heavy_ratio=heavy_ratio,
                        seed=seed,
                        client_no=i,
                    )
                elif fixed_uniform:
                    schedule = build_fixed_uniform_schedule(
                        duration_s=duration_s,
                        lambda_rate=lambda_per_client,
                        heavy_ratio=heavy_ratio,
                        seed=seed,
                        client_no=i,
                        num_clients=num_clients,
                    )
                else:
                    schedule = build_deterministic_schedule(
                        duration_s=duration_s,
                        lambda_rate=lambda_per_client,
                        heavy_ratio=heavy_ratio,
                        seed=seed,
                        client_no=i,
                    )
                task = asyncio.create_task(
                    self._run_client_schedule(
                        app=app,
                        client_id=client_id,
                        schedule=schedule,
                        start_at=start_at,
                        duration_s=duration_s,
                        on_result=on_result,
                        lambda_per_client=lambda_per_client,
                        fixed_uniform=exact_replay,
                    ),
                    name=f"sim-client-{client_id}",
                )
                self._client_tasks.append(task)

            logger.info(
                "load_simulator_started",
                clients=num_clients,
                duration_s=duration_s,
                lambda_per_client=lambda_per_client,
                seed=seed,
                fixed_uniform=fixed_uniform,
                paired_random=paired_random,
            )

    async def stop_spawning(self) -> None:
        """Stop creating new simulated tasks while allowing already-sent tasks to finish draining."""
        async with self._get_lock():
            self._running = False
            for task in self._client_tasks:
                if not task.done():
                    task.cancel()
            self._client_tasks.clear()
            if self._all_entered is not None:
                self._all_entered.set()

    async def wait_spawning_and_entry_complete(self) -> None:
        """Wait until all client schedules finish emitting and every emitted task has registered."""
        tasks = list(self._client_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._awaiting_entry > 0:
            await self._get_all_entered_event().wait()

    async def stop(self) -> None:
        """Cancel all simulated clients and pending background dispatches."""
        async with self._get_lock():
            self._stop_unlocked()

    async def _run_client_schedule(
        self,
        app: Any,
        client_id: str,
        schedule: list[tuple[float, str]],
        start_at: float,
        duration_s: float,
        on_result: Callable[[str], None] | None = None,
        lambda_per_client: float | None = None,
        fixed_uniform: bool = False,
    ) -> None:
        """Run the pre-built deterministic schedule for a single simulated client."""
        # 1. Wait until start_at
        now = time.time()
        wait_s = max(0.0, start_at - now)
        if wait_s > 0:
            await asyncio.sleep(wait_s)

        client_start_mono = time.monotonic()

        for offset_time, task_type in schedule:
            if not self._running:
                break

            target_mono = client_start_mono + offset_time
            sleep_gap = target_mono - time.monotonic()
            if sleep_gap > 0:
                await asyncio.sleep(sleep_gap)

            if not self._running:
                break
            if not fixed_uniform and time.monotonic() - client_start_mono >= duration_s:
                break

            mark_entered = self._begin_entry_tracking()
            # Send task asynchronously without blocking next scheduled dispatch
            d_task = asyncio.create_task(
                self._dispatch_single_task(
                    app=app,
                    client_id=client_id,
                    task_type=task_type,
                    on_result=on_result,
                    lambda_per_client=lambda_per_client,
                    mark_entered=mark_entered,
                )
            )
            self._dispatch_tasks.add(d_task)

            def _on_dispatch_done(
                done_task: asyncio.Task[Any],
                _mark: Callable[[], None] = mark_entered,
            ) -> None:
                self._dispatch_tasks.discard(done_task)
                _mark()

            d_task.add_done_callback(_on_dispatch_done)

    async def _dispatch_single_task(
        self,
        app: Any,
        client_id: str,
        task_type: str,
        on_result: Callable[[str], None] | None = None,
        lambda_per_client: float | None = None,
        mark_entered: Callable[[], None] | None = None,
    ) -> None:
        """Execute task contract request and update counters."""
        from app.api.tasks import TaskContractRequest, execute_task_contract

        on_entry = mark_entered if mark_entered is not None else self._begin_entry_tracking()
        self.counters["sent"] += 1
        is_heavy = task_type == "heavy"
        canonical_type: Literal["light", "heavy"] = "heavy" if is_heavy else "light"
        payload: dict[str, Any] = (
            {"data": FIXED_HEAVY_INPUT, "iterations": FIXED_HEAVY_ITERATIONS}
            if is_heavy
            else {"courses": [dict(c) for c in FIXED_LIGHT_COURSES]}
        )
        lam = float(lambda_per_client) if lambda_per_client is not None else 0.0
        client_rate = round(lam, 4) if 0.5 <= lam <= 10.0 else None
        req = TaskContractRequest(
            client_id=client_id,
            task_type=canonical_type,
            sent_at=round(time.time(), 3),
            size=FIXED_HEAVY_ITERATIONS if is_heavy else 4,
            payload=payload,
            client_task_type=canonical_type,
            client_rate=client_rate,
        )
        dummy_req = AppProxyRequest(app=app)

        try:
            resp = await execute_task_contract(
                req,
                dummy_req,  # type: ignore[arg-type]
                internal_sim=True,
                on_registered=on_entry,
            )
            res_dict = resp.result if isinstance(resp.result, dict) else {}
            st = str(res_dict.get("status", "")).lower()

            if "503" in st or "rejected" in st:
                self.counters["failed"] += 1
                if on_result:
                    on_result("rejected_503")
            elif "timeout" in st or "error" in st or "unavailable" in st or "error" in res_dict:
                self.counters["failed"] += 1
                if on_result:
                    on_result("timeout" if "timeout" in st else "error")
            else:
                self.counters["ok"] += 1
                if on_result:
                    on_result("ok")
        except Exception as exc:
            self.counters["failed"] += 1
            if on_result:
                on_result("error")
            logger.warning("sim_task_dispatch_failed", client_id=client_id, error=str(exc))
        finally:
            on_entry()


simulator_manager = InternalLoadSimulator()
