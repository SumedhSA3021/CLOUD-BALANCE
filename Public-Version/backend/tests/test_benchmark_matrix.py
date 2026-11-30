"""Unit and Mocked-Cluster Tests for scripts/benchmark_matrix.py (Batch 5+6)."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts.benchmark_matrix import (
    BALANCE_METRICS_SPEC,
    INFO_METRICS_SPEC,
    METRICS_SPEC,
    SCENARIOS,
    _retry_get,
    _start_test_with_retry,
    build_abba_plan,
    compare_pair_field,
    compute_metric_stats,
    compute_pair_verdict,
    compute_stage_balance_verdict,
    evaluate_pair_validity,
    extract_log_metrics,
    load_completed_runs,
    load_summary_csv,
    parse_args,
    resolve_controller_and_token,
    run_benchmark_matrix,
    summarize_pair_requests,
    summarize_stage_runs,
    t_critical_95,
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


# ═══════════════════════════════════════════════════════════════════════════════
# Batch 6 Tests: fixed-task-count, HTTP retry, resume, request-count mismatch
# ═══════════════════════════════════════════════════════════════════════════════


class TestFixedTaskCountMode:
    """Tests for --tasks-per-client N fixed-count mode."""

    def test_parse_args_tasks_per_client(self) -> None:
        """CLI accepts positive --tasks-per-client and defaults to None."""
        args = parse_args(["--scenario", "equal_workers"])
        assert args.tasks_per_client is None

        args = parse_args(["--tasks-per-client", "50"])
        assert args.tasks_per_client == 50

        with pytest.raises(SystemExit):
            parse_args(["--tasks-per-client", "0"])

    @pytest.mark.asyncio
    async def test_fixed_task_count_identical_sequences_beyond_duration(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Fixed-task-count sends exact N tasks per client regardless of wall clock."""
        from app.api.admin import test_manager
        from app.core.config import Settings
        from app.main import create_app
        from app.models.schemas import Telemetry
        from app.schedulers.test_hooks import end_test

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
                        "execution_ms": 5.0 if is_heavy else 2.0,
                        "result": (
                            {"final_hash": "deadbeef", "iterations": 150000}
                            if is_heavy
                            else {"cgpa": 9.0}
                        ),
                    },
                )

        secret_tok = "fixed-count-test-token"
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
        try:
            out_dir = tmp_path / "ftc_out"
            # 10 tasks at lambda=8/s (~1.25s mean, > duration_override=0.6s wall clock).
            result = await run_benchmark_matrix(
                scenario_name="equal_workers",
                controller_url="http://ftc-test",
                admin_token=secret_tok,
                repeats=1,
                base_seed=42,
                cooldown_s=0.02,
                drain_timeout_s=10.0,
                clients_override=2,
                duration_override=0.6,
                lambda_override=8.0,
                heavy_ratio_override=0.5,
                output_dir=out_dir,
                assume_yes=True,
                tasks_per_client=10,
                client_factory=lambda: httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://ftc-test",
                ),
            )
            assert len(result["runs"]) == 4
            assert result["identical_sequence_verified"] is True
            for p_idx in (0, 1):
                r_a, r_b = result["runs"][p_idx * 2], result["runs"][p_idx * 2 + 1]
                assert r_a["client_sent_sum"] == 20
                assert r_b["client_sent_sum"] == 20
                assert r_a["requests"] == 20
                assert r_b["requests"] == 20
                assert r_a["per_client_sequences"] == r_b["per_client_sequences"]
            captured = capsys.readouterr()
            assert "diff=0" in captured.out
            assert "[MISMATCH]" not in captured.out
        finally:
            test_manager.arming_delay_sec = orig_arm
            test_manager.drain_timeout_sec = orig_drain
            await test_manager.stop()
            end_test()
            await worker_http.aclose()


