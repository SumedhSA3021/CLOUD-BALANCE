"""Unit and Mocked-Cluster Tests for scripts/benchmark_matrix.py (Batch 5)."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts.benchmark_matrix import (
    METRICS_SPEC,
    SCENARIOS,
    build_abba_plan,
    compute_metric_stats,
    parse_args,
    resolve_controller_and_token,
    run_benchmark_matrix,
    summarize_stage_runs,
)

from app.core.config import Settings
from app.main import create_app
from app.models.schemas import Telemetry
from app.schedulers.test_hooks import end_test


def test_benchmark_matrix_cli_auth_and_scenarios(monkeypatch: pytest.MonkeyPatch) -> None:
    """No --admin-token CLI flag, token read from env, ABBA order, and neutral scenario rules."""
    with pytest.raises(SystemExit):
        parse_args(["--admin-token", "should-not-exist"])

    monkeypatch.setenv("CB_BASE_URL", "https://35.200.167.22.nip.io")
    monkeypatch.setenv("ADMIN_TOKEN", "secret-token-should-never-leak-anywhere")
    url, token = resolve_controller_and_token()
    assert url == "https://35.200.167.22.nip.io"
    assert token == "secret-token-should-never-leak-anywhere"

    plan = build_abba_plan(repeats=2, base_seed=100)
    assert [m for _b, _p, m, _s in plan] == [
        "milp",
        "round_robin",
        "round_robin",
        "milp",
        "milp",
        "round_robin",
        "round_robin",
        "milp",
    ]
    assert plan[0][3] == plan[1][3]
    assert plan[2][3] == plan[3][3]

    # Scenarios cover requested configurations; slow worker uses WORKER_CONCURRENCY_LIMIT=1 ONLY.
    for key in (
        "equal_workers",
        "equal_near_saturation",
        "one_slow_worker",
        "two_vs_three_workers",
        "duration_30s_vs_120s",
    ):
        assert key in SCENARIOS

    slow_instr = SCENARIOS["one_slow_worker"][0].worker_setup_instructions
    assert "WORKER_CONCURRENCY_LIMIT=1 ONLY" in slow_instr
    assert "do NOT alter WORKER_TIME_SCALE" in slow_instr


def test_benchmark_matrix_stats_and_win_tie_loss() -> None:
    """Mean, SD, median, IQR, min, max, and paired win/tie/loss match expected Batch 2 metrics."""
    stats = compute_metric_stats([10.0, 20.0, 30.0, 40.0])
    assert stats["mean"] == 25.0
    assert stats["median"] == 25.0
    assert stats["iqr"] == pytest.approx(15.0)
    assert stats["min"] == 10.0
    assert stats["max"] == 40.0
    assert stats["sd"] == pytest.approx(12.9099, rel=1e-3)

    runs = [
        {
            "pair_idx": 0,
            "mode": "milp",
            "avg_ms": 100.0,
            "p50_ms": 90.0,
            "p95_ms": 150.0,
            "goodput_rps": 8.0,
            "rejection_rate_pct": 0.0,
            "other_failed_rate_pct": 0.0,
            "busy_time_stddev": 10.0,
        },
        {
            "pair_idx": 0,
            "mode": "round_robin",
            "avg_ms": 120.0,
            "p50_ms": 90.0,
            "p95_ms": 130.0,
            "goodput_rps": 7.0,
            "rejection_rate_pct": 5.0,
            "other_failed_rate_pct": 0.0,
            "busy_time_stddev": 5.0,
        },
        {
            "pair_idx": 1,
            "mode": "round_robin",
            "avg_ms": 110.0,
            "p50_ms": 80.0,
            "p95_ms": 140.0,
            "goodput_rps": 9.0,
            "rejection_rate_pct": 0.0,
            "other_failed_rate_pct": 1.0,
            "busy_time_stddev": 20.0,
        },
        {
            "pair_idx": 1,
            "mode": "milp",
            "avg_ms": 110.0,
            "p50_ms": 100.0,
            "p95_ms": 120.0,
            "goodput_rps": 9.5,
            "rejection_rate_pct": 0.0,
            "other_failed_rate_pct": 0.0,
            "busy_time_stddev": 15.0,
        },
    ]
    rows = {r["metric"]: r for r in summarize_stage_runs(runs)}
    assert set(rows) == {m[0] for m in METRICS_SPEC}
    assert (rows["avg_ms"]["milp_wins"], rows["avg_ms"]["ties"], rows["avg_ms"]["milp_losses"]) == (1, 1, 0)
    assert (
        rows["goodput_rps"]["milp_wins"],
        rows["goodput_rps"]["ties"],
        rows["goodput_rps"]["milp_losses"],
    ) == (2, 0, 0)
    assert (
        rows["rejection_rate_pct"]["milp_wins"],
        rows["rejection_rate_pct"]["ties"],
        rows["rejection_rate_pct"]["milp_losses"],
    ) == (1, 1, 0)


@pytest.mark.asyncio
async def test_benchmark_matrix_abba_end_to_end_local_mocked_cluster(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """N=1 short-duration ABBA matrix run on local ASGI cluster verifies parity & artifacts."""
    from app.api.admin import test_manager

    class MockWorkerTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            is_heavy = payload.get("task_type") == "heavy"
            port = request.url.port or 8001
            wid = f"worker-{port - 8000}"
            return httpx.Response(
                200,
                json={
                    "task_id": payload.get("task_id", "mock"),
                    "worker_id": wid,
                    "status": "COMPLETED",
                    "queue_ms": 0.5,
                    "execution_ms": 6.0 if is_heavy else 2.0,
                    "result": (
                        {"final_hash": "deadbeef", "iterations": 150000}
                        if is_heavy
                        else {"cgpa": 9.0}
                    ),
                },
            )

    secret_tok = "ultra-secret-matrix-token-must-never-appear-in-logs-or-csv"
    worker_http = httpx.AsyncClient(transport=MockWorkerTransport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)

    for idx in (1, 2, 3):
        await app.state.cluster_state.update_telemetry(
            Telemetry(
                worker_id=f"worker-{idx}",
                ip_address="127.0.0.1",
                port=8000 + idx,
                cpu_percent=12.0,
                memory_total_mb=4096.0,
                memory_used_mb=512.0,
                memory_percent=12.5,
                load_avg_1m=0.2,
                active_task_count=0,
            )
        )

    orig_arm = test_manager.arming_delay_sec
    orig_drain = test_manager.drain_timeout_sec
    test_manager.arming_delay_sec = 0.05
    test_manager.drain_timeout_sec = 0.5
    prompts_seen: list[str] = []

    def _confirm(msg: str) -> None:
        prompts_seen.append(msg)

    try:
        out_dir = tmp_path / "matrix_out"
        result: dict[str, Any] = await run_benchmark_matrix(
            scenario_name="one_slow_worker",
            controller_url="http://matrix-test",
            admin_token=secret_tok,
            repeats=1,
            base_seed=77,
            cooldown_s=0.02,
            drain_timeout_s=10.0,
            clients_override=2,
            duration_override=1.2,
            lambda_override=5.0,
            heavy_ratio_override=0.5,
            output_dir=out_dir,
            assume_yes=False,
            confirm_fn=_confirm,
            client_factory=lambda: httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://matrix-test",
            ),
        )

        assert len(prompts_seen) == 1
        assert len(result["runs"]) == 4
        assert [r["mode"] for r in result["runs"]] == ["milp", "round_robin", "round_robin", "milp"]
        assert result["identical_sequence_verified"] is True

        # Pair 0 (MILP vs RR) and Pair 1 (RR vs MILP) must send identical client sequences
        p0_m, p0_r, p1_r, p1_m = result["runs"]
        assert p0_m["seed"] == p0_r["seed"] == 77
        assert p1_r["seed"] == p1_m["seed"] == 177
        assert p0_m["per_client_sequences"] == p0_r["per_client_sequences"]
        assert p1_r["per_client_sequences"] == p1_m["per_client_sequences"]
        assert p0_m["requests"] == p0_r["requests"] >= 2
        assert p0_r["solver_call_count"] == 0 and p1_r["solver_call_count"] == 0
        assert p0_m["solver_call_count"] > 0 and p1_m["solver_call_count"] > 0

        json_file = Path(result["artifacts"]["json"])
        runs_csv = Path(result["artifacts"]["per_run_csv"])
        sum_csv = Path(result["artifacts"]["summary_csv"])
        assert json_file.is_file() and runs_csv.is_file() and sum_csv.is_file()

        with open(runs_csv, encoding="utf-8") as f:
            csv_rows = list(csv.DictReader(f))
        assert len(csv_rows) == 4
        assert all(row["sequence_matched_pair"] == "True" for row in csv_rows)

        # Ensure admin token never appears in stdout or saved files
        captured = capsys.readouterr()
        assert secret_tok not in captured.out
        assert secret_tok not in captured.err
        assert secret_tok not in json_file.read_text(encoding="utf-8")
        assert secret_tok not in runs_csv.read_text(encoding="utf-8")
        assert secret_tok not in sum_csv.read_text(encoding="utf-8")
    finally:
        test_manager.arming_delay_sec = orig_arm
        test_manager.drain_timeout_sec = orig_drain
        await test_manager.stop()
        end_test()
        await worker_http.aclose()
