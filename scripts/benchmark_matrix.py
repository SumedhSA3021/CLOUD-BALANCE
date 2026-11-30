"""Unbiased Standalone Benchmark Matrix Runner for CloudBalance (Batch 5).

Executes ABBA counterbalanced benchmark comparisons (MILP -> RR -> RR -> MILP)
using synchronized Poisson streams configured from GET /test/status, with:
- Identical per-(client_id, seed) task sequences across paired MILP vs RR runs
- Drain wait until controller returns to 'idle' + configurable inter-run cooldown
- Neutral config-driven scenarios (including manual confirmation before VM config changes)
- Summary statistics (mean, SD, median, IQR, min, max, win/tie/loss) over ok-only metrics
- Environment-only admin token authentication (never a CLI flag, never printed/logged)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import hashlib
import io
import json
import math
import os
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (str(ROOT_DIR), str(BACKEND_DIR), str(SCRIPTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from app.core.config import ClientSettings
from load_client import build_deterministic_schedule, wait_for_armed_state

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - python-dotenv is a core dependency
    load_dotenv = None


# Fixed Phase 1 balance verdict metrics (all lower-is-better).
# Note: cpu_stddev_mean and cpu_imbalance_mean are strongly related, so the 7 fields
# are not 7 independent signals.
BALANCE_METRICS_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("cpu_stddev_mean", "CPU StdDev Mean (%)", True),
    ("cpu_peak_max", "CPU Peak Max (%)", True),
    ("cpu_imbalance_mean", "CPU Imbalance Mean (%)", True),
    ("busy_time_cv", "Worker Busy Time CV (ok only)", True),
    ("heavy_count_spread", "Heavy Task Spread (ok only)", True),
    ("task_count_spread", "Task Count Spread (ok only)", True),
    ("max_queue_ms", "Max Queue Wait (ok only, ms)", True),
)

# Informational speed & reliability metrics (NOT part of the balance verdict).
INFO_METRICS_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("avg_ms", "Avg Latency (ok only, ms)", True),
    ("p50_ms", "P50 Latency (ok only, ms)", True),
    ("p95_ms", "P95 Latency (ok only, ms)", True),
    ("goodput_rps", "Goodput (ok/s)", False),
    ("throughput_rps", "Throughput (req/s)", False),
    ("rejected_503_count", "503 Rejections (count)", True),
    ("rejection_rate_pct", "503 Rejection Rate (%)", True),
    ("failed", "Failed Requests (count)", True),
    ("other_failed_rate_pct", "Other Failed Rate (%)", True),
)

# Auxiliary per-worker and dispatch-time telemetry metrics retained for completeness.
AUX_METRICS_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("busy_time_stddev", "Worker Busy Time SD (ok only, ms)", True),
    ("cpu_spread_at_dispatch", "CPU Spread at Dispatch (%)", True),
    ("peak_cpu_at_dispatch", "Peak CPU at Dispatch (%)", True),
    ("peak_inflight", "Peak Worker In-Flight", True),
    ("inflight_spread", "In-Flight Spread at Dispatch", True),
    ("tasks_w1", "Worker-1 OK Tasks", True),
    ("tasks_w2", "Worker-2 OK Tasks", True),
    ("tasks_w3", "Worker-3 OK Tasks", True),
    ("heavy_w1", "Worker-1 OK Heavy Tasks", True),
    ("heavy_w2", "Worker-2 OK Heavy Tasks", True),
    ("heavy_w3", "Worker-3 OK Heavy Tasks", True),
)

# Combined metrics reported in summary_comparison.csv (no RR-favoring metric dropped).
METRICS_SPEC: tuple[tuple[str, str, bool], ...] = (
    BALANCE_METRICS_SPEC + INFO_METRICS_SPEC + AUX_METRICS_SPEC
)

BALANCE_REL_TIE_TOL: float = 0.02
BALANCE_ABS_EPS: float = 1e-6
BALANCE_MIN_VALID_PAIRS: int = 3


@dataclass(frozen=True)
class ScenarioStage:
    """Single worker-topology + workload configuration stage."""

    stage_id: str
    description: str
    duration_s: float
    lambda_per_client: float
    heavy_ratio: float
    clients: int
    expected_workers: int
    worker_setup_instructions: str


SCENARIOS: dict[str, tuple[ScenarioStage, ...]] = {
    "equal_workers": (
        ScenarioStage(
            stage_id="equal_3w_30s",
            description="3 equal workers at moderate steady Poisson load (30s)",
            duration_s=30.0,
            lambda_per_client=3.0,
            heavy_ratio=0.5,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Ensure 3 equal workers are active with identical default configuration "
                "(default WORKER_CONCURRENCY_LIMIT; identical CPU/memory profiles)."
            ),
        ),
    ),
    "equal_near_saturation": (
        ScenarioStage(
            stage_id="equal_3w_near_sat_30s",
            description="3 equal workers near saturation to exercise queuing and backpressure (30s)",
            duration_s=30.0,
            lambda_per_client=6.5,
            heavy_ratio=0.7,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Ensure 3 equal workers are active with identical configuration; workload pushes "
                "near saturation so queuing and 503 backpressure differences surface neutrally."
            ),
        ),
    ),
    "one_slow_worker": (
        ScenarioStage(
            stage_id="one_slow_worker_30s",
            description="Asymmetric cluster: one slow worker via WORKER_CONCURRENCY_LIMIT=1 ONLY (30s)",
            duration_s=30.0,
            lambda_per_client=4.0,
            heavy_ratio=0.6,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Configure ONE designated slow worker VM with WORKER_CONCURRENCY_LIMIT=1 ONLY "
                "(do NOT alter WORKER_TIME_SCALE — it does not affect light or heavy task speed). "
                "Keep the remaining 2 workers at default WORKER_CONCURRENCY_LIMIT and restart executor."
            ),
        ),
    ),
    "two_vs_three_workers": (
        ScenarioStage(
            stage_id="scale_2_workers_30s",
            description="Stage 1/2: 2 active workers baseline (30s)",
            duration_s=30.0,
            lambda_per_client=4.0,
            heavy_ratio=0.5,
            clients=3,
            expected_workers=2,
            worker_setup_instructions=(
                "Stop or isolate 1 worker so EXACTLY 2 workers are online and healthy in /ready."
            ),
        ),
        ScenarioStage(
            stage_id="scale_3_workers_30s",
            description="Stage 2/2: 3 active workers at identical offered load (30s)",
            duration_s=30.0,
            lambda_per_client=4.0,
            heavy_ratio=0.5,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Start all 3 workers cleanly so 3 healthy workers appear in /ready."
            ),
        ),
    ),
    "duration_30s_vs_120s": (
        ScenarioStage(
            stage_id="duration_30s",
            description="Stage 1/2: Short 30s horizon run",
            duration_s=30.0,
            lambda_per_client=4.0,
            heavy_ratio=0.5,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Ensure all 3 equal workers are healthy for the 30s horizon block."
            ),
        ),
        ScenarioStage(
            stage_id="duration_120s",
            description="Stage 2/2: Extended 120s horizon run",
            duration_s=120.0,
            lambda_per_client=4.0,
            heavy_ratio=0.5,
            clients=3,
            expected_workers=3,
            worker_setup_instructions=(
                "Keep all 3 workers unchanged for the 120s sustained horizon block."
            ),
        ),
    ),
}


def resolve_controller_and_token(controller_arg: str | None = None) -> tuple[str, str]:
    """Resolve controller URL and admin token from environment/settings (never CLI flag)."""
    env_path = ROOT_DIR / ".env"
    if load_dotenv is not None and env_path.is_file():
        load_dotenv(env_path, override=False)

    cfg = ClientSettings()
    controller_url = (
        controller_arg
        or os.environ.get("CB_BASE_URL")
        or os.environ.get("CONTROLLER_URL")
        or os.environ.get("CB_CONTROLLER_URL")
        or cfg.controller_url
    ).strip().rstrip("/")

    admin_token = (
        os.environ.get("CB_ADMIN_TOKEN")
        or os.environ.get("ADMIN_TOKEN")
        or cfg.admin_token
        or ""
    ).strip()
    if not admin_token:
        raise RuntimeError(
            "Missing admin token in environment (set ADMIN_TOKEN or CB_ADMIN_TOKEN)."
        )
    return controller_url, admin_token


def build_abba_plan(repeats: int, base_seed: int) -> list[tuple[int, int, str, int]]:
    """Build counterbalanced ABBA schedule: [(block_idx, pair_idx, mode, seed), ...].

    Each repeat block produces two matched seed pairs in M->R->R->M order:
    Pair (2*r):   MILP(s_a), round_robin(s_a)
    Pair (2*r+1): round_robin(s_b), MILP(s_b)
    """
    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    plan: list[tuple[int, int, str, int]] = []
    for block_idx in range(repeats):
        pair_a = block_idx * 2
        pair_b = pair_a + 1
        seed_a = base_seed + pair_a * 100
        seed_b = base_seed + pair_b * 100
        plan.append((block_idx, pair_a, "milp", seed_a))
        plan.append((block_idx, pair_a, "round_robin", seed_a))
        plan.append((block_idx, pair_b, "round_robin", seed_b))
        plan.append((block_idx, pair_b, "milp", seed_b))
    return plan


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


async def _retry_request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    *,
    json_body: dict[str, Any] | None = None,
    max_retries: int = 4,
    base_delay: float = 1.0,
    timeout: float = 15.0,
) -> httpx.Response:
    """Execute HTTP request with exponential backoff on network errors and 5xx responses."""
    last_exc: Exception | None = None
    last_resp: httpx.Response | None = None
    for attempt in range(max_retries):
        try:
            resp = await client.request(
                method,
                path,
                headers=headers or {},
                json=json_body,
                timeout=timeout,
            )
            if resp.status_code < 500 or attempt == max_retries - 1:
                return resp
            last_resp = resp
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            last_exc = exc
            if attempt == max_retries - 1:
                raise
        await asyncio.sleep(base_delay * (2**attempt))
    if last_resp is not None:
        return last_resp
    raise last_exc  # type: ignore[misc]


async def _retry_get(
    client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str] | None = None,
    *,
    max_retries: int = 4,
    base_delay: float = 1.0,
    timeout: float = 15.0,
) -> httpx.Response:
    """GET with exponential-backoff retry for transient errors (ReadTimeout, 5xx, etc.)."""
    return await _retry_request(
        client,
        "GET",
        path,
        headers=headers,
        max_retries=max_retries,
        base_delay=base_delay,
        timeout=timeout,
    )


async def _start_test_with_retry(
    client: httpx.AsyncClient,
    admin_headers: dict[str, str],
    start_payload: dict[str, Any],
    *,
    max_retries: int = 4,
    base_delay: float = 1.0,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """POST /admin/test/start with retry and armed-state check if POST response timed out."""
    last_exc: Exception | None = None
    last_status: int | None = None
    for attempt in range(max_retries):
        if attempt > 0:
            try:
                st_resp = await _retry_get(
                    client,
                    "/test/status",
                    {},
                    max_retries=2,
                    base_delay=base_delay,
                    timeout=min(timeout, 5.0),
                )
                if st_resp.status_code == 200:
                    st_data = st_resp.json()
                    if (
                        str(st_data.get("state", "")).lower() in ("armed", "running")
                        and str(st_data.get("mode", "")).lower() == str(start_payload["mode"]).lower()
                        and _safe_int(st_data.get("seed"), -999999) == _safe_int(start_payload["seed"])
                        and st_data.get("test_id")
                    ):
                        return st_data
            except (httpx.HTTPError, OSError, TimeoutError, ValueError):
                pass
        try:
            resp = await client.post(
                "/admin/test/start",
                headers=admin_headers,
                json=start_payload,
                timeout=timeout,
            )
            if resp.status_code == 200:
                return resp.json()
            last_status = resp.status_code
            if resp.status_code < 500 or attempt == max_retries - 1:
                raise RuntimeError(
                    f"/admin/test/start ({start_payload['mode']}) failed with HTTP {resp.status_code}"
                )
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            last_exc = exc
            if attempt == max_retries - 1:
                raise
        await asyncio.sleep(base_delay * (2**attempt))
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"/admin/test/start ({start_payload['mode']}) failed with HTTP {last_status}")


def _coerce_csv_run_row(row: dict[str, str]) -> dict[str, Any]:
    """Convert CSV string row back to typed run dict for resume aggregation."""
    int_cols = {
        "block_idx",
        "pair_idx",
        "order_pos",
        "seed",
        "clients",
        "solver_call_count",
        "requests",
        "ok_count",
        "rejected_503_count",
        "other_failed_count",
        "failed",
        "clients_seen",
        "client_sent_sum",
        "client_ok_sum",
        "client_failed_sum",
        "planned_light",
        "planned_heavy",
        "sent_light",
        "sent_heavy",
        "peak_inflight",
        "heavy_count_spread",
        "task_count_spread",
        "tasks_w1",
        "tasks_w2",
        "tasks_w3",
        "heavy_w1",
        "heavy_w2",
        "heavy_w3",
    }
    float_cols = {
        "duration_s",
        "lambda_per_client",
        "heavy_ratio",
        "rejection_rate_pct",
        "other_failed_rate_pct",
        "avg_ms",
        "p50_ms",
        "p95_ms",
        "max_ms",
        "max_queue_ms",
        "throughput_rps",
        "goodput_rps",
        "busy_time_stddev",
        "busy_time_cv",
        "cpu_stddev_mean",
        "cpu_peak_max",
        "cpu_imbalance_mean",
        "cpu_spread_at_dispatch",
        "peak_cpu_at_dispatch",
        "inflight_spread",
    }
    parsed: dict[str, Any] = {}
    for k, v in row.items():
        if k in int_cols:
            parsed[k] = _safe_int(v)
        elif k in float_cols:
            parsed[k] = _safe_float(v)
        elif k == "sequence_matched_pair":
            parsed[k] = str(v).strip().lower() == "true"
        else:
            parsed[k] = v
    return parsed


def load_existing_run_records(output_dir: Path) -> dict[tuple[str, str, int, int, str], dict[str, Any]]:
    """Load saved runs keyed by (scenario, stage_id, block_idx, pair_idx, mode) from output_dir."""
    records: dict[tuple[str, str, int, int, str], dict[str, Any]] = {}
    csv_path = output_dir / "per_run_results.csv"
    if csv_path.is_file():
        with open(csv_path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                rec = _coerce_csv_run_row(row)
                key = (
                    str(rec.get("scenario", "")),
                    str(rec.get("stage_id", "")),
                    _safe_int(rec.get("block_idx"), -1),
                    _safe_int(rec.get("pair_idx"), -1),
                    str(rec.get("mode", "")),
                )
                records[key] = rec

    json_path = output_dir / "matrix_results.json"
    if json_path.is_file():
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            for rec in payload.get("runs", []):
                if not isinstance(rec, dict):
                    continue
                key = (
                    str(rec.get("scenario", "")),
                    str(rec.get("stage_id", "")),
                    _safe_int(rec.get("block_idx"), -1),
                    _safe_int(rec.get("pair_idx"), -1),
                    str(rec.get("mode", "")),
                )
                records[key] = rec
        except (OSError, ValueError):
            pass
    return records


def load_completed_runs(output_dir: Path) -> set[tuple[str, str, int, int, str]]:
    """Load already-saved (scenario, stage_id, block_idx, pair_idx, mode) keys from output_dir."""
    return set(load_existing_run_records(output_dir).keys())


def build_fixed_count_schedule(
    task_count: int,
    lambda_rate: float,
    heavy_ratio: float,
    seed: int,
    laptop_no: int,
) -> list[tuple[float, str]]:
    """Build exact N-task deterministic Poisson schedule matching build_deterministic_schedule RNG."""
    if task_count < 1:
        raise ValueError("task_count must be >= 1")
    rng = np.random.default_rng(seed + laptop_no)
    schedule: list[tuple[float, str]] = []
    curr_time = 0.0
    mean_gap = 1.0 / max(0.001, lambda_rate)
    for _ in range(task_count):
        curr_time += float(rng.exponential(scale=mean_gap))
        task_type = "heavy" if float(rng.random()) < heavy_ratio else "light"
        schedule.append((curr_time, task_type))
    return schedule


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction (Lentz) for regularized incomplete beta function I_x(a, b)."""
    fpmin = 1e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def _regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) in [0, 1]."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_critical_95(df: int) -> float:
    """Exact two-sided 95% Student-t critical value t_{0.975, df} using stdlib math."""
    if df < 1:
        raise ValueError("Degrees of freedom df must be >= 1")
    lo, hi = 1.9, 13.0
    half_df = df / 2.0
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        x = df / (df + mid * mid)
        two_tail_p = _regularized_incomplete_beta(half_df, 0.5, x)
        if two_tail_p > 0.05:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 6)


