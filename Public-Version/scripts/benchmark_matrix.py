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


# Summary metrics derived from Batch 2 test_summary.csv columns (lower/higher preference).
METRICS_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("avg_ms", "Avg Latency (ok only, ms)", True),
    ("p50_ms", "P50 Latency (ok only, ms)", True),
    ("p95_ms", "P95 Latency (ok only, ms)", True),
    ("goodput_rps", "Goodput (ok/s)", False),
    ("rejection_rate_pct", "503 Rejection Rate (%)", True),
    ("other_failed_rate_pct", "Other Failed Rate (%)", True),
    ("busy_time_stddev", "Worker Busy Time SD (ok only, ms)", True),
)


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

    summary_rows: list[dict[str, Any]] = []
    eps = 1e-9
    for metric_key, label, lower_is_better in METRICS_SPEC:
        m_vals = [_safe_float(r.get(metric_key)) for r in milp_runs]
        r_vals = [_safe_float(r.get(metric_key)) for r in rr_runs]
        m_stats = compute_metric_stats(m_vals)
        r_stats = compute_metric_stats(r_vals)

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
    """Extract Batch 2 ok-only summary metrics + derived other_failed_rate_pct."""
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

    # Keep a tiny safety margin inside duration_s so all streams finish before server draining.
    cutoff_s = max(0.05, duration_s - deadline_margin_s)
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
    counts = {"sent": 0, "ok": 0, "failed": 0}
    in_flight: list[asyncio.Task[None]] = []
    stop_event = asyncio.Event()

    async def _watch() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(0.2)
            with contextlib.suppress(httpx.HTTPError, OSError, TimeoutError, ValueError):
                st = await client.get("/test/status", timeout=4.0)
                if st.status_code == 200:
                    d = st.json()
                    if d.get("test_id") != test_id or str(d.get("state", "")).lower() not in (
                        "armed",
                        "running",
                    ):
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
            resp = await client.post("/tasks", json=payload, timeout=25.0)
            if resp.status_code == 200:
                counts["ok"] += 1
            else:
                counts["failed"] += 1
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            counts["failed"] += 1

    watcher = asyncio.create_task(_watch())
    try:
        for offset, task_type in schedule:
            if stop_event.is_set() or (time.monotonic() - start_mono) >= duration_s:
                break
            wait_s = (start_mono + offset) - time.monotonic()
            if wait_s > 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                    break
                except TimeoutError:
                    pass
            if stop_event.is_set() or (time.monotonic() - start_mono) >= duration_s:
                break
            sent_types.append(task_type)
            counts["sent"] += 1
            in_flight.append(asyncio.create_task(_dispatch(task_type)))
    finally:
        stop_event.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    if in_flight:
        _done, pending = await asyncio.wait(in_flight, timeout=20.0)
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
) -> dict[str, Any]:
    """Start one controller benchmark run, drive synchronized streams, drain, and fetch metrics."""
    await _wait_for_controller_state(client, ("idle",), timeout_s=drain_timeout_s)

    reset_resp = await client.post("/api/v1/control/solver-metrics/reset", headers=admin_headers)
    if reset_resp.status_code != 200:
        raise RuntimeError(f"solver-metrics/reset failed with HTTP {reset_resp.status_code}")

    start_resp = await client.post(
        "/admin/test/start",
        headers=admin_headers,
        json={
            "mode": mode,
            "duration_s": stage.duration_s,
            "lambda_per_client": stage.lambda_per_client,
            "heavy_ratio": stage.heavy_ratio,
            "seed": seed,
            "load_source": "external",
        },
    )
    if start_resp.status_code != 200:
        raise RuntimeError(f"/admin/test/start ({mode}) failed with HTTP {start_resp.status_code}")

    started = start_resp.json()
    test_id = str(started["test_id"])
    deadline_margin = min(0.15, stage.duration_s * 0.05)

    stream_tasks = [
        _run_synced_stream(
            client=client,
            base_url=base_url,
            laptop_no=idx,
            client_id=f"client-{idx}",
            deadline_margin_s=deadline_margin,
        )
        for idx in range(1, stage.clients + 1)
    ]
    stream_results = await asyncio.gather(*stream_tasks)

    # Drain wait until controller completes draining -> idle and flushes summary CSV.
    await _wait_for_controller_state(
        client,
        ("idle",),
        timeout_s=max(drain_timeout_s, stage.duration_s + 20.0),
    )

    solver_resp = await client.get("/api/v1/control/solver-metrics", headers=admin_headers)
    if solver_resp.status_code != 200:
        raise RuntimeError(f"solver-metrics failed with HTTP {solver_resp.status_code}")
    solver_calls = int(solver_resp.json().get("solver_call_count", 0))

    sum_resp = await client.get("/admin/stats/summary", headers=admin_headers)
    if sum_resp.status_code != 200:
        raise RuntimeError(f"/admin/stats/summary failed with HTTP {sum_resp.status_code}")
    sum_rows = [r for r in sum_resp.json() if r.get("test_id") == test_id]
    if not sum_rows:
        raise RuntimeError(f"Summary row missing for completed test_id={test_id}")
    metrics = extract_run_metrics(sum_rows[-1])

    per_client_seq = {cid: seq for cid, seq, _cnt in stream_results}
    total_sent = sum(cnt["sent"] for _c, _s, cnt in stream_results)
    total_ok = sum(cnt["ok"] for _c, _s, cnt in stream_results)
    total_failed = sum(cnt["failed"] for _c, _s, cnt in stream_results)

    return {
        "scenario": scenario_name,
        "stage_id": stage.stage_id,
        "block_idx": block_idx,
        "pair_idx": pair_idx,
        "order_pos": order_pos,
        "mode": mode,
        "seed": seed,
        "test_id": test_id,
        "duration_s": stage.duration_s,
        "lambda_per_client": stage.lambda_per_client,
        "heavy_ratio": stage.heavy_ratio,
        "clients": stage.clients,
        "solver_call_count": solver_calls,
        "client_sent_sum": total_sent,
        "client_ok_sum": total_ok,
        "client_failed_sum": total_failed,
        "sequence_sha256": sequences_hash(per_client_seq),
        "per_client_sequences": per_client_seq,
        **metrics,
    }


