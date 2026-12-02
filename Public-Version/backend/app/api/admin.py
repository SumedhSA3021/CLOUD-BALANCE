"""Admin Test Lifecycle and Stats API Endpoints (C2 & C4).

Endpoints:
- POST /admin/test/start (Bearer ADMIN_TOKEN)
- POST /admin/test/stop (Bearer ADMIN_TOKEN)
- GET /test/status (Public)
- GET /admin/stats/summary (Bearer ADMIN_TOKEN)
- GET /admin/stats/download (Bearer ADMIN_TOKEN)
- POST /admin/stats/reset (Bearer ADMIN_TOKEN)
"""

from __future__ import annotations

import asyncio
import csv
import io
import secrets
import time
import uuid
from collections import deque
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.logger import (
    TEST_LOG_COLUMNS,
    TEST_LOG_PATH,
    TEST_SUMMARY_COLUMNS,
    TEST_SUMMARY_PATH,
    WORKER_SAMPLES_COLUMNS,
    WORKER_SAMPLES_PATH,
    csv_logger,
    log_task_record,
    sample_logger,
    write_test_summary,
)
from app.core.logging import get_logger
from app.core.paired_eval import PairedTestPlan, PhaseSpec, evaluate_paired_summaries
from app.core.security import resolve_app_settings, verify_admin_token
from app.core.simulator import simulator_manager
from app.schedulers.ortools_milp import get_fallback_call_count
from app.schedulers.test_hooks import (
    ModeLockedError,
    end_test,
    is_test_running,
    reset_redis_test_keys,
    start_test,
    transition_test_phase,
)

logger = get_logger("api.admin")

admin_router = APIRouter(prefix="/admin", tags=["admin"])
public_test_router = APIRouter(tags=["test-status"])


class TestState(StrEnum):
    IDLE = "idle"
    ARMED = "armed"
    RUNNING = "running"
    DRAINING = "draining"
    COOLDOWN = "cooldown"


class StartTestRequest(BaseModel):
    """Payload for POST /admin/test/start."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    mode: str = Field(
        ...,
        description="Scheduler test mode: 'round_robin' or 'milp' (accepts 'ortools_milp' alias)",
    )
    duration_s: float = Field(default=60.0, gt=0.0, le=120.0)
    lambda_per_client: float = Field(default=3.0, gt=0.0, le=1000.0)
    heavy_ratio: float = Field(default=0.3, ge=0.0, le=1.0)
    seed: int = Field(default=42)
    load_source: str = Field(default="external", description="'external' or 'simulator'")
    arming_delay_sec: float | None = Field(
        default=None,
        ge=3.0,
        le=30.0,
        description="Optional arming delay before start_at (3..30s; defaults to 5.0s).",
    )

    @field_validator("mode", mode="before")
    @classmethod
    def validate_mode(cls, v: Any) -> str:
        cleaned = str(v).lower().strip()
        if cleaned in ("round_robin", "rr"):
            return "round_robin"
        if cleaned in ("milp", "ortools_milp"):
            return "milp"
        raise ValueError(f"Unsupported scheduler mode '{v}'. Use 'round_robin' or 'milp'.")

    @field_validator("load_source", mode="before")
    @classmethod
    def validate_load_source(cls, v: Any) -> str:
        cleaned = str(v or "simulator").lower().strip()
        if cleaned not in ("simulator", "external"):
            raise ValueError(f"Unsupported load_source '{v}'. Use 'simulator' or 'external'.")
        return cleaned


class StartPairedTestRequest(BaseModel):
    """Payload for POST /admin/test/paired/start ('MILP vs RR' paired mode)."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    duration_s: float = Field(default=30.0, gt=0.0, le=120.0)
    cooldown_s: float = Field(default=20.0, ge=0.0, le=300.0)
    order: str = Field(
        default="alternate",
        description="Paired phase ordering: 'milp_first', 'rr_first', or 'alternate'",
    )
    repeats: int = Field(default=3, ge=1, le=10)
    lambda_per_client: float = Field(default=3.0, gt=0.0, le=1000.0)
    heavy_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    seed: int = Field(default=42)
    load_source: str = Field(default="simulator", description="'simulator' or 'external'")
    arming_delay_sec: float | None = Field(
        default=None,
        ge=3.0,
        le=30.0,
        description="Optional arming delay before each phase start_at (3..30s).",
    )
    idle_cpu_threshold_pct: float = Field(
        default=10.0,
        ge=0.0,
        le=100.0,
        description="Max worker CPU % required before starting the next phase.",
    )
    cooldown_timeout_sec: float | None = Field(
        default=None,
        gt=0.0,
        le=600.0,
        description="Maximum total seconds spent waiting in cooldown before proceeding.",
    )

    @field_validator("order", mode="before")
    @classmethod
    def validate_order(cls, v: Any) -> str:
        cleaned = str(v or "alternate").lower().strip()
        if cleaned not in ("milp_first", "rr_first", "alternate"):
            raise ValueError(
                f"Unsupported order '{v}'. Use 'milp_first', 'rr_first', or 'alternate'."
            )
        return cleaned

    @field_validator("load_source", mode="before")
    @classmethod
    def validate_paired_load_source(cls, v: Any) -> str:
        cleaned = str(v or "simulator").lower().strip()
        if cleaned not in ("simulator", "external"):
            raise ValueError(f"Unsupported load_source '{v}'. Use 'simulator' or 'external'.")
        return cleaned


class TestStatusResponse(BaseModel):
    """Payload returned by GET /test/status."""

    model_config = ConfigDict(extra="ignore")

    state: str
    test_id: str | None = None
    mode: str | None = None
    start_at: float | None = None
    duration_s: float | None = None
    seed: int | None = None
    lambda_per_client: float | None = None
    heavy_ratio: float | None = None
    load_source: str | None = None
    sent: int | None = 0
    ok: int | None = 0
    failed: int | None = 0
    server_time: float | None = None
    # Additive Phase 2 paired-mode status fields
    test_mode: str | None = None
    pair_id: str | None = None
    pair_index: int | None = None
    total_pairs: int | None = None
    phase_index: int | None = None
    total_phases: int | None = None
    phase_order: str | None = None
    cooldown_remaining_s: float | None = None
    cooldown_reason: str | None = None
    expected_total_s: float | None = None
    aborted: bool = False


class RegisteredClientsResponse(BaseModel):
    """Response for GET /admin/test/clients."""

    count: int
    clients: list[str]
    window_sec: float