class TestHttpRetry:
    """Tests for HTTP retry with backoff and partial save before failure."""

    @pytest.mark.asyncio
    async def test_retry_get_succeeds_after_transient_failure(self) -> None:
        """_retry_get retries on ReadTimeout and transient 503 then succeeds."""
        call_count = 0

        class FlakeyTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise httpx.ReadTimeout("simulated timeout")
                if call_count == 2:
                    return httpx.Response(503, json={"detail": "busy"})
                return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(
            transport=FlakeyTransport(), base_url="http://test"
        ) as client:
            resp = await _retry_get(
                client, "/test-endpoint", {}, max_retries=4, base_delay=0.01
            )
        assert resp.status_code == 200
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_retry_get_raises_after_exhaustion(self) -> None:
        """_retry_get raises after exhausting all retries."""

        class AlwaysTimeoutTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                raise httpx.ReadTimeout("persistent timeout")

        async with httpx.AsyncClient(
            transport=AlwaysTimeoutTransport(), base_url="http://test"
        ) as client:
            with pytest.raises(httpx.ReadTimeout):
                await _retry_get(client, "/failing", {}, max_retries=2, base_delay=0.01)

    @pytest.mark.asyncio
    async def test_partial_results_written_before_raising_on_solver_metrics_timeout(
        self,
        tmp_path: Path,
    ) -> None:
        """Persistent solver-metrics ReadTimeout saves completed runs before raising."""
        from app.api.admin import test_manager
        from app.core.config import Settings
        from app.main import create_app
        from app.models.schemas import Telemetry
        from app.schedulers.test_hooks import end_test

        class MockWorkerTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                payload = json.loads(request.content.decode("utf-8"))
                return httpx.Response(
                    200,
                    json={
                        "task_id": payload.get("task_id", "mock"),
                        "worker_id": "worker-1",
                        "status": "COMPLETED",
                        "queue_ms": 0.5,
                        "execution_ms": 2.0,
                        "result": {"cgpa": 9.0},
                    },
                )

        class TimeoutOnThirdSolverMetricsTransport(httpx.ASGITransport):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.solver_metric_gets = 0

            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.url.path == "/api/v1/control/solver-metrics" and request.method == "GET":
                    self.solver_metric_gets += 1
                    # Runs 0 & 1 succeed (calls 1 & 2); run 2 exhausts all retries.
                    if self.solver_metric_gets >= 3:
                        raise httpx.ReadTimeout("simulated GCP read timeout")
                return await super().handle_async_request(request)

        secret_tok = "partial-save-token"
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
        test_manager.drain_timeout_sec = 0.4
        out_dir = tmp_path / "partial_out"
        try:
            with pytest.raises(httpx.ReadTimeout):
                await run_benchmark_matrix(
                    scenario_name="equal_workers",
                    controller_url="http://partial-test",
                    admin_token=secret_tok,
                    repeats=1,
                    base_seed=42,
                    cooldown_s=0.01,
                    drain_timeout_s=8.0,
                    clients_override=1,
                    duration_override=0.6,
                    lambda_override=5.0,
                    output_dir=out_dir,
                    assume_yes=True,
                    http_retry_base_delay=0.01,
                    client_factory=lambda: httpx.AsyncClient(
                        transport=TimeoutOnThirdSolverMetricsTransport(app=app),
                        base_url="http://partial-test",
                    ),
                )

            saved_json = out_dir / "matrix_results.json"
            saved_csv = out_dir / "per_run_results.csv"
            assert saved_json.is_file()
            assert saved_csv.is_file()
            data = json.loads(saved_json.read_text(encoding="utf-8"))
            assert len(data["runs"]) == 2
            assert [(r["pair_idx"], r["mode"]) for r in data["runs"]] == [
                (0, "milp"),
                (0, "round_robin"),
            ]
        finally:
            test_manager.arming_delay_sec = orig_arm
            test_manager.drain_timeout_sec = orig_drain
            await test_manager.stop()
            end_test()
            await worker_http.aclose()


