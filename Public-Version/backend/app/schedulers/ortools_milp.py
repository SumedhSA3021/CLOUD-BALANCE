"""OR-Tools Mixed-Integer Linear Programming (MILP) Multi-Resource Scheduler."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import Any

from ortools.linear_solver import pywraplp

from app.core.logging import get_logger
from app.models.schemas import SchedulerDecisionMeta, SchedulerName, Task, Telemetry
from app.schedulers.base import BaseScheduler, BatchAssignmentResult, InFlightTracker
from app.schedulers.feedback import WorkerFeedbackSnapshot, WorkerFeedbackTracker

logger = get_logger("scheduler.ortools_milp")

SOLVER_CALL_COUNT: int = 0
FALLBACK_CALL_COUNT: int = 0
_COUNTER_LOCK = threading.Lock()

# Normalized objective weights (all resource terms scaled by /100.0 into ~[0, 1+])
_W_PEAK_CPU: float = 1.0
# Non-peak CPU uses the same 1.0 normalization as peak Z (scaled by 1/num_tasks per batch
# so multi-task batches never sacrifice Z), giving 1% base CPU equal weight to 1% peak CPU.
_W_BASE_CPU: float = 1.0
_W_PEAK_MEM: float = 0.05
_W_BASE_MEM: float = 0.005
_W_CPU_SLACK: float = 2.0  # Gentle 2x CPU slack avoids cap when possible without swamping balance
_W_MEM_SLACK: float = 20.0  # Keeps >=90% RAM breach more expensive than Z + base CPU diffs
_W_QUEUE_PER_TASK: float = 0.15  # Uncapped queue cost; > _W_CUMUL_CAP so queued backlog always dominates cumul
# Rule: 10% non-peak CPU gap (0.10) ~= 1 cumulative dispatch; _W_CUMUL_STEP=0.09 sits just under
# 0.10 and above the 4% idle-jitter soak bound (0.04 * (_W_PEAK_CPU + _W_BASE_CPU) + 0.002 = 0.082).
_W_CUMUL_STEP: float = 0.09
_W_CUMUL_CAP: float = 0.14  # Caps cumul equalization below >=14% non-peak CPU, >=9% peak CPU, and >=1 queue
_W_RR_ORDER: float = 0.001
# Normalized execution-slot occupancy weights: occupancy = (active + queue [+ unreflected]) / concurrency_limit
# equals 1.0 at 100% execution-slot saturation, matching 100% CPU utilization (_W_PEAK_CPU=1.0, _W_BASE_CPU=1.0).
_W_PEAK_OCC: float = 1.0
_W_BASE_OCC: float = 1.0
# Strong HTTP 503 shedding avoidance when queue_length >= queue_capacity - 1 or worker is backpressured:
# exceeds full [0, 2.0] CPU span plus soft CPU slack (~0.3 at 100%) so non-shedding workers win, while < _W_MEM_SLACK.
_W_SHED_PENALTY: float = 5.0
# Real-time EWMA slowness & cumulative busy-time balance terms (normalized & capped so real CPU/queue gaps win)
_W_SLOWNESS: float = 0.20
_W_SLOWNESS_CAP: float = 0.35
_SLOWNESS_RATIO_THRESHOLD: float = 1.25
_SLOWNESS_MIN_DIFF_MS: float = 25.0
_SLOWNESS_MIN_SAMPLES: int = 3
_W_BUSY_BALANCE: float = 0.12
_W_BUSY_CAP: float = _W_CUMUL_CAP  # Combined historical equalization never exceeds _W_CUMUL_CAP (0.14)


def _is_near_queue_capacity(
    eff_slots: int,
    eff_queue: int,
    conc_limit: int,
    queue_cap: int,
) -> bool:
    """Return True when a worker has <= 1 free queue slot and risks immediate 503 shedding."""
    if queue_cap >= 2:
        return eff_queue >= queue_cap - 1
    return eff_queue >= 1 or eff_slots >= conc_limit


def get_solver_call_count() -> int:
    """Return the cumulative number of times the OR-Tools MILP solver was executed."""
    with _COUNTER_LOCK:
        return SOLVER_CALL_COUNT


def reset_solver_call_count() -> None:
    """Reset the MILP solver call counter to 0."""
    global SOLVER_CALL_COUNT
    with _COUNTER_LOCK:
        SOLVER_CALL_COUNT = 0


def get_fallback_call_count() -> int:
    """Return the cumulative number of times MILP fell back to degraded greedy assignment."""
    with _COUNTER_LOCK:
        return FALLBACK_CALL_COUNT


def reset_fallback_call_count() -> None:
    """Reset the MILP degraded fallback call counter to 0."""
    global FALLBACK_CALL_COUNT
    with _COUNTER_LOCK:
        FALLBACK_CALL_COUNT = 0


class ORToolsMILPScheduler(BaseScheduler):
    """Adaptive multi-resource MILP scheduler minimizing peak worker CPU utilization.

    Formulation (normalized ~[0, 1+] objective):
      - Binary decision variables: X[i, j] in {0, 1} for task i, worker j.
      - Continuous minimax peak CPU / RAM % variables: Z >= 0, M >= 0.
      - Soft capacity slack variables: cpu_slack[j] >= 0, mem_slack[j] >= 0.
      - Constraints:
          1) Single assignment: sum_j X[i, j] == 1 for all i
          2) Soft CPU cap: projected_cpu_j - cpu_slack_j <= cpu_cap_pct (85.0)
          3) Soft RAM cap: projected_mem_pct_j - mem_slack_j <= mem_cap_pct (90.0)
          4) Peak CPU bound: projected_cpu_j <= Z for all j
          5) Peak RAM % bound: projected_mem_pct_j <= M for all j
      - Objective:
          Minimize normalized peak Z/M + soft slacks + secondary base load + uncapped queue
          pressure + bounded cumulative tie-break + round-robin tie-breaker.
      - Fallback when solver is unavailable:
          Greedily route each task using the same normalized weights, incrementing
          FALLBACK_CALL_COUNT and marking degraded=True.
    """

    def __init__(
        self,
        time_limit_ms: int = 50,
        cpu_cap_pct: float = 85.0,
        mem_cap_pct: float = 90.0,
        in_flight_tracker: InFlightTracker | None = None,
        feedback_tracker: WorkerFeedbackTracker | None = None,
    ) -> None:
        super().__init__(
            name=SchedulerName.ORTOOLS_MILP.value,
            in_flight_tracker=in_flight_tracker,
        )
        self.time_limit_ms = time_limit_ms
        self.cpu_cap_pct = cpu_cap_pct
        self.mem_cap_pct = mem_cap_pct
        self.feedback = feedback_tracker
        self._rr_tie_break: int = 0

    def _create_solver(self) -> pywraplp.Solver | None:
        solver = pywraplp.Solver.CreateSolver("CBC")
        if solver is None:
            solver = pywraplp.Solver.CreateSolver("SCIP")
        return solver

    def _degraded_fallback(
        self,
        batch: Sequence[Task],
        workers: Sequence[Telemetry],
        base_cpus: list[float],
        base_mems: list[float],
        total_mems: list[float],
        elapsed_ms: float,
        reason: str,
        record_in_flight: bool,
        tie_break_costs: list[float] | None = None,
        eff_slots: list[int] | None = None,
        eff_queues: list[int] | None = None,
        free_exec_slots: list[int] | None = None,
        conc_limits: list[int] | None = None,
        queue_caps: list[int] | None = None,
        backpressured: list[bool] | None = None,
    ) -> BatchAssignmentResult:
        """Greedy lowest-projected-load assignment when the OR-Tools solver is unavailable."""
        global FALLBACK_CALL_COUNT
        with _COUNTER_LOCK:
            FALLBACK_CALL_COUNT += 1

        proj_cpus = list(base_cpus)
        proj_mems = list(base_mems)
        assignments: dict[str, str] = {}
        tb_costs = tie_break_costs if tie_break_costs is not None else [0.0] * len(workers)
        bp_flags = backpressured if backpressured is not None else [False] * len(workers)

        capacity_aware = (
            eff_slots is not None
            and eff_queues is not None
            and free_exec_slots is not None
            and conc_limits is not None
            and queue_caps is not None
        )
        proj_slots = list(eff_slots) if eff_slots is not None else []
        added_slots = [0] * len(workers)

        base_scale = 1.0 / max(1, len(batch))
        for task in batch:
            best_j = 0
            best_score = float("inf")
            curr_occs = (
                [proj_slots[k] / float(conc_limits[k]) for k in range(len(workers))]
                if capacity_aware and conc_limits is not None
                else []
            )
            for j in range(len(workers)):
                candidate_cpu = proj_cpus[j] + task.cpu_demand_pct
                candidate_mem_pct = ((proj_mems[j] + task.mem_demand_mb) / total_mems[j]) * 100.0
                over_cpu = max(0.0, candidate_cpu - self.cpu_cap_pct)
                over_mem = max(0.0, candidate_mem_pct - self.mem_cap_pct)
                is_bp = bp_flags[j] if j < len(bp_flags) else False
                cap_term = 0.0
                if (
                    capacity_aware
                    and eff_queues is not None
                    and free_exec_slots is not None
                    and conc_limits is not None
                    and queue_caps is not None
                ):
                    cand_occ = (proj_slots[j] + 1) / float(conc_limits[j])
                    peak_occ = max(
                        [cand_occ] + [curr_occs[k] for k in range(len(workers)) if k != j]
                    )
                    proj_q = eff_queues[j] + max(0, added_slots[j] - free_exec_slots[j])
                    shed_pen = (
                        _W_SHED_PENALTY
                        if (
                            is_bp
                            or _is_near_queue_capacity(
                                proj_slots[j], proj_q, conc_limits[j], queue_caps[j]
                            )
                        )
                        else 0.0
                    )
                    cap_term = (
                        _W_PEAK_OCC * peak_occ
                        + (_W_BASE_OCC * base_scale) * curr_occs[j]
                        + shed_pen
                    )
                elif is_bp:
                    cap_term = _W_SHED_PENALTY
                score = (
                    _W_PEAK_CPU * (candidate_cpu / 100.0)
                    + (_W_BASE_CPU * base_scale) * (proj_cpus[j] / 100.0)
                    + _W_PEAK_MEM * (candidate_mem_pct / 100.0)
                    + _W_CPU_SLACK * (over_cpu / 100.0)
                    + _W_MEM_SLACK * (over_mem / 100.0)
                    + cap_term
                    + (tb_costs[j] if j < len(tb_costs) else 0.0)
                )
                if score < best_score:
                    best_score = score
                    best_j = j

            chosen_worker = workers[best_j]
            assignments[task.task_id] = chosen_worker.worker_id
            proj_cpus[best_j] += task.cpu_demand_pct
            proj_mems[best_j] += task.mem_demand_mb
            if capacity_aware:
                proj_slots[best_j] += 1
                added_slots[best_j] += 1
            if record_in_flight:
                self.in_flight.reserve(task, chosen_worker.worker_id)

        peak_cpu = min(100.0, max(proj_cpus) if proj_cpus else 0.0)
        peak_mem_pct = min(
            100.0,
            max((proj_mems[j] / total_mems[j]) * 100.0 for j in range(len(workers)))
            if workers
            else 0.0,
        )
        warning_msg = (
            f"MILP infeasible ({reason}); degraded fallback routed {len(batch)} task(s) "
            f"to lowest-projected-load worker(s) (peak CPU {peak_cpu:.1f}%)."
        )
        logger.warning(
            "milp_degraded_fallback",
            reason=reason,
            batch_size=len(batch),
            projected_peak_cpu=round(peak_cpu, 2),
        )
        return BatchAssignmentResult(
            assignments=assignments,
            meta=SchedulerDecisionMeta(
                scheduler=self.name,
                status="DEGRADED_FALLBACK",
                solver_latency_ms=round(elapsed_ms, 3),
                projected_peak_cpu=round(peak_cpu, 2),
                projected_peak_mem_pct=round(peak_mem_pct, 2),
                degraded=True,
                warning=warning_msg,
            ),
        )

    def assign(
        self,
        batch: Sequence[Task],
        workers: Sequence[Telemetry],
        record_in_flight: bool = True,
    ) -> BatchAssignmentResult:
        """Solve the MILP batch assignment problem within time_limit_ms."""
        start_ns = time.perf_counter_ns()
        now_mono = time.monotonic()

        if not workers:
            elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return BatchAssignmentResult(
                assignments={},
                meta=SchedulerDecisionMeta(
                    scheduler=self.name,
                    status="NO_WORKERS",
                    solver_latency_ms=round(elapsed_ms, 3),
                    projected_peak_cpu=0.0,
                    projected_peak_mem_pct=0.0,
                    degraded=True,
                    warning="No active workers available in cluster.",
                ),
            )

        from app.core.live_stats import live_dispatch_tracker

        num_tasks = len(batch)
        num_workers = len(workers)

        self._rr_tie_break = (self._rr_tie_break + 1) % max(1, num_workers)

        base_cpus: list[float] = []
        base_mems: list[float] = []
        total_mems: list[float] = []
        tie_break_costs: list[float] = []

        raw_conc_limits: list[int | None] = [getattr(w, "concurrency_limit", None) for w in workers]
        raw_queue_caps: list[int | None] = [getattr(w, "queue_capacity", None) for w in workers]
        capacity_aware = all(
            c is not None and int(c) >= 1 and q is not None and int(q) >= 0
            for c, q in zip(raw_conc_limits, raw_queue_caps, strict=True)
        )
        conc_limits = [int(c) for c in raw_conc_limits if c is not None] if capacity_aware else []
        queue_caps = [int(q) for q in raw_queue_caps if q is not None] if capacity_aware else []
        eff_slots_list: list[int] = []
        eff_queues_list: list[int] = []
        free_exec_slots_list: list[int] = []
        shed_penalties: list[float] = []
        backpressured_flags: list[bool] = []

        # Real-time closed-loop worker feedback (response counts, EWMA slowness, busy-time, 503 backpressure)
        batch_type_key = (
            "heavy"
            if any(
                str(t.task_type.value).lower()
                in ("heavy", "cpu_intensive", "memory_intensive", "balanced_compute")
                for t in batch
            )
            else "light"
        )
        fb_snaps: list[WorkerFeedbackSnapshot | None] = (
            [
                self.feedback.get_worker_signals(w.worker_id, batch_type_key, now_mono=now_mono)
                for w in workers
            ]
            if self.feedback is not None
            else [None] * num_workers
        )
        observed_ewmas = [
            s.ewma_exec_ms
            for s in fb_snaps
            if s is not None
            and s.ewma_exec_ms is not None
            and s.ewma_samples >= _SLOWNESS_MIN_SAMPLES
            and s.ewma_exec_ms >= 20.0
        ]
        min_ewma = min(observed_ewmas) if len(observed_ewmas) >= 2 else None
        observed_busies = [s.busy_ms if s is not None else 0.0 for s in fb_snaps]
        max_busy = max(observed_busies) if observed_busies else 0.0
        min_busy = min(observed_busies) if observed_busies else 0.0
        mean_busy = max(100.0, sum(observed_busies) / max(1, len(observed_busies)))

        cumul_counts = [live_dispatch_tracker.get_worker_cumulative(w.worker_id) for w in workers]
        min_cumul = min(cumul_counts) if cumul_counts else 0
        mean_batch_cpu = (
            sum(t.cpu_demand_pct for t in batch) / num_tasks if num_tasks > 0 else 15.0
        )
        mean_batch_mem = (
            sum(t.mem_demand_mb for t in batch) / num_tasks if num_tasks > 0 else 128.0
        )

        for j, w in enumerate(workers):
            # Compute unreflected CPU/RAM strictly against the psutil heartbeat (HTTP 200 lacks CPU/RAM)
            raw_hb_active = max(0, int(getattr(w, "active_task_count", 0) or 0))
            raw_hb_queue = max(0, int(getattr(w, "queue_length", 0) or 0))
            unreflected_cpu, unreflected_mem, unreflected_cnt = self.in_flight.get_unreflected_load(
                w.worker_id,
                active_task_count=raw_hb_active,
                queue_length=raw_hb_queue,
                default_cpu_pct=mean_batch_cpu,
                default_mem_mb=mean_batch_mem,
                now_mono=now_mono,
                heartbeat_timestamp=getattr(w, "timestamp", None),
            )

            active_cnt = raw_hb_active
            raw_queue = raw_hb_queue
            fb = fb_snaps[j]
            is_bp = bool(fb.is_backpressured) if fb is not None else False
            backpressured_flags.append(is_bp)

            # Fuse fresher worker-response active/queue counts ONLY for slot/queue occupancy
            if (
                fb is not None
                and fb.live_ts_mono is not None
                and fb.live_active is not None
                and fb.live_queue is not None
            ):
                hb_mono = self.in_flight.get_last_heartbeat_mono(w.worker_id)
                if hb_mono is None or fb.live_ts_mono > hb_mono:
                    active_cnt = fb.live_active
                    raw_queue = fb.live_queue
                    _, _, unreflected_cnt = self.in_flight.get_unreflected_load(
                        w.worker_id,
                        active_task_count=active_cnt,
                        queue_length=raw_queue,
                        default_cpu_pct=mean_batch_cpu,
                        default_mem_mb=mean_batch_mem,
                        now_mono=now_mono,
                        heartbeat_timestamp=getattr(w, "timestamp", None),
                        heartbeat_received_mono=fb.live_ts_mono,
                    )

            # Use real queue_length only; never conflate 0 queued with active_task_count
            queue_penalty = _W_QUEUE_PER_TASK * float(raw_queue)

            rel_cumul = max(0, cumul_counts[j] - min_cumul)
            cumul_penalty = min(_W_CUMUL_CAP, _W_CUMUL_STEP * float(rel_cumul))

            slowness_penalty = 0.0
            if (
                min_ewma is not None
                and fb is not None
                and fb.ewma_exec_ms is not None
                and fb.ewma_samples >= _SLOWNESS_MIN_SAMPLES
                and (fb.ewma_exec_ms - min_ewma) >= _SLOWNESS_MIN_DIFF_MS
                and fb.ewma_exec_ms > min_ewma * _SLOWNESS_RATIO_THRESHOLD
            ):
                slowness_penalty = min(
                    _W_SLOWNESS_CAP,
                    _W_SLOWNESS * ((fb.ewma_exec_ms / min_ewma) - 1.0),
                )

            # Combine cumulative dispatch count and observed busy-time balance strictly within
            # _W_CUMUL_CAP (0.14) so real CPU (>=10%) and queue (>=1) gaps always dominate.
            busy_penalty = (
                min(
                    _W_BUSY_CAP,
                    _W_BUSY_BALANCE * ((observed_busies[j] - min_busy) / mean_busy),
                )
                if max_busy > 10.0
                else 0.0
            )
            history_penalty = min(_W_CUMUL_CAP, max(cumul_penalty, busy_penalty))

            base_cpus.append(float(w.cpu_percent) + unreflected_cpu)
            base_mems.append(float(w.memory_used_mb) + unreflected_mem)
            total_mems.append(max(1.0, float(w.memory_total_mb)))

            if capacity_aware:
                pending_cnt = max(0, int(unreflected_cnt))
                conc_limit = conc_limits[j]
                q_cap = queue_caps[j]
                free_slots = max(0, conc_limit - active_cnt)
                eff_slots = active_cnt + raw_queue + pending_cnt
                eff_queue = raw_queue + max(0, pending_cnt - free_slots)
                eff_slots_list.append(eff_slots)
                eff_queues_list.append(eff_queue)
                free_exec_slots_list.append(free_slots)
                shed_penalties.append(
                    _W_SHED_PENALTY
                    if (
                        is_bp
                        or _is_near_queue_capacity(eff_slots, eff_queue, conc_limit, q_cap)
                    )
                    else 0.0
                )

            rr_order = (j - self._rr_tie_break) % num_workers
            tie_break_costs.append(
                queue_penalty
                + history_penalty
                + slowness_penalty
                + float(rr_order) * _W_RR_ORDER
            )

        if num_tasks == 0:
            elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            peak_cpu = min(100.0, max(base_cpus))
            peak_mem = min(
                100.0,
                max((base_mems[j] / total_mems[j]) * 100.0 for j in range(num_workers)),
            )
            return BatchAssignmentResult(
                assignments={},
                meta=SchedulerDecisionMeta(
                    scheduler=self.name,
                    status="OPTIMAL",
                    solver_latency_ms=round(elapsed_ms, 3),
                    projected_peak_cpu=round(peak_cpu, 2),
                    projected_peak_mem_pct=round(peak_mem, 2),
                    degraded=False,
                ),
            )

        solver = self._create_solver()
        if solver is None:
            elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return self._degraded_fallback(
                batch=batch,
                workers=workers,
                base_cpus=base_cpus,
                base_mems=base_mems,
                total_mems=total_mems,
                elapsed_ms=elapsed_ms,
                reason="SOLVER_UNAVAILABLE",
                record_in_flight=record_in_flight,
                tie_break_costs=tie_break_costs,
                eff_slots=eff_slots_list if capacity_aware else None,
                eff_queues=eff_queues_list if capacity_aware else None,
                free_exec_slots=free_exec_slots_list if capacity_aware else None,
                conc_limits=conc_limits if capacity_aware else None,
                queue_caps=queue_caps if capacity_aware else None,
                backpressured=backpressured_flags,
            )

        solver.SetTimeLimit(int(self.time_limit_ms))

        # Decision variables: X[i][j] in {0, 1}
        x_vars: list[list[Any]] = [
            [solver.IntVar(0, 1, f"x_{i}_{j}") for j in range(num_workers)]
            for i in range(num_tasks)
        ]

        # Continuous minimax variables Z (peak CPU %) and M (peak RAM %) - unbounded above for soft-slack feasibility
        inf = solver.infinity()
        z_var: Any = solver.NumVar(0.0, inf, "Z")
        m_var: Any = solver.NumVar(0.0, inf, "M")
        cpu_slack_vars: list[Any] = [solver.NumVar(0.0, inf, f"cpu_slack_{j}") for j in range(num_workers)]
        mem_slack_vars: list[Any] = [solver.NumVar(0.0, inf, f"mem_slack_{j}") for j in range(num_workers)]
        occ_peak_var: Any = solver.NumVar(0.0, inf, "O") if capacity_aware else None

        # Constraint 1: Each task i must be assigned to exactly 1 worker j
        for i in range(num_tasks):
            solver.Add(solver.Sum(x_vars[i]) == 1)

        # Constraints 2, 3, 4, 5 per worker j (soft cap slack keeps solver feasible above threshold)
        for j in range(num_workers):
            added_cpu_expr = solver.Sum([batch[i].cpu_demand_pct * x_vars[i][j] for i in range(num_tasks)])
            added_mem_expr = solver.Sum([batch[i].mem_demand_mb * x_vars[i][j] for i in range(num_tasks)])

            projected_cpu_expr = base_cpus[j] + added_cpu_expr
            projected_mem_pct_expr = (base_mems[j] + added_mem_expr) * (100.0 / total_mems[j])

            solver.Add(projected_cpu_expr - cpu_slack_vars[j] <= self.cpu_cap_pct)
            solver.Add(projected_mem_pct_expr - mem_slack_vars[j] <= self.mem_cap_pct)
            solver.Add(projected_cpu_expr <= z_var)
            solver.Add(projected_mem_pct_expr <= m_var)

            if capacity_aware and occ_peak_var is not None:
                added_tasks_j = solver.Sum([x_vars[i][j] for i in range(num_tasks)])
                projected_occ_expr = (eff_slots_list[j] + added_tasks_j) / float(conc_limits[j])
                solver.Add(projected_occ_expr <= occ_peak_var)

        # Normalized objective: peak Z/M + soft capacity slacks + per-assignment secondary load/queue/tie-break
        slack_expr = solver.Sum(
            [
                _W_CPU_SLACK * (cpu_slack_vars[j] / 100.0)
                + _W_MEM_SLACK * (mem_slack_vars[j] / 100.0)
                for j in range(num_workers)
            ]
        )
        base_scale = 1.0 / max(1, num_tasks)
        per_assign_costs = [
            (_W_BASE_CPU * base_scale) * (base_cpus[j] / 100.0)
            + (_W_BASE_MEM * base_scale) * (base_mems[j] / total_mems[j])
            + (
                (_W_BASE_OCC * base_scale) * (float(eff_slots_list[j]) / float(conc_limits[j]))
                + shed_penalties[j]
                if capacity_aware
                else (_W_SHED_PENALTY if backpressured_flags[j] else 0.0)
            )
            + tie_break_costs[j]
            for j in range(num_workers)
        ]
        per_assign_expr = solver.Sum(
            [
                per_assign_costs[j] * x_vars[i][j]
                for i in range(num_tasks)
                for j in range(num_workers)
            ]
        )
        objective_expr = (
            _W_PEAK_CPU * (z_var / 100.0)
            + _W_PEAK_MEM * (m_var / 100.0)
            + slack_expr
            + per_assign_expr
        )
        if capacity_aware and occ_peak_var is not None:
            objective_expr = objective_expr + _W_PEAK_OCC * occ_peak_var
        solver.Minimize(objective_expr)

        global SOLVER_CALL_COUNT
        with _COUNTER_LOCK:
            SOLVER_CALL_COUNT += 1

        status_code = solver.Solve()
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0

        if status_code not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
            return self._degraded_fallback(
                batch=batch,
                workers=workers,
                base_cpus=base_cpus,
                base_mems=base_mems,
                total_mems=total_mems,
                elapsed_ms=elapsed_ms,
                reason="CAPACITY_CAPS_EXCEEDED",
                record_in_flight=record_in_flight,
                tie_break_costs=tie_break_costs,
                eff_slots=eff_slots_list if capacity_aware else None,
                eff_queues=eff_queues_list if capacity_aware else None,
                free_exec_slots=free_exec_slots_list if capacity_aware else None,
                conc_limits=conc_limits if capacity_aware else None,
                queue_caps=queue_caps if capacity_aware else None,
                backpressured=backpressured_flags,
            )

        assignments: dict[str, str] = {}
        proj_cpus = list(base_cpus)
        proj_mems = list(base_mems)

        for i, task in enumerate(batch):
            assigned_j = 0
            for j in range(num_workers):
                if x_vars[i][j].solution_value() > 0.5:
                    assigned_j = j
                    break
            chosen_worker = workers[assigned_j]
            assignments[task.task_id] = chosen_worker.worker_id
            proj_cpus[assigned_j] += task.cpu_demand_pct
            proj_mems[assigned_j] += task.mem_demand_mb
            if record_in_flight:
                self.in_flight.reserve(task, chosen_worker.worker_id, now_mono)

        peak_cpu = min(100.0, max(proj_cpus))
        peak_mem_pct = min(
            100.0,
            max((proj_mems[j] / total_mems[j]) * 100.0 for j in range(num_workers)),
        )
        status_str = "OPTIMAL" if status_code == pywraplp.Solver.OPTIMAL else "FEASIBLE"

        return BatchAssignmentResult(
            assignments=assignments,
            meta=SchedulerDecisionMeta(
                scheduler=self.name,
                status=status_str,
                solver_latency_ms=round(elapsed_ms, 3),
                projected_peak_cpu=round(peak_cpu, 2),
                projected_peak_mem_pct=round(peak_mem_pct, 2),
                degraded=False,
                warning=None,
            ),
        )