def verify_paired_sequences(run_records: list[dict[str, Any]]) -> dict[int, bool]:
    """Verify every (MILP, RR) pair with same seed and client_ids sent the exact same sequence."""
    pairs: dict[int, dict[str, dict[str, Any]]] = {}
    for rec in run_records:
        pairs.setdefault(int(rec["pair_idx"]), {})[rec["mode"]] = rec

    parity_map: dict[int, bool] = {}
    for pair_idx, modes in sorted(pairs.items()):
        if "milp" in modes and "round_robin" in modes:
            m_seq = modes["milp"]["per_client_sequences"]
            r_seq = modes["round_robin"]["per_client_sequences"]
            same = (
                modes["milp"]["seed"] == modes["round_robin"]["seed"]
                and m_seq == r_seq
            )
            parity_map[pair_idx] = same
            modes["milp"]["sequence_matched_pair"] = same
            modes["round_robin"]["sequence_matched_pair"] = same
        else:
            parity_map[pair_idx] = False
    return parity_map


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
        "clients_seen",
        "client_sent_sum",
        "client_ok_sum",
        "client_failed_sum",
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
    output_dir: Path | None = None,
    assume_yes: bool = False,
    confirm_fn: Callable[[str], None] | None = None,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Execute the configured ABBA benchmark matrix and write raw/summary artifacts."""
    if scenario_name not in SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario_name}'. Valid: {sorted(SCENARIOS)}")

    stages_template = SCENARIOS[scenario_name]
    stages: list[ScenarioStage] = []
    for st in stages_template:
        stages.append(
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
        )

    plan = build_abba_plan(repeats=repeats, base_seed=base_seed)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    resolved_out = output_dir or (
        ROOT_DIR
        / "data"
        / "benchmark_matrix"
        / f"{scenario_name}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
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

    all_runs: list[dict[str, Any]] = []
    stage_summaries: dict[str, list[dict[str, Any]]] = {}

    async with client_ctx as client:
        for stage in stages:
            print("\n" + "=" * 88)
            print(f"[SCENARIO] {scenario_name} :: {stage.stage_id} — {stage.description}")
            print(f"[WORKER SETUP REQUIRED] {stage.worker_setup_instructions}")
            print(
                f"[WORKLOAD] clients={stage.clients}, duration_s={stage.duration_s}, "
                f"lambda_per_client={stage.lambda_per_client}, heavy_ratio={stage.heavy_ratio}, "
                f"abba_blocks={repeats} ({len(plan)} runs total)"
            )
            print("=" * 88)

            if not assume_yes:
                prompt_msg = "Press Enter once worker/cluster configuration matches the instructions above..."
                if confirm_fn is not None:
                    confirm_fn(prompt_msg)
                else:
                    input(prompt_msg)

            ready_resp = await client.get("/api/v1/ready", timeout=10.0)
            if ready_resp.status_code == 200:
                ready_data = ready_resp.json()
                active_w = int(ready_data.get("active_workers", 0))
                print(
                    f"[READY] controller={controller_url} active_workers={active_w} "
                    f"(expected={stage.expected_workers})"
                )

            stage_runs: list[dict[str, Any]] = []
            for order_pos, (block_idx, pair_idx, mode, seed) in enumerate(plan):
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
                )
                stage_runs.append(rec)
                print(
                    f"  [block={block_idx} pair={pair_idx} {mode:11s} seed={seed}] "
                    f"test_id={rec['test_id']} req={rec['requests']} ok={rec['ok_count']} "
                    f"rej503={rec['rejected_503_count']} avg={rec['avg_ms']}ms p95={rec['p95_ms']}ms "
                    f"goodput={rec['goodput_rps']} ok/s std={rec['busy_time_stddev']}ms "
                    f"solver={rec['solver_call_count']}"
                )
                if cooldown_s > 0 and order_pos < len(plan) - 1:
                    await asyncio.sleep(cooldown_s)

            parity = verify_paired_sequences(stage_runs)
            if not all(parity.values()):
                raise RuntimeError(f"Sequence mismatch detected in stage {stage.stage_id}: {parity}")

            stage_summaries[stage.stage_id] = summarize_stage_runs(stage_runs)
            all_runs.extend(stage_runs)

            print(f"\n--- Stage Summary: {stage.stage_id} (ok-only metrics, ABBA paired) ---")
            print(
                f"{'Metric':<34} | {'MILP mean±sd (med/IQR)':<24} | "
                f"{'RR mean±sd (med/IQR)':<24} | {'W/T/L'}"
            )
            print("-" * 102)
            for row in stage_summaries[stage.stage_id]:
                m_str = f"{row['milp_mean']:.2f}±{row['milp_sd']:.2f} ({row['milp_median']:.2f}/{row['milp_iqr']:.2f})"
                r_str = f"{row['rr_mean']:.2f}±{row['rr_sd']:.2f} ({row['rr_median']:.2f}/{row['rr_iqr']:.2f})"
                wtl = f"{row['milp_wins']}/{row['ties']}/{row['milp_losses']}"
                print(f"{row['label']:<34} | {m_str:<24} | {r_str:<24} | {wtl}")

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "controller_url": controller_url,
        "scenario": scenario_name,
        "repeats": repeats,
        "base_seed": base_seed,
        "stages": [asdict(s) for s in stages],
        "identical_sequence_verified": all(
            bool(r.get("sequence_matched_pair")) for r in all_runs
        ),
        "stage_summaries": stage_summaries,
        "runs": all_runs,
    }
    json_path, runs_csv, summary_csv = _write_outputs(
        resolved_out, payload, all_runs, stage_summaries
    )
    payload["artifacts"] = {
        "json": str(json_path),
        "per_run_csv": str(runs_csv),
        "summary_csv": str(summary_csv),
    }
    print(f"\n[SAVED] Raw JSON: {json_path}")
    print(f"[SAVED] Per-run CSV: {runs_csv}")
    print(f"[SAVED] Summary CSV: {summary_csv}")
    return payload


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
    parser.add_argument("--cooldown", type=float, default=5.0, help="Cooldown seconds between runs.")
    parser.add_argument(
        "--drain-timeout", type=float, default=30.0, help="Max drain wait seconds after each run."
    )
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory for CSV/JSON.")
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
            output_dir=args.output_dir,
            assume_yes=args.yes,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