class TestResumeOption:
    """Tests for --resume skip-completed-runs logic."""

    def test_parse_args_resume_flag(self) -> None:
        """CLI accepts --resume flag."""
        args = parse_args(["--scenario", "equal_workers"])
        assert args.resume is False

        args = parse_args(["--resume"])
        assert args.resume is True

    def test_load_completed_runs_empty_dir(self, tmp_path: Path) -> None:
        """Empty output dir returns empty set."""
        assert load_completed_runs(tmp_path) == set()

    def test_load_completed_runs_parses_existing_csv(self, tmp_path: Path) -> None:
        """Loads (scenario, stage_id, block_idx, pair_idx, mode) from per_run CSV."""
        csv_path = tmp_path / "per_run_results.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(
                f,
                fieldnames=["scenario", "stage_id", "block_idx", "pair_idx", "mode"],
            )
            w.writeheader()
            w.writerow(
                {
                    "scenario": "equal_workers",
                    "stage_id": "equal_3w_30s",
                    "block_idx": "0",
                    "pair_idx": "0",
                    "mode": "milp",
                }
            )
            w.writerow(
                {
                    "scenario": "equal_workers",
                    "stage_id": "equal_3w_30s",
                    "block_idx": "0",
                    "pair_idx": "0",
                    "mode": "round_robin",
                }
            )
        completed = load_completed_runs(tmp_path)
        assert ("equal_workers", "equal_3w_30s", 0, 0, "milp") in completed
        assert ("equal_workers", "equal_3w_30s", 0, 0, "round_robin") in completed
        assert len(completed) == 2

    @pytest.mark.asyncio
    async def test_resume_skips_completed_runs_and_completes_matrix(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """--resume skips already-saved runs in output_dir and completes remaining ones."""
        from app.api.admin import test_manager
        from app.core.config import Settings
        from app.main import create_app
        from app.models.schemas import Telemetry
        from app.schedulers.test_hooks import end_test

        class MockWorkerTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                payload = json.loads(request.content.decode("utf-8"))
                return httpx.Response(
                    200,
                    json={
                        "task_id": payload.get("task_id", "mock"),
                        "worker_id": "worker-1",
                        "status": "COMPLETED",
                        "queue_ms": 0.5,
                        "execution_ms": 2.0,
                        "result": {"cgpa": 9.0},
                    },
                )

        starts_seen = 0

        class CountingTransport(httpx.ASGITransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal starts_seen
                if request.url.path == "/admin/test/start" and request.method == "POST":
                    starts_seen += 1
                return await super().handle_async_request(request)

        secret_tok = "resume-test-token"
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
        test_manager.drain_timeout_sec = 0.4
        out_dir = tmp_path / "resume_out"
        try:
            # First inject failure on run 2 so runs 0 and 1 are saved cleanly.
            class FailThirdTransport(httpx.ASGITransport):
                def __init__(self, **kwargs: Any) -> None:
                    super().__init__(**kwargs)
                    self.gets = 0

                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    if request.url.path == "/api/v1/control/solver-metrics":
                        self.gets += 1
                        if self.gets >= 3:
                            raise httpx.ReadTimeout("cut after 2 runs")
                    return await super().handle_async_request(request)

            with pytest.raises(httpx.ReadTimeout):
                await run_benchmark_matrix(
                    scenario_name="equal_workers",
                    controller_url="http://resume-test",
                    admin_token=secret_tok,
                    repeats=1,
                    base_seed=42,
                    cooldown_s=0.01,
                    drain_timeout_s=8.0,
                    clients_override=2,
                    duration_override=0.8,
                    lambda_override=5.0,
                    output_dir=out_dir,
                    assume_yes=True,
                    http_retry_base_delay=0.01,
                    client_factory=lambda: httpx.AsyncClient(
                        transport=FailThirdTransport(app=app),
                        base_url="http://resume-test",
                    ),
                )

            await _wait_until_manager_idle(test_manager)

            resumed = await run_benchmark_matrix(
                scenario_name="equal_workers",
                controller_url="http://resume-test",
                admin_token=secret_tok,
                repeats=1,
                base_seed=42,
                cooldown_s=0.01,
                drain_timeout_s=8.0,
                clients_override=2,
                duration_override=0.8,
                lambda_override=5.0,
                output_dir=out_dir,
                assume_yes=True,
                resume=True,
                http_retry_base_delay=0.01,
                client_factory=lambda: httpx.AsyncClient(
                    transport=CountingTransport(app=app),
                    base_url="http://resume-test",
                ),
            )

            assert starts_seen == 2
            assert len(resumed["runs"]) == 4
            assert [(r["pair_idx"], r["mode"]) for r in resumed["runs"]] == [
                (0, "milp"),
                (0, "round_robin"),
                (1, "round_robin"),
                (1, "milp"),
            ]
            assert resumed["identical_sequence_verified"] is True
            captured = capsys.readouterr()
            assert "RESUME" in captured.out
        finally:
            test_manager.arming_delay_sec = orig_arm
            test_manager.drain_timeout_sec = orig_drain
            await test_manager.stop()
            end_test()
            await worker_http.aclose()


async def _wait_until_manager_idle(test_manager: Any) -> None:
    import asyncio

    for _ in range(100):
        if str(test_manager.state.value) == "idle":
            return
        await asyncio.sleep(0.05)


class TestRequestCountMismatchDetection:
    """Tests for per-pair request count printing and mismatch > 0 flagging."""

    def test_summarize_pair_requests_flags_mismatch(self) -> None:
        """Paired runs with differing request counts flag mismatch > 0."""
        runs = [
            {
                "pair_idx": 4,
                "mode": "milp",
                "seed": 442,
                "requests": 253,
                "client_sent_sum": 253,
                "per_client_sequences": {"client-1": ["light", "heavy"]},
            },
            {
                "pair_idx": 4,
                "mode": "round_robin",
                "seed": 442,
                "requests": 218,
                "client_sent_sum": 218,
                "per_client_sequences": {"client-1": ["light"]},
            },
            {
                "pair_idx": 0,
                "mode": "milp",
                "seed": 42,
                "requests": 253,
                "client_sent_sum": 253,
                "per_client_sequences": {"client-1": ["light", "heavy"]},
            },
            {
                "pair_idx": 0,
                "mode": "round_robin",
                "seed": 42,
                "requests": 253,
                "client_sent_sum": 253,
                "per_client_sequences": {"client-1": ["light", "heavy"]},
            },
        ]
        checks = {c["pair_idx"]: c for c in summarize_pair_requests(runs)}
        assert checks[0]["requests_diff"] == 0
        assert checks[0]["mismatch"] is False
        assert checks[4]["requests_diff"] == 35
        assert checks[4]["sent_diff"] == 35
        assert checks[4]["mismatch"] is True

    def test_parse_args_does_not_accept_admin_token(self) -> None:
        """--admin-token is still rejected (existing behavior preserved)."""
        with pytest.raises(SystemExit):
            parse_args(["--admin-token", "should-not-exist"])

    @pytest.mark.asyncio
    async def test_start_test_with_retry_recovers_if_armed_after_timeout(self) -> None:
        """If POST /admin/test/start times out after controller armed, retry reuses active test."""

        class ArmedAfterTimeoutTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.url.path == "/admin/test/start" and request.method == "POST":
                    raise httpx.ReadTimeout("POST timed out after controller started")
                if request.url.path == "/test/status" and request.method == "GET":
                    return httpx.Response(
                        200,
                        json={
                            "state": "armed",
                            "test_id": "test-recovered1",
                            "mode": "milp",
                            "seed": 42,
                        },
                    )
                return httpx.Response(404)

        async with httpx.AsyncClient(
            transport=ArmedAfterTimeoutTransport(), base_url="http://test"
        ) as client:
            started = await _start_test_with_retry(
                client,
                {"Authorization": "Bearer x"},
                {"mode": "milp", "seed": 42},
                max_retries=3,
                base_delay=0.01,
            )
        assert started["test_id"] == "test-recovered1"


class TestLogDerivedSummaryMetrics:
    """Tests for test_log.csv per-test metrics added to benchmark_matrix summaries."""

    def test_metrics_spec_retains_existing_and_adds_six_new_metrics(self) -> None:
        """All 7 existing metrics (including RR-favorable ones) stay intact alongside 6 new ones."""
        keys = [m[0] for m in METRICS_SPEC]
        for expected in (
            "avg_ms",
            "p50_ms",
            "p95_ms",
            "goodput_rps",
            "rejection_rate_pct",
            "other_failed_rate_pct",
            "busy_time_stddev",
            "busy_time_cv",
            "cpu_spread_at_dispatch",
            "peak_cpu_at_dispatch",
            "peak_inflight",
            "inflight_spread",
            "heavy_count_spread",
        ):
            assert expected in keys

    def test_extract_log_metrics_computes_exact_values(self) -> None:
        """Verify ok-only busy_time_cv & heavy_count_spread and dispatch CPU/inflight metrics."""
        rows = [
            # worker-1: ok exec = 100 + 200 = 300; heavy ok = 2; cpu = [20, 40] avg 30; inf = [1, 3] avg 2
            {
                "assigned_worker": "worker-1",
                "task_type": "heavy",
                "status": "ok",
                "exec_ms": "100.0",
                "worker_cpu_pct_at_dispatch": "20.0",
                "worker_inflight_at_dispatch": "1",
            },
            {
                "assigned_worker": "worker-1",
                "task_type": "heavy",
                "status": "ok",
                "exec_ms": "200.0",
                "worker_cpu_pct_at_dispatch": "40.0",
                "worker_inflight_at_dispatch": "3",
            },
            # Rejected heavy on worker-1 must NOT add to ok busy_time or ok heavy_count_spread,
            # though dispatch-time peak_inflight/peak_cpu still sees inflight=6, cpu=70.
            {
                "assigned_worker": "worker-1",
                "task_type": "heavy",
                "status": "rejected_503",
                "exec_ms": "0.0",
                "worker_cpu_pct_at_dispatch": "70.0",
                "worker_inflight_at_dispatch": "6",
            },
            # worker-1 avg cpu = (20+40+70)/3 = 43.3333; avg inf = (1+3+6)/3 = 3.3333
            # worker-2: ok exec = 100; heavy ok = 0; cpu = [10, 10] avg 10; inf = [1, 1] avg 1
            {
                "assigned_worker": "worker-2",
                "task_type": "light",
                "status": "ok",
                "exec_ms": "50.0",
                "worker_cpu_pct_at_dispatch": "10.0",
                "worker_inflight_at_dispatch": "1",
            },
            {
                "assigned_worker": "worker-2",
                "task_type": "light",
                "status": "ok",
                "exec_ms": "50.0",
                "worker_cpu_pct_at_dispatch": "10.0",
                "worker_inflight_at_dispatch": "1",
            },
            # worker-3: ok exec = 200; heavy ok = 1; cpu = [20] avg 20; inf = [2] avg 2
            {
                "assigned_worker": "worker-3",
                "task_type": "heavy",
                "status": "ok",
                "exec_ms": "200.0",
                "worker_cpu_pct_at_dispatch": "20.0",
                "worker_inflight_at_dispatch": "2",
            },
        ]
        m = extract_log_metrics(rows)
        # worker ok busy sums = [300, 100, 200] -> mean = 200, pstdev = sqrt((10000+0+10000)/3) = 81.649658
        # cv = 81.649658 / 200 = 0.4082
        assert m["busy_time_cv"] == pytest.approx(0.4082, abs=1e-3)
        assert m["peak_cpu_at_dispatch"] == pytest.approx(70.0)
        assert m["cpu_spread_at_dispatch"] == pytest.approx(43.3333 - 10.0, abs=1e-2)
        assert m["peak_inflight"] == 6
        assert m["inflight_spread"] == pytest.approx(3.3333 - 1.0, abs=1e-2)
        assert m["heavy_count_spread"] == 2  # worker-1 has 2, worker-2 has 0, worker-3 has 1

    def test_extract_log_metrics_empty_safe(self) -> None:
        """Empty log rows safely return zeros for all 6 metrics."""
        m = extract_log_metrics([])
        assert m == {
            "busy_time_cv": 0.0,
            "cpu_spread_at_dispatch": 0.0,
            "peak_cpu_at_dispatch": 0.0,
            "peak_inflight": 0,
            "inflight_spread": 0.0,
            "heavy_count_spread": 0,
        }

    @pytest.mark.asyncio
    async def test_matrix_writes_six_log_metrics_to_csv_and_summary(
        self,
        tmp_path: Path,
    ) -> None:
        """End-to-end matrix populates the 6 log-derived metrics into runs & summary CSV."""
        from app.api.admin import test_manager

        class MockWorkerTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                payload = json.loads(request.content.decode("utf-8"))
                port = request.url.port or 8001
                is_heavy = payload.get("task_type") == "heavy"
                return httpx.Response(
                    200,
                    json={
                        "task_id": payload.get("task_id", "mock"),
                        "worker_id": f"worker-{port - 8000}",
                        "status": "COMPLETED",
                        "queue_ms": 0.5,
                        "execution_ms": 12.0 if is_heavy else 3.0,
                        "result": {"ok": True},
                    },
                )

        secret_tok = "log-metrics-secret-tok"
        worker_http = httpx.AsyncClient(transport=MockWorkerTransport())
        cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
        app = create_app(settings=cfg, worker_http_client=worker_http)
        for idx, cpu in ((1, 10.0), (2, 22.0), (3, 35.0)):
            await app.state.cluster_state.update_telemetry(
                Telemetry(
                    worker_id=f"worker-{idx}",
                    ip_address="127.0.0.1",
                    port=8000 + idx,
                    cpu_percent=cpu,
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
        try:
            out_dir = tmp_path / "log_metrics_out"
            result = await run_benchmark_matrix(
                scenario_name="equal_workers",
                controller_url="http://log-metrics-test",
                admin_token=secret_tok,
                repeats=1,
                base_seed=42,
                cooldown_s=0.02,
                drain_timeout_s=10.0,
                clients_override=2,
                duration_override=1.0,
                lambda_override=6.0,
                heavy_ratio_override=0.5,
                output_dir=out_dir,
                assume_yes=True,
                client_factory=lambda: httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://log-metrics-test",
                ),
            )

            summary_metrics = {r["metric"] for r in result["stage_summaries"]["equal_3w_30s"]}
            for key in (
                "busy_time_cv",
                "cpu_spread_at_dispatch",
                "peak_cpu_at_dispatch",
                "peak_inflight",
                "inflight_spread",
                "heavy_count_spread",
            ):
                assert key in summary_metrics
                assert key in result["runs"][0]

            assert result["runs"][0]["peak_cpu_at_dispatch"] >= 10.0
            assert result["runs"][0]["peak_inflight"] >= 1

            with open(Path(result["artifacts"]["summary_csv"]), encoding="utf-8") as f:
                csv_metrics = {row["metric"] for row in csv.DictReader(f)}
            assert {"busy_time_cv", "cpu_spread_at_dispatch", "heavy_count_spread"}.issubset(
                csv_metrics
            )

            # Check Phase 1 separated table titles, neutral note, and <3 valid pairs -> insufficient data
            assert result["stage_verdicts"]["equal_3w_30s"]["status"] == "insufficient data"
            assert result["stage_verdicts"]["equal_3w_30s"]["verdict"] is None
        finally:
            test_manager.arming_delay_sec = orig_arm
            test_manager.drain_timeout_sec = orig_drain
            await test_manager.stop()
            end_test()
            await worker_http.aclose()


class TestPhase1VerdictValidityAndCompat:
    """Phase 1 RED->GREEN tests: validity gate, fixed tie/verdict math, CIs, old CSV, tables."""

    def test_balance_and_info_specs_preserve_all_metrics(self) -> None:
        """Primary balance has exact 7 fields; informational keeps RR-relevant speed/reliability."""
        assert [k for k, _lbl, _lib in BALANCE_METRICS_SPEC] == [
            "cpu_stddev_mean",
            "cpu_peak_max",
            "cpu_imbalance_mean",
            "busy_time_cv",
            "heavy_count_spread",
            "task_count_spread",
            "max_queue_ms",
        ]
        info_keys = {k for k, _lbl, _lib in INFO_METRICS_SPEC}
        for required in (
            "avg_ms",
            "p95_ms",
            "rejected_503_count",
            "rejection_rate_pct",
            "failed",
            "goodput_rps",
            "throughput_rps",
        ):
            assert required in info_keys

    def test_t_critical_and_fixed_tie_winner_rules(self) -> None:
        """Verify Student-t 95% critical values and <2% relative / near-zero tie rules."""
        assert t_critical_95(1) == pytest.approx(12.7062, abs=1e-3)
        assert t_critical_95(2) == pytest.approx(4.3027, abs=1e-3)
        assert t_critical_95(4) == pytest.approx(2.7764, abs=1e-3)
        assert t_critical_95(10) == pytest.approx(2.2281, abs=1e-3)

        # Near zero -> Tie
        assert compare_pair_field(0.0, 0.0)["winner"] == "Tie"
        assert compare_pair_field(1e-8, 5e-8)["winner"] == "Tie"
        # Relative diff < 2% -> Tie (100 vs 101.5 -> 1.48% < 2%)
        tie_res = compare_pair_field(100.0, 101.5)
        assert tie_res["winner"] == "Tie"
        # Lower wins when >= 2% apart
        milp_win = compare_pair_field(90.0, 100.0)
        assert milp_win["winner"] == "MILP"
        assert milp_win["pct_diff"] == pytest.approx(-10.0)
        rr_win = compare_pair_field(110.0, 100.0)
        assert rr_win["winner"] == "RR"
        assert rr_win["pct_diff"] == pytest.approx(10.0)

    def test_pair_validity_gate_and_verdict_rules(self) -> None:
        """Validity checks light/heavy planned+sent & clients_seen; verdicts remain neutral."""

        def _run(
            pair_idx: int,
            mode: str,
            *,
            planned_l: int = 50,
            planned_h: int = 50,
            sent_l: int = 50,
            sent_h: int = 50,
            clients: int = 3,
            vals: dict[str, float] | None = None,
        ) -> dict[str, Any]:
            base = {
                "pair_idx": pair_idx,
                "seed": 42 + pair_idx * 100,
                "mode": mode,
                "planned_light": planned_l,
                "planned_heavy": planned_h,
                "sent_light": sent_l,
                "sent_heavy": sent_h,
                "clients_seen": clients,
                "cpu_stddev_mean": 10.0,
                "cpu_peak_max": 50.0,
                "cpu_imbalance_mean": 20.0,
                "busy_time_cv": 0.20,
                "heavy_count_spread": 4.0,
                "task_count_spread": 6.0,
                "max_queue_ms": 100.0,
            }
            if vals:
                base.update(vals)
            return base

        # Validity checks
        ok, reasons = evaluate_pair_validity(_run(0, "milp"), _run(0, "round_robin"))
        assert ok is True and reasons == []

        bad, reasons = evaluate_pair_validity(
            _run(0, "milp", sent_h=49), _run(0, "round_robin", sent_h=50)
        )
        assert bad is False and any("sent_heavy" in r for r in reasons)

        bad_c, reasons_c = evaluate_pair_validity(
            _run(0, "milp", clients=2), _run(0, "round_robin", clients=3)
        )
        assert bad_c is False and any("clients_seen" in r for r in reasons_c)

        # Pair verdict: RR wins 5 of 7 -> 'RR better balanced'
        pv_rr = compute_pair_verdict(
            _run(
                0,
                "milp",
                vals={
                    "cpu_stddev_mean": 15.0,
                    "cpu_peak_max": 70.0,
                    "cpu_imbalance_mean": 30.0,
                    "busy_time_cv": 0.30,
                    "heavy_count_spread": 8.0,
                },
            ),
            _run(0, "round_robin"),
        )
        assert pv_rr["verdict"] == "RR better balanced"
        assert pv_rr["rr_wins"] == 5 and pv_rr["milp_wins"] == 0

        # Fewer than 3 valid pairs -> 'insufficient data', no verdict
        two_valid_plus_one_invalid = [
            _run(0, "milp"),
            _run(0, "round_robin"),
            _run(1, "milp"),
            _run(1, "round_robin"),
            _run(2, "milp", sent_l=40),
            _run(2, "round_robin", sent_l=50),
        ]
        res_insuff = compute_stage_balance_verdict(two_valid_plus_one_invalid)
        assert res_insuff["valid_pair_count"] == 2
        assert res_insuff["invalid_pair_count"] == 1
        assert res_insuff["verdict"] is None
        assert res_insuff["status"] == "insufficient data"

        # 3 valid pairs where MILP wins >=4/7 -> 'MILP better balanced' with 95% t-CI
        three_valid_milp_wins = []
        for p in range(3):
            three_valid_milp_wins.append(
                _run(
                    p,
                    "milp",
                    vals={
                        "cpu_stddev_mean": 5.0 + p * 0.2,
                        "cpu_peak_max": 40.0 + p,
                        "cpu_imbalance_mean": 10.0 + p * 0.5,
                        "busy_time_cv": 0.10 + p * 0.01,
                        "heavy_count_spread": 2.0,
                    },
                )
            )
            three_valid_milp_wins.append(_run(p, "round_robin"))
        res_ok = compute_stage_balance_verdict(three_valid_milp_wins)
        assert res_ok["valid_pair_count"] == 3
        assert res_ok["verdict"] == "MILP better balanced"
        f_stat = res_ok["fields"]["cpu_stddev_mean"]
        assert f_stat["milp_ci95_low"] <= f_stat["milp_mean"] <= f_stat["milp_ci95_high"]
        assert f_stat["milp_pairs_won"] == 3

        # 3 valid pairs where neither reaches 4/7 -> 'No clear difference'
        three_valid_tie = []
        for p in range(3):
            three_valid_tie.append(
                _run(
                    p,
                    "milp",
                    vals={
                        "cpu_stddev_mean": 8.0,
                        "cpu_peak_max": 45.0,
                        "cpu_imbalance_mean": 25.0,
                        "busy_time_cv": 0.25,
                    },
                )
            )
            three_valid_tie.append(_run(p, "round_robin"))
        res_tie = compute_stage_balance_verdict(three_valid_tie)
        assert res_tie["valid_pair_count"] == 3
        assert res_tie["verdict"] == "No clear difference"

    def test_print_stage_tables_two_tables_and_neutral_notes(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Runner prints separate Balance (verdict) & Speed/reliability tables with neutral notes."""
        from scripts.benchmark_matrix import _print_stage_tables

        runs = []
        for p in range(3):
            runs.append(
                {
                    "pair_idx": p,
                    "seed": 42 + p * 100,
                    "mode": "milp",
                    "planned_light": 20,
                    "planned_heavy": 20,
                    "sent_light": 20,
                    "sent_heavy": 20,
                    "clients_seen": 3,
                    "cpu_stddev_mean": 12.0,
                    "cpu_peak_max": 60.0,
                    "cpu_imbalance_mean": 24.0,
                    "busy_time_cv": 0.25,
                    "heavy_count_spread": 5.0,
                    "task_count_spread": 6.0,
                    "max_queue_ms": 80.0,
                    "avg_ms": 120.0,
                    "p95_ms": 210.0,
                    "goodput_rps": 9.0,
                    "throughput_rps": 9.0,
                    "rejected_503_count": 0,
                    "rejection_rate_pct": 0.0,
                    "failed": 0,
                }
            )
            runs.append(
                {
                    "pair_idx": p,
                    "seed": 42 + p * 100,
                    "mode": "round_robin",
                    "planned_light": 20,
                    "planned_heavy": 20,
                    "sent_light": 20,
                    "sent_heavy": 20,
                    "clients_seen": 3,
                    "cpu_stddev_mean": 6.0,
                    "cpu_peak_max": 45.0,
                    "cpu_imbalance_mean": 12.0,
                    "busy_time_cv": 0.12,
                    "heavy_count_spread": 2.0,
                    "task_count_spread": 2.0,
                    "max_queue_ms": 40.0,
                    "avg_ms": 95.0,
                    "p95_ms": 170.0,
                    "goodput_rps": 9.5,
                    "throughput_rps": 9.5,
                    "rejected_503_count": 0,
                    "rejection_rate_pct": 0.0,
                    "failed": 0,
                }
            )
        summary_rows = summarize_stage_runs(runs)
        verdict_info = compute_stage_balance_verdict(runs)
        _print_stage_tables("equal_3w_30s", summary_rows, verdict_info)
        out = capsys.readouterr().out
        assert "Balance (verdict)" in out
        assert "Speed and reliability (informational, not part of balance verdict)" in out
        assert "MILP optimizes load balance, not latency." in out
        assert "RR better balanced" in out
        assert "not 7 independent signals" in out

    def test_old_csv_compatibility_without_new_columns(self, tmp_path: Path) -> None:
        """Legacy 18-col/25-col test_summary.csv missing Phase 1 cols parses without crashing."""
        legacy_csv = tmp_path / "legacy_summary.csv"
        cols_18 = [
            "test_id", "mode", "seed", "duration_s", "lambda_per_client", "heavy_ratio",
            "requests", "failed", "avg_ms", "p50_ms", "p95_ms", "max_ms", "max_queue_ms",
            "throughput_rps", "worker1_busy_ms", "worker2_busy_ms", "worker3_busy_ms",
            "busy_time_stddev",
        ]
        with open(legacy_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols_18)
            w.writeheader()
            w.writerow(
                {
                    "test_id": "t-old",
                    "mode": "milp",
                    "seed": "42",
                    "duration_s": "30",
                    "lambda_per_client": "3.0",
                    "heavy_ratio": "0.5",
                    "requests": "250",
                    "failed": "0",
                    "avg_ms": "120.0",
                    "p50_ms": "100.0",
                    "p95_ms": "220.0",
                    "max_ms": "400.0",
                    "max_queue_ms": "12.0",
                    "throughput_rps": "8.33",
                    "worker1_busy_ms": "1000.0",
                    "worker2_busy_ms": "1000.0",
                    "worker3_busy_ms": "1000.0",
                    "busy_time_stddev": "0.0",
                }
            )
        loaded = load_summary_csv(legacy_csv)
        assert len(loaded) == 1
        assert loaded[0]["avg_ms"] == 120.0
        assert loaded[0]["cpu_stddev_mean"] == 0.0
        assert loaded[0]["busy_time_cv"] == 0.0
        assert loaded[0]["tasks_w1"] == 0