def compute_mean_ci95(values: list[float]) -> tuple[float, float, float, float]:
    """Return (mean, sd, ci95_low, ci95_high) using Student-t 95% CI."""
    if not values:
        return 0.0, 0.0, 0.0, 0.0
    mean_v = float(statistics.mean(values))
    if len(values) < 2:
        r_m = round(mean_v, 4)
        return r_m, 0.0, r_m, r_m
    sd_v = float(statistics.stdev(values))
    se = sd_v / math.sqrt(len(values))
    margin = t_critical_95(len(values) - 1) * se
    return (
        round(mean_v, 4),
        round(sd_v, 4),
        round(mean_v - margin, 4),
        round(mean_v + margin, 4),
    )


def compute_metric_stats(values: list[float]) -> dict[str, float]:
    """Compute mean, sample SD, median, IQR, min, and max for a metric series."""
    if not values:
        return {"mean": 0.0, "sd": 0.0, "median": 0.0, "iqr": 0.0, "min": 0.0, "max": 0.0}
    arr = np.asarray(values, dtype=float)
    q25, q75 = np.percentile(arr, [25.0, 75.0])
    return {
        "mean": round(float(statistics.mean(values)), 4),
        "sd": round(float(statistics.stdev(values)) if len(values) >= 2 else 0.0, 4),
        "median": round(float(statistics.median(values)), 4),
        "iqr": round(float(q75 - q25), 4),
        "min": round(float(min(values)), 4),
        "max": round(float(max(values)), 4),
    }