class ActiveTestManager:
    """Manages state transitions: idle -> armed -> running -> draining -> idle."""

    def __init__(self) -> None:
        self.state: TestState = TestState.IDLE
        self.test_id: str | None = None
        self.mode: str | None = None
        self.start_at: float | None = None
        self.duration_s: float | None = None
        self.seed: int | None = None
        self.lambda_per_client: float | None = None
        self.heavy_ratio: float | None = None
        self.load_source: str = "external"
        self.counters: dict[str, int] = {"sent": 0, "ok": 0, "failed": 0}
        self.arming_delay_sec: float = 5.0
        self.drain_timeout_sec: float = 15.0
        self.sample_interval_sec: float = 1.0
        self.client_ready_window_sec: float = 10.0
        self._ready_clients: dict[str, float] = {}
        self._active_tasks: dict[str, dict[str, Any]] = {}
        self._timed_out_task_ids: set[str] = set()
        self._sealed_test_ids: deque[str] = deque(maxlen=256)
        self._finalizing_test_id: str | None = None
        self._stop_requested: bool = False
        self._app_state: Any = None
        self._lifecycle_task: asyncio.Task[None] | None = None
        self._sampler_task: asyncio.Task[None] | None = None
        self._summary_write_task: asyncio.Task[Any] | None = None
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self.test_mode: str = "single"
        self._paired_plan: PairedTestPlan | None = None
        self._active_phase: PhaseSpec | None = None
        self._cooldown_remaining_s: float | None = None
        self._cooldown_reason: str | None = None
        self._aborted_pairs_by_id: dict[str, set[int]] = {}
        self._completed_pair_phases: dict[int, set[str]] = {}

    def record_client_poll(self, client_id: str | None, sync: bool | None) -> None:
        """Track synced /client portals polling GET /test/status."""
        if not client_id:
            return
        cid = client_id.strip()[:64]
        if not cid:
            return
        if sync is False:
            self._ready_clients.pop(cid, None)
        elif sync is True:
            now = time.time()
            if cid not in self._ready_clients and len(self._ready_clients) >= 128:
                cutoff = now - self.client_ready_window_sec
                self._ready_clients = {
                    k: ts for k, ts in self._ready_clients.items() if ts >= cutoff
                }
                if len(self._ready_clients) >= 128:
                    return
            self._ready_clients[cid] = now

    def clear_ready_clients(self, max_age_sec: float | None = None) -> None:
        """Clear all registered client heartbeats or prune entries older than `max_age_sec`."""
        if max_age_sec is None:
            self._ready_clients.clear()
            return
        cutoff = time.time() - max(0.0, float(max_age_sec))
        self._ready_clients = {
            cid: ts for cid, ts in self._ready_clients.items() if ts > cutoff
        }

    def get_ready_clients(self, window_sec: float | None = None) -> list[str]:
        """Return sorted client IDs synced within the readiness window."""
        win = self.client_ready_window_sec if window_sec is None else max(0.0, float(window_sec))
        cutoff = time.time() - win
        self._ready_clients = {
            cid: ts for cid, ts in self._ready_clients.items() if ts >= cutoff
        }
        return sorted(self._ready_clients.keys())

    def register_inflight_task(self, task_id: str, entry: dict[str, Any]) -> None:
        """Track an active test request so draining leftovers can log status=timeout."""
        self._active_tasks[task_id] = entry

    def seal_test(self, test_id: str | None) -> None:
        """Mark a test_id as finalized so late-arriving tasks cannot append post-summary CSV rows."""
        if test_id and test_id != "none" and test_id not in self._sealed_test_ids:
            self._sealed_test_ids.append(test_id)

    def is_test_sealed(self, test_id: str | None) -> bool:
        """Return True if test_id has already been sealed for summary generation."""
        return bool(test_id and test_id != "none" and test_id in self._sealed_test_ids)

    def update_inflight_worker(
        self,
        task_id: str,
        assigned_worker: str,
        inflight_count: int,
        worker_cpu_pct: float,
        failover: bool = False,
    ) -> None:
        """Update tracked worker info when failover routes to a live worker."""
        entry = self._active_tasks.get(task_id)
        if entry is not None:
            entry["assigned_worker"] = assigned_worker
            entry["worker_inflight_at_dispatch"] = inflight_count
            entry["worker_cpu_pct_at_dispatch"] = worker_cpu_pct
            entry["failover"] = failover

    def complete_inflight_task(self, task_id: str, test_id: str | None = None) -> bool:
        """Mark task complete; return False if drain timed it out or test_id is already sealed."""
        if task_id in self._timed_out_task_ids:
            self._timed_out_task_ids.discard(task_id)
            return False
        self._active_tasks.pop(task_id, None)
        return not self.is_test_sealed(test_id)

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def record_task_result(self, status_code: str) -> None:
        """Record dispatched task outcome for active test counters."""
        if self.state == TestState.IDLE:
            return
        self.counters["sent"] += 1
        st = str(status_code).lower()
        if st == "ok":
            self.counters["ok"] += 1
        else:
            self.counters["failed"] += 1

    def get_status(self) -> dict[str, Any]:
        plan = self._paired_plan
        phase = self._active_phase
        return {
            "state": self.state.value,
            "test_id": self.test_id,
            "mode": self.mode,
            "start_at": self.start_at,
            "duration_s": self.duration_s,
            "seed": self.seed,
            "lambda_per_client": self.lambda_per_client,
            "heavy_ratio": self.heavy_ratio,
            "load_source": self.load_source,
            "sent": self.counters["sent"],
            "ok": self.counters["ok"],
            "failed": self.counters["failed"],
            "server_time": round(time.time(), 3),
            "test_mode": self.test_mode if self.state != TestState.IDLE else None,
            "pair_id": plan.pair_id if plan is not None else None,
            "pair_index": phase.pair_index if (plan is not None and phase is not None) else None,
            "total_pairs": plan.repeats if plan is not None else None,
            "phase_index": phase.phase_index if (plan is not None and phase is not None) else None,
            "total_phases": len(plan.phases) if plan is not None else None,
            "phase_order": phase.phase_order if (plan is not None and phase is not None) else None,
            "cooldown_remaining_s": self._cooldown_remaining_s,
            "cooldown_reason": self._cooldown_reason,
            "expected_total_s": plan.expected_total_s if plan is not None else None,
            "aborted": bool(plan.aborted) if plan is not None else False,
        }

    def get_active_client_plan(self, client_id: str) -> dict[str, Any]:
        """Return server-frozen schedule for the active paired phase (public read-only)."""
        plan = self._paired_plan
        phase = self._active_phase
        if (
            plan is None
            or phase is None
            or self.state not in (TestState.ARMED, TestState.RUNNING)
        ):
            return {"paired": False}
        schedule = plan.get_schedule_for_client(phase.pair_index, client_id)
        planned_heavy = sum(1 for item in schedule if item.get("task_type") == "heavy")
        planned_light = len(schedule) - planned_heavy
        return {
            "paired": True,
            "pair_id": plan.pair_id,
            "pair_index": phase.pair_index,
            "phase_index": phase.phase_index,
            "global_phase_index": phase.global_phase_index,
            "phase_order": phase.phase_order,
            "test_id": phase.test_id,
            "mode": phase.mode,
            "seed": phase.seed,
            "start_at": self.start_at,
            "duration_s": plan.duration_s,
            "lambda_per_client": plan.lambda_per_client,
            "heavy_ratio": plan.heavy_ratio,
            "planned_light": planned_light,
            "planned_heavy": planned_heavy,
            "schedule": schedule,
        }

    async def _reset_per_phase_state(
        self,
        app_state: Any,
        *,
        next_mode: str | None,
        next_test_id: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Reset ALL per-phase state: RR cursor, MILP counters, in-flight, live_dispatch, cached telemetry/queues."""
        resolved_state = getattr(app_state, "state", app_state) if app_state is not None else None
        redis_client = getattr(resolved_state, "redis_client", None) if resolved_state is not None else None
        in_flight = getattr(resolved_state, "in_flight_tracker", None) if resolved_state is not None else None
        milp_sched = getattr(resolved_state, "milp_scheduler", None) if resolved_state is not None else None
        client_stats = getattr(resolved_state, "client_stats", None) if resolved_state is not None else None
        cluster_state = getattr(resolved_state, "cluster_state", None) if resolved_state is not None else None

        transition_test_phase(
            mode=next_mode,
            redis_client=redis_client,
            in_flight_tracker=in_flight,
            test_id=next_test_id,
            metadata=metadata,
            schedule_async_redis_reset=False,
        )
        if redis_client is not None:
            if next_mode is not None and not getattr(redis_client, "_using_memory", True):
                await reset_redis_test_keys(redis_client, next_mode)
            elif next_mode is None:
                sched_state = getattr(resolved_state, "scheduler_state", None) if resolved_state is not None else None
                default_sched = str(getattr(sched_state, "active_scheduler_name", "ortools_milp"))
                await redis_client.set("sched_mode", default_sched)
                await redis_client.set("rr_counter", "0")
                for w in ("worker-1", "worker-2", "worker-3"):
                    await redis_client.set(f"inflight:{w}", "0")
                    await redis_client.set(f"cluster:inflight:{w}", "0")

        if milp_sched is not None and hasattr(milp_sched, "_rr_tie_break"):
            milp_sched._rr_tie_break = 0
        worker_feedback = getattr(resolved_state, "worker_feedback", None) if resolved_state is not None else None
        if worker_feedback is not None and hasattr(worker_feedback, "reset"):
            worker_feedback.reset()
        history_svc = getattr(resolved_state, "history", None) if resolved_state is not None else None
        if history_svc is not None and hasattr(history_svc, "clear_solver_latencies"):
            history_svc.clear_solver_latencies()
        if client_stats is not None and hasattr(client_stats, "reset"):
            client_stats.reset()
        if cluster_state is not None and hasattr(cluster_state, "reset_cached_phase_state"):
            await cluster_state.reset_cached_phase_state()

        self.counters = {"sent": 0, "ok": 0, "failed": 0}
        self._active_tasks.clear()
        self._timed_out_task_ids.clear()

    async def start(
        self,
        req: StartTestRequest,
        app_state: Any,
    ) -> dict[str, Any]:
        async with self._get_lock():
            if self.state != TestState.IDLE or is_test_running():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Another test is already active in state '{self.state.value}'. Only one test at a time.",
                )

            resolved_state = getattr(app_state, "state", app_state)
            test_id = f"test-{uuid.uuid4().hex[:8]}"
            mode = req.mode
            duration_s = float(req.duration_s)
            lambda_per_client = float(req.lambda_per_client)
            heavy_ratio = float(req.heavy_ratio)
            seed = int(req.seed)
            load_source = req.load_source
            effective_arming_delay = (
                float(req.arming_delay_sec)
                if req.arming_delay_sec is not None
                else self.arming_delay_sec
            )
            start_at = round(time.time() + effective_arming_delay, 3)

            redis_client = getattr(resolved_state, "redis_client", None)
            in_flight = getattr(resolved_state, "in_flight_tracker", None)
            try:
                start_test(
                    mode=mode,
                    redis_client=redis_client,
                    in_flight_tracker=in_flight,
                    test_id=test_id,
                    metadata={
                        "mode": mode,
                        "duration_s": duration_s,
                        "lambda_per_client": lambda_per_client,
                        "heavy_ratio": heavy_ratio,
                        "seed": seed,
                        "load_source": load_source,
                    },
                    schedule_async_redis_reset=False,
                )
            except ModeLockedError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc

            try:
                self.test_mode = "single"
                self._paired_plan = None
                self._active_phase = None
                self._cooldown_remaining_s = None
                self._cooldown_reason = None
                self.test_id = test_id
                self.mode = mode
                self.duration_s = duration_s
                self.lambda_per_client = lambda_per_client
                self.heavy_ratio = heavy_ratio
                self.seed = seed
                self.load_source = load_source
                worker_feedback = getattr(resolved_state, "worker_feedback", None)
                if worker_feedback is not None and hasattr(worker_feedback, "reset"):
                    worker_feedback.reset()
                if load_source == "external":
                    simulator_manager.reset_counters()
                self.counters = {"sent": 0, "ok": 0, "failed": 0}
                self._active_tasks.clear()
                self._timed_out_task_ids.clear()
                self._stop_requested = False
                self._app_state = app_state
                self.start_at = start_at
                self.state = TestState.ARMED

                if redis_client is not None and not getattr(redis_client, "_using_memory", True):
                    await reset_redis_test_keys(redis_client, mode)
            except Exception:
                self._reset_to_idle()
                raise

            # Spawn lifecycle worker
            self._lifecycle_task = asyncio.create_task(self._run_lifecycle(app_state))
            return self.get_status()

    async def start_paired(
        self,
        req: StartPairedTestRequest,
        app_state: Any,
    ) -> dict[str, Any]:
        """Start an automated paired 'MILP vs RR' run with frozen server plan and guarded cooldown."""
        async with self._get_lock():
            if self.state != TestState.IDLE or is_test_running():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Another test is already active in state '{self.state.value}'. Only one test at a time.",
                )

            resolved_state = getattr(app_state, "state", app_state)
            eff_arm = (
                float(req.arming_delay_sec)
                if req.arming_delay_sec is not None
                else self.arming_delay_sec
            )
            eff_cd_timeout = (
                float(req.cooldown_timeout_sec)
                if req.cooldown_timeout_sec is not None
                else max(float(req.cooldown_s) + 60.0, 90.0)
            )
            plan = PairedTestPlan.create(
                duration_s=float(req.duration_s),
                cooldown_s=float(req.cooldown_s),
                order=req.order,
                repeats=int(req.repeats),
                lambda_per_client=float(req.lambda_per_client),
                heavy_ratio=float(req.heavy_ratio),
                base_seed=int(req.seed),
                load_source=req.load_source,
                arming_delay_sec=eff_arm,
                idle_cpu_threshold_pct=float(req.idle_cpu_threshold_pct),
                cooldown_timeout_sec=eff_cd_timeout,
                ready_clients=self.get_ready_clients(),
            )
            first_phase = plan.phases[0]
            start_at = round(time.time() + eff_arm, 3)

            redis_client = getattr(resolved_state, "redis_client", None)
            in_flight = getattr(resolved_state, "in_flight_tracker", None)
            phase_meta = {
                "mode": first_phase.mode,
                "duration_s": plan.duration_s,
                "lambda_per_client": plan.lambda_per_client,
                "heavy_ratio": plan.heavy_ratio,
                "seed": first_phase.seed,
                "load_source": plan.load_source,
                "pair_id": plan.pair_id,
                "pair_index": first_phase.pair_index,
                "phase_order": first_phase.phase_order,
            }
            try:
                start_test(
                    mode=first_phase.mode,
                    redis_client=redis_client,
                    in_flight_tracker=in_flight,
                    test_id=first_phase.test_id,
                    metadata=phase_meta,
                    schedule_async_redis_reset=False,
                )
            except ModeLockedError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc

            try:
                self.test_mode = "paired"
                self._paired_plan = plan
                self._active_phase = first_phase
                self._completed_pair_phases = {}
                self._cooldown_remaining_s = None
                self._cooldown_reason = None
                self.test_id = first_phase.test_id
                self.mode = first_phase.mode
                self.duration_s = plan.duration_s
                self.lambda_per_client = plan.lambda_per_client
                self.heavy_ratio = plan.heavy_ratio
                self.seed = first_phase.seed
                self.load_source = plan.load_source
                self._stop_requested = False
                self._app_state = app_state
                self.start_at = start_at
                self.state = TestState.ARMED

                await self._reset_per_phase_state(
                    app_state,
                    next_mode=first_phase.mode,
                    next_test_id=first_phase.test_id,
                    metadata=phase_meta,
                )
            except Exception:
                self._reset_to_idle()
                raise

            self._lifecycle_task = asyncio.create_task(self._run_paired_lifecycle(app_state))
            return self.get_status()

    async def _drain_inflight_tasks(self, app_state: Any) -> None:
        """Transition to DRAINING, wait for active tasks up to drain_timeout_sec, and log leftovers."""
        self.state = TestState.DRAINING
        logger.info("test_lifecycle_draining", test_id=self.test_id)
        drain_deadline = time.time() + self.drain_timeout_sec
        resolved_state = getattr(app_state, "state", app_state) if app_state is not None else None
        in_flight = getattr(resolved_state, "in_flight_tracker", None) if resolved_state is not None else None

        while time.time() < drain_deadline:
            active = len(self._active_tasks)
            if in_flight is not None:
                for w in ("worker-1", "worker-2", "worker-3"):
                    active += in_flight.get_count(w)
            if active == 0:
                break
            await asyncio.sleep(0.05)

        if self._active_tasks:
            for leftover_id, entry in list(self._active_tasks.items()):
                self._active_tasks.pop(leftover_id, None)
                self._timed_out_task_ids.add(leftover_id)
                elapsed_ms = round((time.monotonic() - float(entry["start_mono"])) * 1000.0, 2)
                log_task_record(
                    test_id=str(entry["test_id"]),
                    mode=str(entry["mode"]),
                    seed=entry["seed"],
                    duration_s=entry["duration_s"],
                    lambda_per_client=entry["lambda_per_client"],
                    heavy_ratio=entry["heavy_ratio"],
                    client_id=str(entry["client_id"]),
                    task_id=leftover_id,
                    task_type=str(entry["task_type"]),
                    sent_at=entry["sent_at"],
                    scheduler_used=str(entry["scheduler_used"]),
                    dispatch_seq=entry["dispatch_seq"],
                    assigned_worker=str(entry["assigned_worker"]),
                    worker_inflight_at_dispatch=entry["worker_inflight_at_dispatch"],
                    worker_cpu_pct_at_dispatch=entry["worker_cpu_pct_at_dispatch"],
                    queue_ms=0.0,
                    exec_ms=0.0,
                    total_ms=elapsed_ms,
                    status="timeout",
                    failover=bool(entry.get("failover", False)),
                    client_rate=entry.get("client_rate"),
                    client_task_type=entry.get("client_task_type"),
                )
                self.record_task_result("timeout")

        if in_flight is not None:
            in_flight.clear()

    async def stop(self) -> dict[str, Any]:
        async with self._get_lock():
            if self.state == TestState.IDLE:
                return self.get_status()

            self._stop_requested = True
            plan = self._paired_plan
            if plan is not None:
                plan.aborted = True
                # Any pair that has not completed BOTH phases is marked invalid on abort
                incomplete_indices = {
                    p.pair_index
                    for p in plan.phases
                    if len(self._completed_pair_phases.get(p.pair_index, set())) < 2
                }
                plan.aborted_pair_indices.update(incomplete_indices)
                self._aborted_pairs_by_id.setdefault(plan.pair_id, set()).update(incomplete_indices)

            was_in_cooldown = self.state == TestState.COOLDOWN
            self.state = TestState.DRAINING

            # Stop spawning new simulated requests while allowing in-flight tasks to drain cleanly
            await simulator_manager.stop_spawning()

            task = self._lifecycle_task
            self._lifecycle_task = None
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

            if self._summary_write_task is not None and not self._summary_write_task.done():
                try:
                    await self._summary_write_task
                except Exception:
                    pass
                self._summary_write_task = None

            await self._stop_sampler()
            if not was_in_cooldown and self.test_id:
                await self._drain_inflight_tasks(self._app_state)
                await simulator_manager.stop()
                if plan is not None and self._app_state is not None:
                    await self._finalize_async(reset_idle=False)
                    await self._reset_per_phase_state(
                        self._app_state, next_mode=None, next_test_id=None, metadata={}
                    )
                    self._reset_to_idle()
                else:
                    await self._finalize_async()
            else:
                await simulator_manager.stop()
                if self._app_state is not None:
                    await self._reset_per_phase_state(
                        self._app_state, next_mode=None, next_test_id=None, metadata={}
                    )
                self._reset_to_idle()
            return self.get_status()

    async def _sample_worker_loop(self, test_id: str, app_state: Any) -> None:
        """Record per-worker telemetry samples every sample_interval_sec while RUNNING.

        Note: worker heartbeats update roughly every 1.5s, so real telemetry
        resolution in worker_samples.csv is ~1.5s.
        """
        resolved_state = getattr(app_state, "state", app_state) if app_state is not None else None
        cluster_state = getattr(resolved_state, "cluster_state", None) if resolved_state is not None else None
        in_flight = getattr(resolved_state, "in_flight_tracker", None) if resolved_state is not None else None
        if cluster_state is None:
            return

        interval = max(0.05, float(self.sample_interval_sec))
        start_mono = time.monotonic()
        tick = 0
        while self.state == TestState.RUNNING and self.test_id == test_id:
            try:
                workers = await cluster_state.get_active_workers()
                ts = round(time.time(), 3)
                for w in workers:
                    raw_cnt = in_flight.get_count(w.worker_id) if in_flight is not None else 0
                    res_cnt = (
                        in_flight.get_worker_in_flight(w.worker_id)[2]
                        if in_flight is not None and raw_cnt == 0
                        else 0
                    )
                    active_w = int(getattr(w, "active_task_count", 0) or 0)
                    inflight_val = max(active_w, raw_cnt, res_cnt)
                    sample_logger.log_sample(
                        {
                            "test_id": test_id,
                            "ts": ts,
                            "worker_id": w.worker_id,
                            "cpu_pct": round(float(w.cpu_percent), 2),
                            "mem_used_mb": round(float(w.memory_used_mb), 2),
                            "queue_len": max(0, int(getattr(w, "queue_length", 0) or 0)),
                            "inflight": max(0, inflight_val),
                        }
                    )
            except Exception as exc:
                logger.warning("worker_sampler_error", test_id=test_id, error=str(exc))

            tick += 1
            sleep_s = (start_mono + tick * interval) - time.monotonic()
            await asyncio.sleep(max(0.05, sleep_s) if sleep_s > 0 else interval)

    async def _stop_sampler(self) -> None:
        sampler = self._sampler_task
        self._sampler_task = None
        if sampler and not sampler.done():
            sampler.cancel()
            try:
                await sampler
            except (asyncio.CancelledError, Exception):
                pass
        await asyncio.to_thread(sample_logger.flush)

    async def _run_lifecycle(self, app_state: Any) -> None:
        try:
            # 1. Armed -> Wait until start_at
            now = time.time()
            wait_to_start = max(0.0, (self.start_at if self.start_at is not None else now) - now)
            if wait_to_start > 0:
                await asyncio.sleep(wait_to_start)

            # 2. Running
            self.state = TestState.RUNNING
            logger.info("test_lifecycle_running", test_id=self.test_id, mode=self.mode, load_source=self.load_source)
            dur = self.duration_s if self.duration_s is not None else 30.0
            lam = self.lambda_per_client if self.lambda_per_client is not None else 2.0
            hr = self.heavy_ratio if self.heavy_ratio is not None else 0.2
            sd = self.seed if self.seed is not None else 42

            if self.test_id:
                self._sampler_task = asyncio.create_task(
                    self._sample_worker_loop(self.test_id, app_state)
                )

            if self.load_source == "simulator":
                # Start built-in simulator
                await simulator_manager.start(
                    app=app_state,
                    duration_s=dur,
                    lambda_per_client=lam,
                    heavy_ratio=hr,
                    seed=sd,
                    start_at=self.start_at if self.start_at is not None else time.time(),
                    num_clients=3,
                    on_result=self.record_task_result,
                )

            await asyncio.sleep(dur)

            # Stop spawning new simulator requests while allowing in-flight tasks to drain
            if self.load_source == "simulator":
                await simulator_manager.stop_spawning()

            await self._stop_sampler()

            # 3. Draining: wait up to 15s (configurable) for in-flight tasks; mark leftovers timeout
            await self._drain_inflight_tasks(app_state)

        except asyncio.CancelledError:
            pass
        finally:
            await self._stop_sampler()
            if self._stop_requested:
                await simulator_manager.stop_spawning()
            else:
                await simulator_manager.stop()
                await self._finalize_async()

    async def _run_cooldown_wait(self, app_state: Any, plan: PairedTestPlan) -> None:
        """Wait >= cooldown_s AND until queue_depth==0, in_flight==0, worker CPU <= threshold (with timeout)."""
        self.state = TestState.COOLDOWN
        self.test_id = None
        self.mode = None
        self.start_at = None
        await self._reset_per_phase_state(
            app_state, next_mode=None, next_test_id=None, metadata={}
        )

        resolved_state = getattr(app_state, "state", app_state) if app_state is not None else None
        cluster_state = getattr(resolved_state, "cluster_state", None) if resolved_state is not None else None
        in_flight = getattr(resolved_state, "in_flight_tracker", None) if resolved_state is not None else None
        sched_state = getattr(resolved_state, "scheduler_state", None) if resolved_state is not None else None

        start_mono = time.monotonic()
        min_end = start_mono + max(0.0, float(plan.cooldown_s))
        hard_deadline = start_mono + max(float(plan.cooldown_s), float(plan.cooldown_timeout_sec))

        while not self._stop_requested:
            now_mono = time.monotonic()
            rem = max(0.0, min_end - now_mono)
            self._cooldown_remaining_s = round(rem, 1)

            if now_mono < min_end:
                self._cooldown_reason = f"Minimum cooldown ({rem:.0f}s remaining)"
                await asyncio.sleep(min(0.1, max(0.02, rem)))
                continue

            # Minimum cooldown elapsed; check cluster idle conditions
            queue_depth = int(getattr(sched_state, "queue_depth", 0) or 0)
            ctrl_inflight = 0
            worker_active = 0
            worker_queue = 0
            max_cpu = 0.0
            if cluster_state is not None:
                workers = await cluster_state.get_active_workers()
                for w in workers:
                    worker_active += max(0, int(getattr(w, "active_task_count", 0) or 0))
                    worker_queue += max(0, int(getattr(w, "queue_length", 0) or 0))
                    max_cpu = max(max_cpu, float(getattr(w, "cpu_percent", 0.0) or 0.0))
                    if in_flight is not None:
                        ctrl_inflight += in_flight.get_count(w.worker_id)
            elif in_flight is not None:
                for wid in ("worker-1", "worker-2", "worker-3"):
                    ctrl_inflight += in_flight.get_count(wid)

            total_q = queue_depth + worker_queue
            total_if = ctrl_inflight + worker_active
            if total_q == 0 and total_if == 0 and max_cpu <= plan.idle_cpu_threshold_pct:
                self._cooldown_remaining_s = 0.0
                self._cooldown_reason = "Cluster idle"
                break

            if now_mono >= hard_deadline:
                warn = (
                    f"Cooldown timeout reached (queue={total_q}, inflight={total_if}, "
                    f"max_cpu={max_cpu:.1f}% > {plan.idle_cpu_threshold_pct:.1f}%)"
                )
                plan.cooldown_warnings.append(warn)
                logger.warning("paired_cooldown_timeout", pair_id=plan.pair_id, detail=warn)
                self._cooldown_remaining_s = 0.0
                self._cooldown_reason = warn
                break

            self._cooldown_reason = (
                f"Waiting for idle (queue={total_q}, inflight={total_if}, "
                f"max_cpu={max_cpu:.1f}% <= {plan.idle_cpu_threshold_pct:.1f}%)"
            )
            await asyncio.sleep(0.1)

        self._cooldown_remaining_s = None
        self._cooldown_reason = None

    async def _finalize_phase_summary_only(self, phase: PhaseSpec, plan: PairedTestPlan) -> None:
        """Seal and persist one paired phase summary row without dropping out of paired lifecycle."""
        if self._finalizing_test_id == phase.test_id or self.is_test_sealed(phase.test_id):
            return
        self._finalizing_test_id = phase.test_id
        fb_count = (
            get_fallback_call_count()
            if str(phase.mode).lower().strip() in ("milp", "ortools_milp")
            else 0
        )
        self.seal_test(phase.test_id)
        if self.test_id == phase.test_id:
            self.test_id = None
        try:
            writer_task = asyncio.create_task(
                asyncio.to_thread(
                    write_test_summary,
                    test_id=phase.test_id,
                    mode=phase.mode,
                    seed=phase.seed,
                    duration_s=plan.duration_s,
                    lambda_per_client=plan.lambda_per_client,
                    heavy_ratio=plan.heavy_ratio,
                    log_path=TEST_LOG_PATH,
                    summary_path=TEST_SUMMARY_PATH,
                    milp_fallback_count=fb_count,
                    samples_path=WORKER_SAMPLES_PATH,
                    pair_id=plan.pair_id,
                    pair_index=phase.pair_index,
                    phase_order=phase.phase_order,
                )
            )
            self._summary_write_task = writer_task
            await asyncio.shield(writer_task)
            self._completed_pair_phases.setdefault(phase.pair_index, set()).add(phase.mode)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("paired_phase_summary_write_error", test_id=phase.test_id, error=str(exc))
        finally:
            if self._summary_write_task is not None and self._summary_write_task.done():
                self._summary_write_task = None
            self._finalizing_test_id = None

    async def _run_paired_lifecycle(self, app_state: Any) -> None:
        """Execute all frozen phases of a paired 'MILP vs RR' session with strict isolation."""
        plan = self._paired_plan
        if plan is None:
            self._reset_to_idle()
            return
        try:
            for idx, phase in enumerate(plan.phases):
                if self._stop_requested:
                    break

                if idx > 0:
                    phase_meta = {
                        "mode": phase.mode,
                        "duration_s": plan.duration_s,
                        "lambda_per_client": plan.lambda_per_client,
                        "heavy_ratio": plan.heavy_ratio,
                        "seed": phase.seed,
                        "load_source": plan.load_source,
                        "pair_id": plan.pair_id,
                        "pair_index": phase.pair_index,
                        "phase_order": phase.phase_order,
                    }
                    await self._reset_per_phase_state(
                        app_state,
                        next_mode=phase.mode,
                        next_test_id=phase.test_id,
                        metadata=phase_meta,
                    )
                    self._active_phase = phase
                    self.test_id = phase.test_id
                    self.mode = phase.mode
                    self.seed = phase.seed
                    self.duration_s = plan.duration_s
                    self.lambda_per_client = plan.lambda_per_client
                    self.heavy_ratio = plan.heavy_ratio
                    self.start_at = round(time.time() + plan.arming_delay_sec, 3)
                    self.state = TestState.ARMED

                now = time.time()
                wait_to_start = max(0.0, (self.start_at if self.start_at is not None else now) - now)
                if wait_to_start > 0:
                    await asyncio.sleep(wait_to_start)

                if self._stop_requested:
                    break

                self.state = TestState.RUNNING
                logger.info(
                    "paired_phase_running",
                    pair_id=plan.pair_id,
                    pair_index=phase.pair_index,
                    phase_index=phase.phase_index,
                    test_id=phase.test_id,
                    mode=phase.mode,
                )
                self._sampler_task = asyncio.create_task(
                    self._sample_worker_loop(phase.test_id, app_state)
                )

                if plan.load_source == "simulator":
                    await simulator_manager.start(
                        app=app_state,
                        duration_s=plan.duration_s,
                        lambda_per_client=plan.lambda_per_client,
                        heavy_ratio=plan.heavy_ratio,
                        seed=phase.seed,
                        start_at=self.start_at if self.start_at is not None else time.time(),
                        num_clients=3,
                        on_result=self.record_task_result,
                        paired_random=True,
                    )
                    await asyncio.gather(
                        asyncio.sleep(plan.duration_s),
                        simulator_manager.wait_spawning_and_entry_complete(),
                    )
                    await simulator_manager.stop_spawning()
                else:
                    await asyncio.sleep(plan.duration_s)

                await self._stop_sampler()
                await self._drain_inflight_tasks(app_state)
                if plan.load_source == "simulator":
                    await simulator_manager.stop()
                await self._finalize_phase_summary_only(phase, plan)

                has_more = idx + 1 < len(plan.phases)
                if has_more and not self._stop_requested:
                    await self._run_cooldown_wait(app_state, plan)
        except asyncio.CancelledError:
            pass
        finally:
            await self._stop_sampler()
            if self._stop_requested:
                await simulator_manager.stop_spawning()
            else:
                await simulator_manager.stop()
                await self._reset_per_phase_state(
                    app_state, next_mode=None, next_test_id=None, metadata={}
                )
                self._reset_to_idle()

    def _capture_finalization_snapshot(
        self,
    ) -> tuple[str, str, int | str, float, float, float, str, int | str, str] | None:
        """Atomically claim active test metadata for summary writing before entering IDLE."""
        if self.state == TestState.IDLE or not self.test_id:
            return None
        if self._finalizing_test_id == self.test_id or self.is_test_sealed(self.test_id):
            return None
        self._finalizing_test_id = self.test_id
        plan = self._paired_plan
        phase = self._active_phase
        return (
            self.test_id,
            self.mode or "milp",
            self.seed if self.seed is not None else 0,
            self.duration_s if self.duration_s is not None else 0.0,
            self.lambda_per_client if self.lambda_per_client is not None else 0.0,
            self.heavy_ratio if self.heavy_ratio is not None else 0.0,
            plan.pair_id if plan is not None else "",
            phase.pair_index if (plan is not None and phase is not None) else "",
            phase.phase_order if (plan is not None and phase is not None) else "",
        )

    def _reset_to_idle(self) -> None:
        """Reset manager state to IDLE after summary row is safely persisted."""
        self.state = TestState.IDLE
        self.test_mode = "single"
        self._paired_plan = None
        self._active_phase = None
        self._cooldown_remaining_s = None
        self._cooldown_reason = None
        self.test_id = None
        self.mode = None
        self.start_at = None
        self.duration_s = None
        self.seed = None
        self.lambda_per_client = None
        self.heavy_ratio = None
        self._finalizing_test_id = None
        self._lifecycle_task = None
        end_test()

    async def _finalize_async(self, *, reset_idle: bool = True) -> None:
        """Seal test_id and write summary row BEFORE flipping state to IDLE so callers never race."""
        snap = self._capture_finalization_snapshot()
        try:
            if snap is not None:
                tid, mode, seed, dur, lam, hr, p_id, p_idx, p_order = snap
                fb_count = (
                    get_fallback_call_count()
                    if str(mode).lower().strip() in ("milp", "ortools_milp")
                    else 0
                )
                self.seal_test(tid)
                try:
                    await asyncio.to_thread(
                        write_test_summary,
                        test_id=tid,
                        mode=mode,
                        seed=seed,
                        duration_s=dur,
                        lambda_per_client=lam,
                        heavy_ratio=hr,
                        log_path=TEST_LOG_PATH,
                        summary_path=TEST_SUMMARY_PATH,
                        milp_fallback_count=fb_count,
                        samples_path=WORKER_SAMPLES_PATH,
                        pair_id=p_id,
                        pair_index=p_idx,
                        phase_order=p_order,
                    )
                except Exception as e:
                    logger.error("test_summary_write_error", error=str(e))
        finally:
            if reset_idle:
                self._reset_to_idle()


test_manager = ActiveTestManager()


class AdminLoginRequest(BaseModel):
    """Payload for POST /admin/auth/login."""

    model_config = ConfigDict(extra="ignore")

    token: str = Field(..., min_length=1)


class AdminAuthResponse(BaseModel):
    """Payload returned by Admin authentication endpoints."""

    authenticated: bool
    role: str = "admin"


@admin_router.post("/auth/login", response_model=AdminAuthResponse)
async def admin_auth_login(payload: AdminLoginRequest, request: Request) -> AdminAuthResponse:
    """Verify Admin bearer token and confirm administrative session access."""
    expected = resolve_app_settings(request).admin_token
    candidate = payload.token.strip()
    if not candidate or not secrets.compare_digest(candidate, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin bearer token",
        )
    return AdminAuthResponse(authenticated=True, role="admin")


@admin_router.get("/auth/verify", response_model=AdminAuthResponse)
async def admin_auth_verify(
    _auth: None = Depends(verify_admin_token),
) -> AdminAuthResponse:
    """Verify currently presented Admin Bearer token."""
    return AdminAuthResponse(authenticated=True, role="admin")


@admin_router.post("/test/start", response_model=TestStatusResponse)
async def admin_start_test(
    payload: StartTestRequest,
    request: Request,
    _auth: None = Depends(verify_admin_token),
) -> dict[str, Any]:
    """Start an automated single-mode benchmark test ('MILP and RR')."""
    return await test_manager.start(payload, request.app)


@admin_router.post("/test/paired/start", response_model=TestStatusResponse)
async def admin_start_paired_test(
    payload: StartPairedTestRequest,
    request: Request,
    _auth: None = Depends(verify_admin_token),
) -> dict[str, Any]:
    """Start an automated paired 'MILP vs RR' benchmark session with frozen schedule & cooldown."""
    return await test_manager.start_paired(payload, request.app)


def _read_csv_rows_sync(path: Any) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with csv_logger._lock, open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


@admin_router.get("/test/paired/results")
async def admin_get_paired_results(
    pair_id: str | None = Query(default=None, max_length=64),
    _auth: None = Depends(verify_admin_token),
) -> dict[str, Any]:
    """Evaluate paired test results into validity badges, 95% t-CIs, and fixed balance verdict."""
    await asyncio.to_thread(csv_logger.flush)
    summary_rows = await asyncio.to_thread(_read_csv_rows_sync, TEST_SUMMARY_PATH)
    log_rows = await asyncio.to_thread(_read_csv_rows_sync, TEST_LOG_PATH)

    return evaluate_paired_summaries(
        summary_rows,
        log_rows=log_rows,
        pair_id=pair_id,
        aborted_pairs_by_id=test_manager._aborted_pairs_by_id,
    )


@admin_router.post("/test/stop", response_model=TestStatusResponse)
async def admin_stop_test(
    _auth: None = Depends(verify_admin_token),
) -> dict[str, Any]:
    """Stop active benchmark test (single or paired), drain in-flight, and leave cluster idle."""
    return await test_manager.stop()


@admin_router.get("/test/clients", response_model=RegisteredClientsResponse)
async def get_registered_clients(
    _auth: None = Depends(verify_admin_token),
) -> RegisteredClientsResponse:
    """List synced /client portals that polled /test/status recently."""
    clients = test_manager.get_ready_clients()
    return RegisteredClientsResponse(
        count=len(clients),
        clients=clients,
        window_sec=test_manager.client_ready_window_sec,
    )


@public_test_router.get("/test/status", response_model=TestStatusResponse)
async def get_test_status(
    client_id: str | None = Query(default=None, max_length=64),
    sync: bool | None = Query(default=None),
) -> dict[str, Any]:
    """Public status endpoint reporting state, test_id, and benchmark parameters."""
    test_manager.record_client_poll(client_id, sync)
    return test_manager.get_status()


@public_test_router.get("/test/plan")
async def get_test_plan(
    client_id: str = Query(default="client-default", max_length=64),
) -> dict[str, Any]:
    """Public endpoint returning the server-frozen schedule for the active paired phase."""
    return test_manager.get_active_client_plan(client_id)


# --- C4: Summary and Stats Endpoints ---


@admin_router.get("/stats/summary")
async def get_stats_summary(
    _auth: None = Depends(verify_admin_token),
) -> list[dict[str, Any]]:
    """Return all rows from data/test_summary.csv."""
    await asyncio.to_thread(csv_logger.flush)
    return await asyncio.to_thread(_read_csv_rows_sync, TEST_SUMMARY_PATH)


def _build_scoped_summary_csv_sync(scope_norm: str) -> str:
    """Return CSV text from TEST_SUMMARY_PATH filtered to 'single' or 'paired' rows."""
    buf = io.StringIO()
    with csv_logger._lock:
        if not TEST_SUMMARY_PATH.exists():
            TEST_SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(TEST_SUMMARY_PATH, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(TEST_SUMMARY_COLUMNS)
        with open(TEST_SUMMARY_PATH, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            dict_writer = csv.DictWriter(
                buf, fieldnames=TEST_SUMMARY_COLUMNS, extrasaction="ignore"
            )
            dict_writer.writeheader()
            for row in reader:
                raw_pair_id = row.get("pair_id")
                has_pair = bool(str("" if raw_pair_id is None else raw_pair_id).strip())
                if (scope_norm == "single" and not has_pair) or (
                    scope_norm == "paired" and has_pair
                ):
                    dict_writer.writerow(
                        {
                            col: "" if row.get(col) is None else row.get(col, "")
                            for col in TEST_SUMMARY_COLUMNS
                        }
                    )
    return buf.getvalue()


@admin_router.get("/stats/download")
async def download_stats_summary(
    file: str = Query(default="summary", description="'summary', 'log', or 'samples'"),
    exclude_none: bool = Query(
        default=False,
        description="When file='log', exclude unattributed rows with test_id=='none'",
    ),
    scope: str | None = Query(
        default=None,
        description="Optional summary filter: 'single' (MILP and RR) or 'paired' (MILP vs RR)",
    ),
    _auth: None = Depends(verify_admin_token),
) -> Response:
    """Download data/test_summary.csv, data/test_log.csv, or data/worker_samples.csv."""
    await asyncio.to_thread(csv_logger.flush)
    await asyncio.to_thread(sample_logger.flush)
    scope_norm = scope.strip().lower() if scope is not None else ""
    if scope_norm in ("single", "paired"):
        out_filename = "test_summary.csv" if scope_norm == "single" else "test_log.csv"
        content = await asyncio.to_thread(_build_scoped_summary_csv_sync, scope_norm)
        return Response(
            content=content,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{out_filename}"'},
        )
    file_norm = file.lower()
    is_log = file_norm in ("log", "test_log")
    is_samples = file_norm in ("samples", "worker_samples")
    if is_samples:
        target_path = WORKER_SAMPLES_PATH
        filename = "worker_samples.csv"
        cols = WORKER_SAMPLES_COLUMNS
        lock = sample_logger._lock
    elif is_log:
        target_path = TEST_LOG_PATH
        filename = "test_log.csv"
        cols = TEST_LOG_COLUMNS
        lock = csv_logger._lock
    else:
        target_path = TEST_SUMMARY_PATH
        filename = "test_summary.csv"
        cols = TEST_SUMMARY_COLUMNS
        lock = csv_logger._lock

    with lock:
        if not target_path.exists():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with open(target_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(cols)

    if is_log and exclude_none:
        buf = io.StringIO()
        with csv_logger._lock, open(target_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            dict_writer = csv.DictWriter(buf, fieldnames=TEST_LOG_COLUMNS, extrasaction="ignore")
            dict_writer.writeheader()
            for row in reader:
                if row.get("test_id") != "none":
                    dict_writer.writerow({col: row.get(col, "") for col in TEST_LOG_COLUMNS})
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return FileResponse(
        path=str(target_path),
        media_type="text/csv",
        filename=filename,
    )


@admin_router.get("/stats/live")
async def get_live_dispatch_stats(
    _auth: None = Depends(verify_admin_token),
) -> dict[str, Any]:
    """Return per-worker dispatched counts bucketed by second for last 60s and test totals."""
    from app.core.live_stats import live_dispatch_tracker

    return live_dispatch_tracker.get_live_stats()


@admin_router.post("/stats/reset")
async def reset_stats(
    _auth: None = Depends(verify_admin_token),
) -> dict[str, str]:
    """Reset data/test_summary.csv, data/test_log.csv, and live dispatch counters."""
    if test_manager.state != TestState.IDLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot reset stats while a test is active. Stop the running test first.",
        )

    await asyncio.to_thread(csv_logger.reset_logs, TEST_LOG_PATH, TEST_SUMMARY_PATH)

    from app.core.live_stats import live_dispatch_tracker

    live_dispatch_tracker.reset_current_test()
    test_manager.counters = {"sent": 0, "ok": 0, "failed": 0}
    test_manager._aborted_pairs_by_id.clear()

    return {"status": "reset", "detail": "Test logs and summaries cleared"}