def summarize_stage_runs(run_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate MILP vs Round Robin distributions and paired win/tie/loss counts."""
    milp_runs = [r for r in run_records if r["mode"] == "milp"]
    rr_runs = [r for r in run_records if r["mode"] == "round_robin"]

    by_pair: dict[int, dict[str, dict[str, Any]]] = {}
    for rec in run_records:
        by_pair.setdefault(int(rec["pair_idx"]), {})[rec["mode"]] = rec

    balance_keys = {k for k, _l, _d in BALANCE_METRICS_SPEC}
    info_keys = {k for k, _l, _d in INFO_METRICS_SPEC}
    summary_rows: list[dict[str, Any]] = []
    eps = 1e-9
    for metric_key, label, lower_is_better in METRICS_SPEC:
        m_vals = [_safe_float(r.get(metric_key)) for r in milp_runs]
        r_vals = [_safe_float(r.get(metric_key)) for r in rr_runs]
        m_stats = compute_metric_stats(m_vals)
        r_stats = compute_metric_stats(r_vals)
        category = (
            "balance_verdict"
            if metric_key in balance_keys
            else "informational"
            if metric_key in info_keys
            else "auxiliary"
        )

        wins = 0
        ties = 0
        losses = 0
        for pair in by_pair.values():
            if "milp" not in pair or "round_robin" not in pair:
                continue
            mv = _safe_float(pair["milp"].get(metric_key))
            rv = _safe_float(pair["round_robin"].get(metric_key))
            if abs(mv - rv) <= eps:
                ties += 1
            elif (mv < rv) if lower_is_better else (mv > rv):
                wins += 1
            else:
                losses += 1

        summary_rows.append(
            {
                "category": category,
                "metric": metric_key,
                "label": label,
                "direction": "lower_is_better" if lower_is_better else "higher_is_better",
                "milp_mean": m_stats["mean"],
                "milp_sd": m_stats["sd"],
                "milp_median": m_stats["median"],
                "milp_iqr": m_stats["iqr"],
                "milp_min": m_stats["min"],
                "milp_max": m_stats["max"],
                "rr_mean": r_stats["mean"],
                "rr_sd": r_stats["sd"],
                "rr_median": r_stats["median"],
                "rr_iqr": r_stats["iqr"],
                "rr_min": r_stats["min"],
                "rr_max": r_stats["max"],
                "milp_wins": wins,
                "ties": ties,
                "milp_losses": losses,
            }
        )
    return summary_rows


def extract_run_metrics(summary_row: dict[str, Any]) -> dict[str, Any]:
    """Extract summary metrics (tolerating legacy 18/25-col CSVs missing Phase 1 columns)."""
    requests = _safe_int(summary_row.get("requests"))
    ok_count = _safe_int(summary_row.get("ok_count"))
    rejected_503_count = _safe_int(summary_row.get("rejected_503_count"))
    other_failed_count = _safe_int(summary_row.get("other_failed_count"))
    other_failed_rate_pct = (
        round((other_failed_count / requests) * 100.0, 2) if requests > 0 else 0.0
    )
    return {
        "requests": requests,
        "failed": _safe_int(summary_row.get("failed")),
        "ok_count": ok_count,
        "rejected_503_count": rejected_503_count,
        "other_failed_count": other_failed_count,
        "rejection_rate_pct": round(_safe_float(summary_row.get("rejection_rate_pct")), 2),
        "other_failed_rate_pct": other_failed_rate_pct,
        "avg_ms": round(_safe_float(summary_row.get("avg_ms")), 2),
        "p50_ms": round(_safe_float(summary_row.get("p50_ms")), 2),
        "p95_ms": round(_safe_float(summary_row.get("p95_ms")), 2),
        "max_ms": round(_safe_float(summary_row.get("max_ms")), 2),
        "max_queue_ms": round(_safe_float(summary_row.get("max_queue_ms")), 2),
        "throughput_rps": round(_safe_float(summary_row.get("throughput_rps")), 2),
        "goodput_rps": round(_safe_float(summary_row.get("goodput_rps")), 2),
        "busy_time_stddev": round(_safe_float(summary_row.get("busy_time_stddev")), 2),
        "clients_seen": _safe_int(summary_row.get("clients_seen")),
        "cpu_stddev_mean": round(_safe_float(summary_row.get("cpu_stddev_mean")), 4),
        "cpu_peak_max": round(_safe_float(summary_row.get("cpu_peak_max")), 2),
        "cpu_imbalance_mean": round(_safe_float(summary_row.get("cpu_imbalance_mean")), 4),
        "busy_time_cv": round(_safe_float(summary_row.get("busy_time_cv")), 4),
        "heavy_count_spread": _safe_int(summary_row.get("heavy_count_spread")),
        "task_count_spread": _safe_int(summary_row.get("task_count_spread")),
        "tasks_w1": _safe_int(summary_row.get("tasks_w1")),
        "tasks_w2": _safe_int(summary_row.get("tasks_w2")),
        "tasks_w3": _safe_int(summary_row.get("tasks_w3")),
        "heavy_w1": _safe_int(summary_row.get("heavy_w1")),
        "heavy_w2": _safe_int(summary_row.get("heavy_w2")),
        "heavy_w3": _safe_int(summary_row.get("heavy_w3")),
    }


def load_summary_csv(csv_path: Path) -> list[dict[str, Any]]:
    """Load test_summary.csv safely even when older files lack Phase 1 trailing columns."""
    if not csv_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with open(csv_path, encoding="utf-8") as f:
        for raw in csv.DictReader(f):
            rows.append(
                {
                    "test_id": str(raw.get("test_id", "")),
                    "mode": str(raw.get("mode", "")),
                    "seed": _safe_int(raw.get("seed")),
                    "duration_s": _safe_float(raw.get("duration_s")),
                    "lambda_per_client": _safe_float(raw.get("lambda_per_client")),
                    "heavy_ratio": _safe_float(raw.get("heavy_ratio")),
                    **extract_run_metrics(raw),
                }
            )
    return rows


def extract_log_metrics(log_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute per-test dispatch and balance metrics from test_log.csv rows."""
    workers = sorted(
        {
            w
            for row in log_rows
            if (w := str(row.get("assigned_worker", "")).strip())
        }
    )
    if not workers:
        return {
            "busy_time_cv": 0.0,
            "cpu_spread_at_dispatch": 0.0,
            "peak_cpu_at_dispatch": 0.0,
            "peak_inflight": 0,
            "inflight_spread": 0.0,
            "heavy_count_spread": 0,
        }

    ok_exec_by_worker: dict[str, float] = {w: 0.0 for w in workers}
    ok_heavy_by_worker: dict[str, int] = {w: 0 for w in workers}
    cpu_by_worker: dict[str, list[float]] = {w: [] for w in workers}
    inflight_by_worker: dict[str, list[int]] = {w: [] for w in workers}
    all_cpus: list[float] = []
    all_inflights: list[int] = []

    for row in log_rows:
        w = str(row.get("assigned_worker", "")).strip()
        if w not in ok_exec_by_worker:
            continue
        status = str(row.get("status", "")).strip().lower()
        task_type = str(row.get("task_type", "")).strip().lower()

        if status == "ok":
            ok_exec_by_worker[w] += _safe_float(row.get("exec_ms"))
            if task_type in ("heavy", "hash", "hashing"):
                ok_heavy_by_worker[w] += 1

        raw_cpu = row.get("worker_cpu_pct_at_dispatch")
        if raw_cpu not in (None, ""):
            cpu_val = _safe_float(raw_cpu)
            cpu_by_worker[w].append(cpu_val)
            all_cpus.append(cpu_val)

        raw_inf = row.get("worker_inflight_at_dispatch")
        if raw_inf not in (None, ""):
            inf_val = _safe_int(raw_inf)
            inflight_by_worker[w].append(inf_val)
            all_inflights.append(inf_val)

    busy_sums = list(ok_exec_by_worker.values())
    mean_busy = statistics.mean(busy_sums) if busy_sums else 0.0
    busy_time_cv = (
        round(statistics.pstdev(busy_sums) / mean_busy, 4)
        if len(busy_sums) >= 2 and mean_busy > 0.0
        else 0.0
    )

    cpu_means = [statistics.mean(vals) for vals in cpu_by_worker.values() if vals]
    cpu_spread = round(max(cpu_means) - min(cpu_means), 2) if len(cpu_means) >= 2 else 0.0
    peak_cpu = round(max(all_cpus), 2) if all_cpus else 0.0

    inf_means = [statistics.mean(vals) for vals in inflight_by_worker.values() if vals]
    inf_spread = round(max(inf_means) - min(inf_means), 4) if len(inf_means) >= 2 else 0.0
    peak_inf = max(all_inflights) if all_inflights else 0

    heavy_counts = list(ok_heavy_by_worker.values())
    heavy_spread = (max(heavy_counts) - min(heavy_counts)) if len(heavy_counts) >= 2 else 0

    return {
        "busy_time_cv": busy_time_cv,
        "cpu_spread_at_dispatch": cpu_spread,
        "peak_cpu_at_dispatch": peak_cpu,
        "peak_inflight": peak_inf,
        "inflight_spread": inf_spread,
        "heavy_count_spread": heavy_spread,
    }


def sequences_hash(per_client_seq: dict[str, list[str]]) -> str:
    """Deterministic SHA-256 over canonical sorted {client_id: [task_type, ...]} sequence."""
    encoded = json.dumps(per_client_seq, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _wait_for_controller_state(
    client: httpx.AsyncClient,
    target_states: tuple[str, ...],
    timeout_s: float,
    poll_interval: float = 0.15,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        with contextlib.suppress(httpx.HTTPError, OSError, TimeoutError, ValueError):
            resp = await client.get("/test/status", timeout=5.0)
            if resp.status_code == 200:
                last = resp.json()
                if str(last.get("state", "")).lower() in target_states:
                    return last
        await asyncio.sleep(poll_interval)
    raise TimeoutError(
        f"Controller did not reach {target_states} within {timeout_s:.1f}s (last={last.get('state')})"
    )


async def _run_synced_stream(
    client: httpx.AsyncClient,
    base_url: str,
    laptop_no: int,
    client_id: str,
    deadline_margin_s: float,
    tasks_per_client: int | None = None,
    drain_timeout_s: float = 30.0,
) -> tuple[str, list[str], dict[str, int]]:
    """Synchronize on /test/status, build schedule from test params, and dispatch tasks."""
    test_info = await wait_for_armed_state(client, base_url, client_id, poll_interval=0.1)
    test_id = str(test_info.get("test_id") or "")
    duration_s = float(test_info.get("duration_s") or 30.0)
    lambda_rate = float(test_info.get("lambda_per_client") or 3.0)
    heavy_ratio = float(test_info.get("heavy_ratio") or 0.5)
    seed = int(test_info.get("seed") or 42)
    start_at = float(test_info.get("start_at") or time.time())
    server_time = test_info.get("server_time")
    now = time.time()
    server_offset = float(server_time) - now if isinstance(server_time, (int, float)) else 0.0

    # Keep a tiny safety margin inside duration_s so time-boxed streams finish before draining.
    cutoff_s = max(0.05, duration_s - deadline_margin_s)
    if tasks_per_client is not None:
        schedule = build_fixed_count_schedule(
            task_count=tasks_per_client,
            lambda_rate=lambda_rate,
            heavy_ratio=heavy_ratio,
            seed=seed,
            laptop_no=laptop_no,
        )
    else:
        schedule = build_deterministic_schedule(
            duration_s=cutoff_s,
            lambda_rate=lambda_rate,
            heavy_ratio=heavy_ratio,
            seed=seed,
            laptop_no=laptop_no,
        )

    delay_to_start = start_at - (time.time() + server_offset)
    if delay_to_start > 0:
        await asyncio.sleep(delay_to_start)

    start_mono = time.monotonic()
    sent_types: list[str] = []
    planned_light = sum(1 for _off, tt in schedule if tt != "heavy")
    planned_heavy = sum(1 for _off, tt in schedule if tt == "heavy")
    counts = {
        "sent": 0,
        "ok": 0,
        "failed": 0,
        "planned_light": planned_light,
        "planned_heavy": planned_heavy,
        "sent_light": 0,
        "sent_heavy": 0,
    }
    in_flight: list[asyncio.Task[None]] = []
    stop_event = asyncio.Event()
    use_clock_fence = tasks_per_client is None
    task_post_timeout = max(25.0, drain_timeout_s)

    async def _watch() -> None:
        allowed_states = ("armed", "running")
        while not stop_event.is_set():
            await asyncio.sleep(0.2)
            with contextlib.suppress(httpx.HTTPError, OSError, TimeoutError, ValueError):
                st = await client.get("/test/status", timeout=4.0)
                if st.status_code == 200:
                    d = st.json()
                    if d.get("test_id") != test_id or str(d.get("state", "")).lower() not in allowed_states:
                        stop_event.set()
                        return

    async def _dispatch(ttype: str) -> None:
        payload = {
            "client_id": client_id,
            "task_type": ttype,
            "sent_at": time.time() + server_offset,
            "size": 150000 if ttype == "heavy" else 4,
            "client_rate": lambda_rate,
            "client_task_type": ttype,
        }
        try:
            resp = await client.post("/tasks", json=payload, timeout=task_post_timeout)
            if resp.status_code == 200:
                counts["ok"] += 1
            else:
                counts["failed"] += 1
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            counts["failed"] += 1

    watcher = asyncio.create_task(_watch())
    try:
        for offset, task_type in schedule:
            if stop_event.is_set():
                break
            if use_clock_fence and (time.monotonic() - start_mono) >= duration_s:
                break
            wait_s = (start_mono + offset) - time.monotonic()
            if wait_s > 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                    break
                except TimeoutError:
                    pass
            if stop_event.is_set():
                break
            if use_clock_fence and (time.monotonic() - start_mono) >= duration_s:
                break
            sent_types.append(task_type)
            counts["sent"] += 1
            if task_type == "heavy":
                counts["sent_heavy"] += 1
            else:
                counts["sent_light"] += 1
            in_flight.append(asyncio.create_task(_dispatch(task_type)))
    finally:
        stop_event.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    if in_flight:
        _done, pending = await asyncio.wait(in_flight, timeout=max(20.0, drain_timeout_s))
        for p in pending:
            p.cancel()
            counts["failed"] += 1

    return client_id, sent_types, counts


async def run_single_benchmark_run(
    client: httpx.AsyncClient,
    base_url: str,
    admin_headers: dict[str, str],
    scenario_name: str,
    stage: ScenarioStage,
    block_idx: int,
    pair_idx: int,
    order_pos: int,
    mode: str,
    seed: int,
    drain_timeout_s: float,
    tasks_per_client: int | None = None,
    http_retry_base_delay: float = 1.0,
) -> dict[str, Any]:
    """Start one controller benchmark run, drive synchronized streams, drain, and fetch metrics."""
    await _wait_for_controller_state(client, ("idle",), timeout_s=drain_timeout_s)

    reset_resp = await _retry_request(
        client,
        "POST",
        "/api/v1/control/solver-metrics/reset",
        headers=admin_headers,
        base_delay=http_retry_base_delay,
        timeout=15.0,
    )
    if reset_resp.status_code != 200:
        raise RuntimeError(f"solver-metrics/reset failed with HTTP {reset_resp.status_code}")

    controller_duration_s = stage.duration_s
    if tasks_per_client is not None:
        client_schedules = [
            build_fixed_count_schedule(
                task_count=tasks_per_client,
                lambda_rate=stage.lambda_per_client,
                heavy_ratio=stage.heavy_ratio,
                seed=seed,
                laptop_no=idx,
            )
            for idx in range(1, stage.clients + 1)
        ]
        max_offset = max((sched[-1][0] for sched in client_schedules if sched), default=0.0)
        if max_offset + 2.5 > 120.0:
            print(
                f"  [WARN] Fixed-count schedule span ({max_offset:.1f}s) exceeds controller "
                f"max duration 120.0s; capping controller duration at 120.0s."
            )
        controller_duration_s = min(120.0, max(stage.duration_s, round(max_offset + 2.5, 2)))

    start_payload = {
        "mode": mode,
        "duration_s": controller_duration_s,
        "lambda_per_client": stage.lambda_per_client,
        "heavy_ratio": stage.heavy_ratio,
        "seed": seed,
        "load_source": "external",
    }
    started = await _start_test_with_retry(
        client,
        admin_headers,
        start_payload,
        base_delay=http_retry_base_delay,
        timeout=15.0,
    )
    test_id = str(started["test_id"])
    deadline_margin = min(0.15, controller_duration_s * 0.05)

    stream_tasks = [
        _run_synced_stream(
            client=client,
            base_url=base_url,
            laptop_no=idx,
            client_id=f"client-{idx}",
            deadline_margin_s=deadline_margin,
            tasks_per_client=tasks_per_client,
            drain_timeout_s=drain_timeout_s,
        )
        for idx in range(1, stage.clients + 1)
    ]
    stream_results = await asyncio.gather(*stream_tasks)

    # Drain wait until controller completes draining -> idle and flushes summary CSV.
    await _wait_for_controller_state(
        client,
        ("idle",),
        timeout_s=max(drain_timeout_s, controller_duration_s + 20.0),
    )

    solver_resp = await _retry_get(
        client,
        "/api/v1/control/solver-metrics",
        admin_headers,
        max_retries=4,
        base_delay=http_retry_base_delay,
        timeout=15.0,
    )
    if solver_resp.status_code != 200:
        raise RuntimeError(f"solver-metrics failed with HTTP {solver_resp.status_code}")
    solver_calls = int(solver_resp.json().get("solver_call_count", 0))

    sum_resp = await _retry_get(
        client,
        "/admin/stats/summary",
        admin_headers,
        max_retries=4,
        base_delay=http_retry_base_delay,
        timeout=15.0,
    )
    if sum_resp.status_code != 200:
        raise RuntimeError(f"/admin/stats/summary failed with HTTP {sum_resp.status_code}")
    sum_rows = [r for r in sum_resp.json() if r.get("test_id") == test_id]
    if not sum_rows:
        raise RuntimeError(f"Summary row missing for completed test_id={test_id}")
    raw_summary = sum_rows[-1]
    metrics = extract_run_metrics(raw_summary)

    log_resp = await _retry_get(
        client,
        "/admin/stats/download?file=log&exclude_none=true",
        admin_headers,
        max_retries=4,
        base_delay=http_retry_base_delay,
        timeout=20.0,
    )
    if log_resp.status_code != 200:
        raise RuntimeError(f"/admin/stats/download?file=log failed with HTTP {log_resp.status_code}")
    test_log_rows = [
        row for row in csv.DictReader(io.StringIO(log_resp.text)) if row.get("test_id") == test_id
    ]
    log_metrics = extract_log_metrics(test_log_rows)

    merged_metrics = dict(log_metrics)
    for k, v in metrics.items():
        # Prefer authoritative test_summary.csv values when present; fall back to log_metrics
        # when talking to an older pre-Phase-1 controller without trailing summary columns.
        if k in ("busy_time_cv", "heavy_count_spread"):
            if raw_summary.get(k) not in (None, ""):
                merged_metrics[k] = v
        else:
            merged_metrics[k] = v

    per_client_seq = {cid: seq for cid, seq, _cnt in stream_results}
    total_sent = sum(cnt["sent"] for _c, _s, cnt in stream_results)
    total_ok = sum(cnt["ok"] for _c, _s, cnt in stream_results)
    total_failed = sum(cnt["failed"] for _c, _s, cnt in stream_results)
    planned_light = sum(cnt.get("planned_light", 0) for _c, _s, cnt in stream_results)
    planned_heavy = sum(cnt.get("planned_heavy", 0) for _c, _s, cnt in stream_results)
    sent_light = sum(cnt.get("sent_light", 0) for _c, _s, cnt in stream_results)
    sent_heavy = sum(cnt.get("sent_heavy", 0) for _c, _s, cnt in stream_results)

    return {
        "scenario": scenario_name,
        "stage_id": stage.stage_id,
        "block_idx": block_idx,
        "pair_idx": pair_idx,
        "order_pos": order_pos,
        "mode": mode,
        "seed": seed,
        "test_id": test_id,
        "duration_s": controller_duration_s,
        "lambda_per_client": stage.lambda_per_client,
        "heavy_ratio": stage.heavy_ratio,
        "clients": stage.clients,
        "tasks_per_client": tasks_per_client,
        "solver_call_count": solver_calls,
        "client_sent_sum": total_sent,
        "client_ok_sum": total_ok,
        "client_failed_sum": total_failed,
        "planned_light": planned_light,
        "planned_heavy": planned_heavy,
        "sent_light": sent_light,
        "sent_heavy": sent_heavy,
        "sequence_sha256": sequences_hash(per_client_seq),
        "per_client_sequences": per_client_seq,
        **merged_metrics,
    }


def _sequences_match(m_rec: dict[str, Any], r_rec: dict[str, Any]) -> bool:
    if _safe_int(m_rec.get("seed"), -1) != _safe_int(r_rec.get("seed"), -2):
        return False
    if "per_client_sequences" in m_rec and "per_client_sequences" in r_rec:
        return bool(m_rec["per_client_sequences"] == r_rec["per_client_sequences"])
    m_sha = str(m_rec.get("sequence_sha256", "")).strip()
    r_sha = str(r_rec.get("sequence_sha256", "")).strip()
    return bool(m_sha) and m_sha == r_sha


def verify_paired_sequences(run_records: list[dict[str, Any]]) -> dict[int, bool]:
    """Verify every (MILP, RR) pair with same seed and client_ids sent the exact same sequence."""
    pairs: dict[int, dict[str, dict[str, Any]]] = {}
    for rec in run_records:
        pairs.setdefault(int(rec["pair_idx"]), {})[rec["mode"]] = rec

    parity_map: dict[int, bool] = {}
    for pair_idx, modes in sorted(pairs.items()):
        if "milp" in modes and "round_robin" in modes:
            same = _sequences_match(modes["milp"], modes["round_robin"])
            parity_map[pair_idx] = same
            modes["milp"]["sequence_matched_pair"] = same
            modes["round_robin"]["sequence_matched_pair"] = same
        else:
            parity_map[pair_idx] = False
    return parity_map


def summarize_pair_requests(run_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare MILP vs RR request/sent counts per pair and flag any mismatch > 0."""
    pairs: dict[int, dict[str, dict[str, Any]]] = {}
    for rec in run_records:
        pairs.setdefault(_safe_int(rec.get("pair_idx")), {})[str(rec.get("mode", ""))] = rec

    checks: list[dict[str, Any]] = []
    for pair_idx, modes in sorted(pairs.items()):
        if "milp" not in modes or "round_robin" not in modes:
            continue
        m = modes["milp"]
        r = modes["round_robin"]
        m_req = _safe_int(m.get("requests"))
        r_req = _safe_int(r.get("requests"))
        m_sent = _safe_int(m.get("client_sent_sum"))
        r_sent = _safe_int(r.get("client_sent_sum"))
        req_diff = abs(m_req - r_req)
        sent_diff = abs(m_sent - r_sent)
        seq_match = _sequences_match(m, r)
        checks.append(
            {
                "pair_idx": pair_idx,
                "seed": _safe_int(m.get("seed")),
                "milp_requests": m_req,
                "rr_requests": r_req,
                "requests_diff": req_diff,
                "milp_sent": m_sent,
                "rr_sent": r_sent,
                "sent_diff": sent_diff,
                "sequences_match": seq_match,
                "mismatch": (req_diff > 0) or (sent_diff > 0) or (not seq_match),
            }
        )
    return checks


def _print_pair_request_summary(pair_checks: list[dict[str, Any]]) -> None:
    """Print per-pair request comparison and flag any mismatch > 0."""
    if not pair_checks:
        return
    print("\n--- Per-Pair Request Parity ---")
    for chk in pair_checks:
        print(
            f"  pair={chk['pair_idx']} seed={chk['seed']} | "
            f"requests: milp={chk['milp_requests']} rr={chk['rr_requests']} diff={chk['requests_diff']} | "
            f"sent: milp={chk['milp_sent']} rr={chk['rr_sent']} diff={chk['sent_diff']} | "
            f"seq_match={chk['sequences_match']}"
        )
        if chk["mismatch"]:
            print(
                f"  [MISMATCH] pair={chk['pair_idx']} seed={chk['seed']}: "
                f"requests_diff={chk['requests_diff']}, sent_diff={chk['sent_diff']}, "
                f"seq_match={chk['sequences_match']} (mismatch > 0)"
            )


def evaluate_pair_validity(
    milp_rec: dict[str, Any],
    rr_rec: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Per-pair validity gate: planned/sent light+heavy counts and clients_seen must match."""
    reasons: list[str] = []

    m_pl = _safe_int(milp_rec.get("planned_light"))
    r_pl = _safe_int(rr_rec.get("planned_light"))
    m_ph = _safe_int(milp_rec.get("planned_heavy"))
    r_ph = _safe_int(rr_rec.get("planned_heavy"))
    m_sl = _safe_int(milp_rec.get("sent_light"))
    r_sl = _safe_int(rr_rec.get("sent_light"))
    m_sh = _safe_int(milp_rec.get("sent_heavy"))
    r_sh = _safe_int(rr_rec.get("sent_heavy"))
    m_cli = _safe_int(milp_rec.get("clients_seen"))
    r_cli = _safe_int(rr_rec.get("clients_seen"))

    if m_pl != r_pl:
        reasons.append(f"planned_light mismatch (milp={m_pl}, rr={r_pl})")
    if m_ph != r_ph:
        reasons.append(f"planned_heavy mismatch (milp={m_ph}, rr={r_ph})")
    if m_sl != r_sl:
        reasons.append(f"sent_light mismatch (milp={m_sl}, rr={r_sl})")
    if m_sh != r_sh:
        reasons.append(f"sent_heavy mismatch (milp={m_sh}, rr={r_sh})")
    if m_sl != m_pl or r_sl != r_pl:
        reasons.append(
            f"sent_light != planned_light (milp={m_sl}/{m_pl}, rr={r_sl}/{r_pl})"
        )
    if m_sh != m_ph or r_sh != r_ph:
        reasons.append(
            f"sent_heavy != planned_heavy (milp={m_sh}/{m_ph}, rr={r_sh}/{r_ph})"
        )
    if (m_sl + m_sh) <= 0 or (r_sl + r_sh) <= 0:
        reasons.append(
            f"zero sent tasks (milp={m_sl + m_sh}, rr={r_sl + r_sh})"
        )
    if m_cli != r_cli:
        reasons.append(f"clients_seen mismatch (milp={m_cli}, rr={r_cli})")
    if m_cli <= 0 or r_cli <= 0:
        reasons.append(f"clients_seen <= 0 (milp={m_cli}, rr={r_cli})")
    if milp_rec.get("sequence_matched_pair") is False or rr_rec.get("sequence_matched_pair") is False:
        reasons.append("per-client task sequences did not match")
    if "requests" in milp_rec and "requests" in rr_rec:
        m_req = _safe_int(milp_rec.get("requests"))
        r_req = _safe_int(rr_rec.get("requests"))
        if m_req != r_req:
            reasons.append(f"server requests mismatch (milp={m_req}, rr={r_req})")
        if m_req != (m_sl + m_sh) or r_req != (r_sl + r_sh):
            reasons.append(
                f"server requests != sent total (milp={m_req}/{m_sl + m_sh}, rr={r_req}/{r_sl + r_sh})"
            )

    return len(reasons) == 0, reasons


def compare_pair_field(
    milp_val: float,
    rr_val: float,
    *,
    abs_eps: float = BALANCE_ABS_EPS,
    rel_tol: float = BALANCE_REL_TIE_TOL,
) -> dict[str, Any]:
    """Compare one lower-is-better balance field with fixed <2% relative / near-zero tie rule."""
    m = float(milp_val)
    r = float(rr_val)
    diff = m - r
    abs_diff = abs(diff)
    scale = max(abs(m), abs(r))

    if abs(r) <= abs_eps:
        pct_diff: float | None = 0.0 if abs(m) <= abs_eps else None
    else:
        pct_diff = round(((m - r) / abs(r)) * 100.0, 2)

    if scale <= abs_eps or abs_diff <= abs_eps or (abs_diff / scale) < rel_tol:
        winner = "Tie"
    elif m < r:
        winner = "MILP"
    else:
        winner = "RR"

    return {
        "milp": round(m, 4),
        "rr": round(r, 4),
        "diff": round(diff, 4),
        "pct_diff": pct_diff,
        "winner": winner,
    }


def compute_pair_verdict(
    milp_rec: dict[str, Any],
    rr_rec: dict[str, Any],
) -> dict[str, Any]:
    """Compute per-field winners and fixed pair balance verdict across the 7 balance fields."""
    fields: dict[str, dict[str, Any]] = {}
    milp_wins = 0
    rr_wins = 0
    ties = 0
    for key, _label, _lower_is_better in BALANCE_METRICS_SPEC:
        cmp_res = compare_pair_field(_safe_float(milp_rec.get(key)), _safe_float(rr_rec.get(key)))
        fields[key] = cmp_res
        if cmp_res["winner"] == "MILP":
            milp_wins += 1
        elif cmp_res["winner"] == "RR":
            rr_wins += 1
        else:
            ties += 1

    if milp_wins >= 4 and rr_wins < milp_wins:
        verdict = "MILP better balanced"
    elif rr_wins >= 4 and milp_wins < rr_wins:
        verdict = "RR better balanced"
    else:
        verdict = "No clear difference"

    return {
        "pair_idx": _safe_int(milp_rec.get("pair_idx")),
        "seed": _safe_int(milp_rec.get("seed")),
        "fields": fields,
        "milp_wins": milp_wins,
        "rr_wins": rr_wins,
        "ties": ties,
        "verdict": verdict,
    }


def compute_stage_balance_verdict(run_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate valid pairs into 95% Student-t CIs and fixed balance verdict across N pairs."""
    pairs_by_idx: dict[int, dict[str, dict[str, Any]]] = {}
    for rec in run_records:
        pairs_by_idx.setdefault(_safe_int(rec.get("pair_idx")), {})[str(rec.get("mode", ""))] = rec

    valid_pair_recs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    valid_pair_verdicts: list[dict[str, Any]] = []
    invalid_pairs: list[dict[str, Any]] = []

    for pair_idx, modes in sorted(pairs_by_idx.items()):
        m_rec = modes.get("milp")
        r_rec = modes.get("round_robin")
        if m_rec is None or r_rec is None:
            seed_val = _safe_int((m_rec or r_rec or {}).get("seed"))
            invalid_pairs.append(
                {
                    "pair_idx": pair_idx,
                    "seed": seed_val,
                    "reasons": ["incomplete pair (missing milp or round_robin run)"],
                }
            )
            continue

        is_valid, reasons = evaluate_pair_validity(m_rec, r_rec)
        if not is_valid:
            invalid_pairs.append(
                {
                    "pair_idx": pair_idx,
                    "seed": _safe_int(m_rec.get("seed")),
                    "reasons": reasons,
                }
            )
            continue

        valid_pair_recs.append((m_rec, r_rec))
        valid_pair_verdicts.append(compute_pair_verdict(m_rec, r_rec))

    field_stats: dict[str, dict[str, Any]] = {}
    milp_field_wins = 0
    rr_field_wins = 0
    field_ties = 0
    for key, label, _lower_is_better in BALANCE_METRICS_SPEC:
        m_vals = [_safe_float(m.get(key)) for m, _r in valid_pair_recs]
        r_vals = [_safe_float(r.get(key)) for _m, r in valid_pair_recs]
        m_mean, m_sd, m_lo, m_hi = compute_mean_ci95(m_vals)
        r_mean, r_sd, r_lo, r_hi = compute_mean_ci95(r_vals)
        m_won = sum(1 for pv in valid_pair_verdicts if pv["fields"][key]["winner"] == "MILP")
        r_won = sum(1 for pv in valid_pair_verdicts if pv["fields"][key]["winner"] == "RR")
        t_cnt = sum(1 for pv in valid_pair_verdicts if pv["fields"][key]["winner"] == "Tie")
        mean_cmp = compare_pair_field(m_mean, r_mean)
        if valid_pair_recs:
            if mean_cmp["winner"] == "MILP":
                milp_field_wins += 1
            elif mean_cmp["winner"] == "RR":
                rr_field_wins += 1
            else:
                field_ties += 1
        field_stats[key] = {
            "label": label,
            "milp_mean": m_mean,
            "milp_sd": m_sd,
            "milp_ci95_low": m_lo,
            "milp_ci95_high": m_hi,
            "rr_mean": r_mean,
            "rr_sd": r_sd,
            "rr_ci95_low": r_lo,
            "rr_ci95_high": r_hi,
            "mean_pct_diff": mean_cmp["pct_diff"],
            "winner": mean_cmp["winner"] if valid_pair_recs else "Tie",
            "milp_pairs_won": m_won,
            "rr_pairs_won": r_won,
            "ties": t_cnt,
        }

    valid_n = len(valid_pair_verdicts)
    if valid_n < BALANCE_MIN_VALID_PAIRS:
        status = "insufficient data"
        verdict: str | None = None
    else:
        status = "evaluated"
        if milp_field_wins >= 4 and rr_field_wins < milp_field_wins:
            verdict = "MILP better balanced"
        elif rr_field_wins >= 4 and milp_field_wins < rr_field_wins:
            verdict = "RR better balanced"
        else:
            verdict = "No clear difference"

    return {
        "status": status,
        "verdict": verdict,
        "valid_pair_count": valid_n,
        "invalid_pair_count": len(invalid_pairs),
        "min_valid_pairs": BALANCE_MIN_VALID_PAIRS,
        "tie_rel_tol": BALANCE_REL_TIE_TOL,
        "tie_abs_eps": BALANCE_ABS_EPS,
        "milp_field_wins": milp_field_wins,
        "rr_field_wins": rr_field_wins,
        "field_ties": field_ties,
        "fields": field_stats,
        "valid_pairs": valid_pair_verdicts,
        "invalid_pairs": invalid_pairs,
        "correlation_note": (
            "cpu_stddev_mean and cpu_imbalance_mean are strongly related, "
            "so the 7 fields are not 7 independent signals."
        ),
    }


def _print_stage_tables(
    stage_id: str,
    summary_rows: list[dict[str, Any]],
    verdict_info: dict[str, Any],
) -> None:
    """Print separated Balance (verdict) and Speed/reliability (informational) tables."""
    valid_n = verdict_info["valid_pair_count"]
    invalid_pairs = verdict_info["invalid_pairs"]

    print(f"\n=== Balance (verdict) :: {stage_id} (valid_pairs={valid_n}, excluded={len(invalid_pairs)}) ===")
    if invalid_pairs:
        print("Excluded invalid pairs (omitted from balance verdict):")
        for inv in invalid_pairs:
            print(f"  - pair={inv['pair_idx']} seed={inv['seed']}: {'; '.join(inv['reasons'])}")

    print(
        f"{'Balance Metric':<32} | {'MILP mean [95% t-CI]':<26} | "
        f"{'RR mean [95% t-CI]':<26} | {'Diff%':>8} | {'Pairs M/T/R':>11} | {'Better'}"
    )
    print("-" * 120)
    fields = verdict_info.get("fields", {})
    for key, label, _lower_is_better in BALANCE_METRICS_SPEC:
        fs = fields.get(key)
        if not fs or valid_n == 0:
            print(f"{label:<32} | {'n/a':<26} | {'n/a':<26} | {'n/a':>8} | {'0/0/0':>11} | n/a")
            continue
        m_ci = f"{fs['milp_mean']:.2f} [{fs['milp_ci95_low']:.2f}, {fs['milp_ci95_high']:.2f}]"
        r_ci = f"{fs['rr_mean']:.2f} [{fs['rr_ci95_low']:.2f}, {fs['rr_ci95_high']:.2f}]"
        pct = f"{fs['mean_pct_diff']:+.2f}%" if fs["mean_pct_diff"] is not None else "n/a"
        mtr = f"{fs['milp_pairs_won']}/{fs['ties']}/{fs['rr_pairs_won']}"
        print(f"{label:<32} | {m_ci:<26} | {r_ci:<26} | {pct:>8} | {mtr:>11} | {fs['winner']}")

    if verdict_info["verdict"] is None:
        print(
            f"Verdict: insufficient data ({valid_n} valid pairs; at least "
            f"{verdict_info['min_valid_pairs']} valid pairs required)."
        )
    else:
        print(
            f"Verdict: {verdict_info['verdict']} "
            f"(fields won: MILP={verdict_info['milp_field_wins']}/7, "
            f"RR={verdict_info['rr_field_wins']}/7, Tie={verdict_info['field_ties']}/7; "
            f"valid_pairs={valid_n})"
        )
    print(f"Note: {verdict_info['correlation_note']}")

    info_rows = [r for r in summary_rows if r.get("category") == "informational"]
    print(f"\n=== Speed and reliability (informational, not part of balance verdict) :: {stage_id} ===")
    print(
        f"{'Metric':<34} | {'MILP mean±sd (med/IQR)':<26} | "
        f"{'RR mean±sd (med/IQR)':<26} | {'W/T/L'}"
    )
    print("-" * 104)
    for row in info_rows:
        m_str = f"{row['milp_mean']:.2f}±{row['milp_sd']:.2f} ({row['milp_median']:.2f}/{row['milp_iqr']:.2f})"
        r_str = f"{row['rr_mean']:.2f}±{row['rr_sd']:.2f} ({row['rr_median']:.2f}/{row['rr_iqr']:.2f})"
        wtl = f"{row['milp_wins']}/{row['ties']}/{row['milp_losses']}"
        print(f"{row['label']:<34} | {m_str:<26} | {r_str:<26} | {wtl}")
    print("Note: MILP optimizes load balance, not latency.")


def _write_outputs(
    output_dir: Path,
    payload: dict[str, Any],
    run_records: list[dict[str, Any]],
    stage_summaries: dict[str, list[dict[str, Any]]],
) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "matrix_results.json"
    runs_csv_path = output_dir / "per_run_results.csv"
    summary_csv_path = output_dir / "summary_comparison.csv"

    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    run_cols = [
        "scenario",
        "stage_id",
        "block_idx",
        "pair_idx",
        "order_pos",
        "mode",
        "seed",
        "test_id",
        "duration_s",
        "lambda_per_client",
        "heavy_ratio",
        "clients",
        "solver_call_count",
        "requests",
        "ok_count",
        "rejected_503_count",
        "other_failed_count",
        "failed",
        "rejection_rate_pct",
        "other_failed_rate_pct",
        "avg_ms",
        "p50_ms",
        "p95_ms",
        "max_ms",
        "max_queue_ms",
        "throughput_rps",
        "goodput_rps",
        "busy_time_stddev",
        "busy_time_cv",
        "cpu_stddev_mean",
        "cpu_peak_max",
        "cpu_imbalance_mean",
        "cpu_spread_at_dispatch",
        "peak_cpu_at_dispatch",
        "peak_inflight",
        "inflight_spread",
        "heavy_count_spread",
        "task_count_spread",
        "tasks_w1",
        "tasks_w2",
        "tasks_w3",
        "heavy_w1",
        "heavy_w2",
        "heavy_w3",
        "clients_seen",
        "client_sent_sum",
        "client_ok_sum",
        "client_failed_sum",
        "planned_light",
        "planned_heavy",
        "sent_light",
        "sent_heavy",
        "tasks_per_client",
        "sequence_sha256",
        "sequence_matched_pair",
    ]
    with open(runs_csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=run_cols, extrasaction="ignore")
        writer.writeheader()
        for rec in run_records:
            writer.writerow({k: rec.get(k, "") for k in run_cols})

    sum_cols = [
        "stage_id",
        "category",
        "metric",
        "label",
        "direction",
        "milp_mean",
        "milp_sd",
        "milp_median",
        "milp_iqr",
        "milp_min",
        "milp_max",
        "rr_mean",
        "rr_sd",
        "rr_median",
        "rr_iqr",
        "rr_min",
        "rr_max",
        "milp_wins",
        "ties",
        "milp_losses",
    ]
    with open(summary_csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=sum_cols, extrasaction="ignore")
        writer.writeheader()
        for stage_id, rows in stage_summaries.items():
            for row in rows:
                writer.writerow({"stage_id": stage_id, **row})

    return json_path, runs_csv_path, summary_csv_path


def _build_and_write_snapshot(
    *,
    resolved_out: Path,
    controller_url: str,
    scenario_name: str,
    repeats: int,
    base_seed: int,
    tasks_per_client: int | None,
    stages: list[ScenarioStage],
    all_runs: list[dict[str, Any]],
    stage_summaries: dict[str, list[dict[str, Any]]],
    stage_verdicts: dict[str, dict[str, Any]],
    pair_request_checks: dict[str, list[dict[str, Any]]],
    partial: bool = False,
) -> tuple[dict[str, Any], tuple[Path, Path, Path]]:
    """Build payload and write JSON/CSV outputs atomically for completed or partial runs."""
    payload: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "controller_url": controller_url,
        "scenario": scenario_name,
        "repeats": repeats,
        "base_seed": base_seed,
        "tasks_per_client": tasks_per_client,
        "partial": partial,
        "stages": [asdict(s) for s in stages],
        "identical_sequence_verified": bool(all_runs)
        and all(bool(r.get("sequence_matched_pair")) for r in all_runs),
        "pair_request_checks": pair_request_checks,
        "stage_summaries": stage_summaries,
        "stage_verdicts": stage_verdicts,
        "runs": all_runs,
    }
    paths = _write_outputs(resolved_out, payload, all_runs, stage_summaries)
    return payload, paths


async def run_benchmark_matrix(
    *,
    scenario_name: str,
    controller_url: str,
    admin_token: str,
    repeats: int = 1,
    base_seed: int = 42,
    cooldown_s: float = 5.0,
    drain_timeout_s: float = 30.0,
    clients_override: int | None = None,
    duration_override: float | None = None,
    lambda_override: float | None = None,
    heavy_ratio_override: float | None = None,
    tasks_per_client: int | None = None,
    resume: bool = False,
    http_retry_base_delay: float = 1.0,
    output_dir: Path | None = None,
    assume_yes: bool = False,
    confirm_fn: Callable[[str], None] | None = None,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Execute the configured ABBA benchmark matrix and write raw/summary artifacts."""
    if scenario_name not in SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario_name}'. Valid: {sorted(SCENARIOS)}")
    if tasks_per_client is not None and tasks_per_client < 1:
        raise ValueError("tasks_per_client must be >= 1")

    stages_template = SCENARIOS[scenario_name]
    stages: list[ScenarioStage] = [
        ScenarioStage(
            stage_id=st.stage_id,
            description=st.description,
            duration_s=duration_override if duration_override is not None else st.duration_s,
            lambda_per_client=(
                lambda_override if lambda_override is not None else st.lambda_per_client
            ),
            heavy_ratio=(
                heavy_ratio_override if heavy_ratio_override is not None else st.heavy_ratio
            ),
            clients=clients_override if clients_override is not None else st.clients,
            expected_workers=st.expected_workers,
            worker_setup_instructions=st.worker_setup_instructions,
        )
        for st in stages_template
    ]

    plan = build_abba_plan(repeats=repeats, base_seed=base_seed)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    resolved_out = output_dir or (
        ROOT_DIR
        / "data"
        / "benchmark_matrix"
        / f"{scenario_name}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    )

    existing_records = load_existing_run_records(resolved_out) if resume else {}
    saved_by_key: dict[tuple[str, str, int, int, str], dict[str, Any]] = dict(existing_records)
    stage_summaries: dict[str, list[dict[str, Any]]] = {}
    stage_verdicts: dict[str, dict[str, Any]] = {}
    pair_checks_by_stage: dict[str, list[dict[str, Any]]] = {}

    def _resume_lookup(
        stage_id: str,
        block_idx: int,
        pair_idx: int,
        mode: str,
    ) -> tuple[str, str, int, int, str] | None:
        if not resume:
            return None
        for cand in (
            (scenario_name, stage_id, block_idx, pair_idx, mode),
            (scenario_name, "", block_idx, pair_idx, mode),
        ):
            if cand in existing_records:
                return cand
        return None

    def _ordered_current_runs() -> list[dict[str, Any]]:
        return list(saved_by_key.values())

    def _persist(partial: bool) -> tuple[dict[str, Any], tuple[Path, Path, Path]]:
        runs_snapshot = _ordered_current_runs()
        partial_summaries = dict(stage_summaries)
        partial_verdicts = dict(stage_verdicts)
        partial_pairs = dict(pair_checks_by_stage)
        for st in stages:
            st_runs = [r for r in runs_snapshot if r.get("stage_id") == st.stage_id]
            if st_runs:
                verify_paired_sequences(st_runs)
                partial_summaries[st.stage_id] = summarize_stage_runs(st_runs)
                partial_verdicts[st.stage_id] = compute_stage_balance_verdict(st_runs)
                partial_pairs[st.stage_id] = summarize_pair_requests(st_runs)
        return _build_and_write_snapshot(
            resolved_out=resolved_out,
            controller_url=controller_url,
            scenario_name=scenario_name,
            repeats=repeats,
            base_seed=base_seed,
            tasks_per_client=tasks_per_client,
            stages=stages,
            all_runs=runs_snapshot,
            stage_summaries=partial_summaries,
            stage_verdicts=partial_verdicts,
            pair_request_checks=partial_pairs,
            partial=partial,
        )

    client_ctx = (
        client_factory()
        if client_factory is not None
        else httpx.AsyncClient(
            base_url=controller_url.rstrip("/"),
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
            timeout=30.0,
        )
    )

    try:
        async with client_ctx as client:
            for stage in stages:
                pending_count = sum(
                    1 for b, p, m, _s in plan if _resume_lookup(stage.stage_id, b, p, m) is None
                )

                print("\n" + "=" * 88)
                print(f"[SCENARIO] {scenario_name} :: {stage.stage_id} — {stage.description}")
                print(f"[WORKER SETUP REQUIRED] {stage.worker_setup_instructions}")
                mode_label = (
                    f"tasks_per_client={tasks_per_client} (fixed count)"
                    if tasks_per_client is not None
                    else f"duration_s={stage.duration_s}"
                )
                print(
                    f"[WORKLOAD] clients={stage.clients}, {mode_label}, "
                    f"lambda_per_client={stage.lambda_per_client}, heavy_ratio={stage.heavy_ratio}, "
                    f"abba_blocks={repeats} ({len(plan)} runs total, {pending_count} remaining)"
                )
                print("=" * 88)

                if pending_count > 0:
                    if not assume_yes:
                        prompt_msg = "Press Enter once worker/cluster configuration matches the instructions above..."
                        if confirm_fn is not None:
                            confirm_fn(prompt_msg)
                        else:
                            input(prompt_msg)

                    ready_resp = await _retry_get(
                        client,
                        "/api/v1/ready",
                        {},
                        base_delay=http_retry_base_delay,
                        timeout=10.0,
                    )
                    if ready_resp.status_code == 200:
                        ready_data = ready_resp.json()
                        active_w = int(ready_data.get("active_workers", 0))
                        print(
                            f"[READY] controller={controller_url} active_workers={active_w} "
                            f"(expected={stage.expected_workers})"
                        )
                else:
                    print(f"[RESUME] All {len(plan)} runs in {stage.stage_id} already saved; skipping execution.")

                stage_runs: list[dict[str, Any]] = []
                for order_pos, (block_idx, pair_idx, mode, seed) in enumerate(plan):
                    key = (scenario_name, stage.stage_id, block_idx, pair_idx, mode)
                    resume_key = _resume_lookup(stage.stage_id, block_idx, pair_idx, mode)
                    if resume_key is not None:
                        rec = existing_records[resume_key]
                        stage_runs.append(rec)
                        print(
                            f"  [RESUME SKIP] [block={block_idx} pair={pair_idx} {mode:11s} seed={seed}] "
                            f"test_id={rec.get('test_id')} req={rec.get('requests')}"
                        )
                        continue

                    rec = await run_single_benchmark_run(
                        client=client,
                        base_url=controller_url.rstrip("/"),
                        admin_headers=admin_headers,
                        scenario_name=scenario_name,
                        stage=stage,
                        block_idx=block_idx,
                        pair_idx=pair_idx,
                        order_pos=order_pos,
                        mode=mode,
                        seed=seed,
                        drain_timeout_s=drain_timeout_s,
                        tasks_per_client=tasks_per_client,
                        http_retry_base_delay=http_retry_base_delay,
                    )
                    stage_runs.append(rec)
                    saved_by_key[key] = rec
                    print(
                        f"  [block={block_idx} pair={pair_idx} {mode:11s} seed={seed}] "
                        f"test_id={rec['test_id']} req={rec['requests']} sent={rec['client_sent_sum']} "
                        f"ok={rec['ok_count']} rej503={rec['rejected_503_count']} avg={rec['avg_ms']}ms "
                        f"p95={rec['p95_ms']}ms goodput={rec['goodput_rps']} ok/s "
                        f"std={rec['busy_time_stddev']}ms solver={rec['solver_call_count']}"
                    )
                    _persist(partial=True)
                    pair_done = [
                        c for c in summarize_pair_requests(stage_runs)
                        if c["pair_idx"] == pair_idx
                    ]
                    if pair_done:
                        chk = pair_done[0]
                        flag = " [MISMATCH > 0]" if chk["mismatch"] else ""
                        print(
                            f"  [PAIR {pair_idx} seed={chk['seed']}] requests: "
                            f"milp={chk['milp_requests']} rr={chk['rr_requests']} diff={chk['requests_diff']} | "
                            f"sent: milp={chk['milp_sent']} rr={chk['rr_sent']} diff={chk['sent_diff']}{flag}"
                        )
                    has_more_pending = any(
                        _resume_lookup(stage.stage_id, b, p, m) is None
                        for b, p, m, _s in plan[order_pos + 1 :]
                    )
                    if cooldown_s > 0 and has_more_pending:
                        await asyncio.sleep(cooldown_s)

                parity = verify_paired_sequences(stage_runs)
                pair_checks = summarize_pair_requests(stage_runs)
                pair_checks_by_stage[stage.stage_id] = pair_checks
                _print_pair_request_summary(pair_checks)

                if not all(parity.values()):
                    _persist(partial=True)
                    raise RuntimeError(f"Sequence mismatch detected in stage {stage.stage_id}: {parity}")
                if tasks_per_client is not None and any(chk["sent_diff"] > 0 for chk in pair_checks):
                    _persist(partial=True)
                    raise RuntimeError(
                        f"Fixed-task-count client_sent_sum mismatch in stage {stage.stage_id}: {pair_checks}"
                    )

                stage_summaries[stage.stage_id] = summarize_stage_runs(stage_runs)
                stage_verdicts[stage.stage_id] = compute_stage_balance_verdict(stage_runs)
                _print_stage_tables(
                    stage.stage_id,
                    stage_summaries[stage.stage_id],
                    stage_verdicts[stage.stage_id],
                )
    except Exception:
        runs_so_far = _ordered_current_runs()
        if runs_so_far:
            _payload, (j_path, _rc, _sc) = _persist(partial=True)
            print(
                f"\n[SAVED PARTIAL] Saved {len(runs_so_far)} completed run(s) to {resolved_out} "
                f"before aborting ({j_path})."
            )
        raise

    payload, (json_path, runs_csv, summary_csv) = _persist(partial=False)
    payload["artifacts"] = {
        "json": str(json_path),
        "per_run_csv": str(runs_csv),
        "summary_csv": str(summary_csv),
    }
    print(f"\n[SAVED] Raw JSON: {json_path}")
    print(f"[SAVED] Per-run CSV: {runs_csv}")
    print(f"[SAVED] Summary CSV: {summary_csv}")
    return payload


def _positive_int(raw: str) -> int:
    val = int(raw)
    if val < 1:
        raise argparse.ArgumentTypeError(f"Expected integer >= 1, got {raw}")
    return val


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "CloudBalance ABBA Benchmark Matrix Runner. Reads controller URL from CB_BASE_URL / "
            "CONTROLLER_URL (or --controller) and admin token strictly from ADMIN_TOKEN / CB_ADMIN_TOKEN."
        )
    )
    parser.add_argument(
        "--controller",
        default=None,
        help="Controller base URL (defaults to CB_BASE_URL / CONTROLLER_URL env).",
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        default="equal_workers",
        help="Config-driven benchmark scenario.",
    )
    parser.add_argument("--repeats", type=int, default=3, help="Number of ABBA blocks (default: 3).")
    parser.add_argument("--seed", type=int, default=42, help="Base seed for deterministic streams.")
    parser.add_argument("--clients", type=int, default=None, help="Override concurrent client count.")
    parser.add_argument("--duration", type=float, default=None, help="Override duration_s.")
    parser.add_argument("--lambda-rate", type=float, default=None, help="Override lambda_per_client.")
    parser.add_argument("--heavy-ratio", type=float, default=None, help="Override heavy_ratio.")
    parser.add_argument(
        "--tasks-per-client",
        type=_positive_int,
        default=None,
        help="Fixed-task-count mode: send exact N deterministic tasks per client regardless of wall clock.",
    )
    parser.add_argument("--cooldown", type=float, default=5.0, help="Cooldown seconds between runs.")
    parser.add_argument(
        "--drain-timeout", type=float, default=30.0, help="Max drain wait seconds after each run."
    )
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory for CSV/JSON.")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip (scenario, stage_id, block_idx, pair_idx, mode) runs already saved in --output-dir.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive worker-config confirmation prompt.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    args = parse_args(argv)
    controller_url, admin_token = resolve_controller_and_token(args.controller)
    asyncio.run(
        run_benchmark_matrix(
            scenario_name=args.scenario,
            controller_url=controller_url,
            admin_token=admin_token,
            repeats=args.repeats,
            base_seed=args.seed,
            cooldown_s=args.cooldown,
            drain_timeout_s=args.drain_timeout,
            clients_override=args.clients,
            duration_override=args.duration,
            lambda_override=args.lambda_rate,
            heavy_ratio_override=args.heavy_ratio,
            tasks_per_client=args.tasks_per_client,
            resume=args.resume,
            output_dir=args.output_dir,
            assume_yes=args.yes,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
