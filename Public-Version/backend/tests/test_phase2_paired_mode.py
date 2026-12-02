"""Phase 2 TDD Tests: Paired Controller Mode ('MILP vs RR'), State Reset, Cooldown, Abort, Verdict."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.logger import TEST_SUMMARY_COLUMNS, csv_logger
from app.core.paired_eval import (
    BALANCE_PRIMARY_FIELDS,
    build_frozen_client_schedule,
    compute_expected_paired_seconds,
    evaluate_paired_summaries,
)
from app.main import create_app
from app.models.schemas import Telemetry
from app.schedulers.ortools_milp import (
    get_fallback_call_count,
    get_solver_call_count,
)
from app.schedulers.test_hooks import end_test


def _make_worker_transport() -> httpx.AsyncBaseTransport:
    class _Transport(httpx.AsyncBaseTransport):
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
                    "queue_ms": 1.0,
                    "execution_ms": 12.0 if is_heavy else 3.0,
                    "result": {"ok": True},
                },
            )

    return _Transport()


async def _seed_idle_workers(app: Any, cpu_pct: float = 5.0, queue_len: int = 0) -> None:
    for idx in (1, 2, 3):
        await app.state.cluster_state.update_telemetry(
            Telemetry(
                worker_id=f"worker-{idx}",
                ip_address="127.0.0.1",
                port=8000 + idx,
                cpu_percent=cpu_pct,
                memory_total_mb=4096.0,
                memory_used_mb=512.0,
                memory_percent=12.5,
                load_avg_1m=0.1,
                active_task_count=0,
                queue_length=queue_len,
            )
        )


def test_summary_columns_append_pair_metadata_at_end() -> None:
    """Phase 2 appends pair_id, pair_index, phase_order at [37..39] without touching [0..36]."""
    assert len(TEST_SUMMARY_COLUMNS) == 40
    assert TEST_SUMMARY_COLUMNS[24] == "milp_fallback_count"
    assert TEST_SUMMARY_COLUMNS[25:37] == [
        "cpu_stddev_mean",
        "cpu_peak_max",
        "cpu_imbalance_mean",
        "busy_time_cv",
        "heavy_count_spread",
        "task_count_spread",
        "tasks_w1",
        "tasks_w2",
        "tasks_w3",
        "heavy_w1",
        "heavy_w2",
        "heavy_w3",
    ]
    assert TEST_SUMMARY_COLUMNS[37:] == ["pair_id", "pair_index", "phase_order"]


def test_frozen_schedule_deterministic_and_expected_time_calc() -> None:
    """Server-owned frozen schedule is identical for same (seed, client_id) and differs by client."""
    s1 = build_frozen_client_schedule(
        seed=42, client_id="client-1", duration_s=10.0, lambda_per_client=3.0, heavy_ratio=0.5
    )
    s2 = build_frozen_client_schedule(
        seed=42, client_id="client-1", duration_s=10.0, lambda_per_client=3.0, heavy_ratio=0.5
    )
    s_other = build_frozen_client_schedule(
        seed=42, client_id="client-2", duration_s=10.0, lambda_per_client=3.0, heavy_ratio=0.5
    )
    assert s1 == s2
    assert len(s1) > 0
    assert s1 != s_other
    assert all(item["task_type"] in ("light", "heavy") for item in s1)
    assert all(item["offset_ms"] >= 0 for item in s1)

    est = compute_expected_paired_seconds(
        duration_s=30.0, cooldown_s=30.0, repeats=3, arming_delay_sec=5.0
    )
    # 6 phases * (5 + 30) + 5 cooldowns * 30 = 210 + 150 = 360s minimum
    assert est >= 360.0


def test_evaluate_paired_summaries_validity_abort_and_verdict() -> None:
    """Paired evaluator enforces validity gate, excludes aborted pairs, and applies fixed 7-field verdict."""
    assert list(BALANCE_PRIMARY_FIELDS) == [
        "cpu_stddev_mean",
        "cpu_peak_max",
        "cpu_imbalance_mean",
        "busy_time_cv",
        "heavy_count_spread",
        "task_count_spread",
        "max_queue_ms",
    ]

    def _row(
        pair_id: str,
        pair_index: int,
        phase_order: str,
        mode: str,
        *,
        requests: int = 60,
        clients_seen: int = 2,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "test_id": f"{pair_id}-p{pair_index}-{mode}",
            "mode": mode,
            "seed": str(42 + pair_index * 100),
            "duration_s": "30",
            "lambda_per_client": "3.0",
            "heavy_ratio": "0.5",
            "requests": str(requests),
            "failed": "0",
            "avg_ms": "120.0",
            "p50_ms": "110.0",
            "p95_ms": "210.0",
            "max_ms": "300.0",
            "max_queue_ms": "50.0",
            "throughput_rps": "2.0",
            "worker1_busy_ms": "1000.0",
            "worker2_busy_ms": "1000.0",
            "worker3_busy_ms": "1000.0",
            "busy_time_stddev": "50.0",
            "clients_seen": str(clients_seen),
            "ok_count": str(requests),
            "rejected_503_count": "0",
            "other_failed_count": "0",
            "rejection_rate_pct": "0.0",
            "goodput_rps": "2.0",
            "milp_fallback_count": "0",
            "cpu_stddev_mean": "8.0",
            "cpu_peak_max": "55.0",
            "cpu_imbalance_mean": "16.0",
            "busy_time_cv": "0.20",
            "heavy_count_spread": "4",
            "task_count_spread": "4",
            "tasks_w1": "20",
            "tasks_w2": "20",
            "tasks_w3": "20",
            "heavy_w1": "10",
            "heavy_w2": "10",
            "heavy_w3": "10",
            "pair_id": pair_id,
            "pair_index": str(pair_index),
            "phase_order": phase_order,
        }
        if overrides:
            base.update({k: str(v) for k, v in overrides.items()})
        return base

    # Build 3 valid pairs where RR wins 5/7 + 1 aborted pair
    rows: list[dict[str, Any]] = []
    for pidx in range(3):
        order = "milp_first" if pidx % 2 == 0 else "rr_first"
        rows.append(
            _row(
                "pair-demo",
                pidx,
                order,
                "milp",
                overrides={
                    "cpu_stddev_mean": 14.0 + pidx,
                    "cpu_peak_max": 70.0 + pidx,
                    "cpu_imbalance_mean": 28.0 + pidx,
                    "busy_time_cv": 0.35,
                    "heavy_count_spread": 8,
                },
            )
        )
        rows.append(_row("pair-demo", pidx, order, "round_robin"))
    # Partial aborted pair 3 (only milp phase finished)
    rows.append(_row("pair-demo", 3, "rr_first", "milp"))

    res = evaluate_paired_summaries(
        rows,
        pair_id="pair-demo",
        aborted_pairs_by_id={"pair-demo": {3}},
    )
    assert res["pair_id"] == "pair-demo"
    assert res["valid_pair_count"] == 3
    assert res["invalid_pair_count"] == 1
    assert res["verdict"] == "RR better balanced"
    assert res["latency_note"] == "MILP optimizes load balance, not latency."
    assert any(p["pair_index"] == 3 and p["valid"] is False for p in res["pairs"])


@pytest.mark.asyncio
async def test_paired_controller_full_cycle_state_reset_cooldown_and_no_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paired mode replays frozen schedule across phases, resets state, enforces cooldown, appends CSV cols."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod
    from app.api.admin import test_manager
    from app.core.live_stats import live_dispatch_tracker

    log_path = tmp_path / "test_log.csv"
    sum_path = tmp_path / "test_summary.csv"
    samples_path = tmp_path / "worker_samples.csv"
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)
    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path

    secret_tok = "phase2-paired-secret-tok"
    worker_http = httpx.AsyncClient(transport=_make_worker_transport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    await _seed_idle_workers(app, cpu_pct=5.0, queue_len=0)

    orig_arm = test_manager.arming_delay_sec
    orig_drain = test_manager.drain_timeout_sec
    orig_sample = test_manager.sample_interval_sec
    test_manager.arming_delay_sec = 0.08
    test_manager.drain_timeout_sec = 1.0
    test_manager.sample_interval_sec = 0.1
    try:
        headers = {"Authorization": f"Bearer {secret_tok}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://paired-test"
        ) as client:
            # Register 1 ready client before arming
            r0 = await client.get("/test/status?client_id=client-a&sync=1")
            assert r0.status_code == 200

            # Start paired run with 1 repeat (2 phases: milp -> cooldown -> round_robin)
            start_resp = await client.post(
                "/admin/test/paired/start",
                headers=headers,
                json={
                    "duration_s": 0.45,
                    "cooldown_s": 0.2,
                    "order": "milp_first",
                    "repeats": 1,
                    "lambda_per_client": 6.0,
                    "heavy_ratio": 0.5,
                    "seed": 42,
                    "load_source": "external",
                    "idle_cpu_threshold_pct": 10.0,
                    "cooldown_timeout_sec": 2.0,
                },
            )
            assert start_resp.status_code == 200
            st_init = start_resp.json()
            assert st_init["test_mode"] == "paired"
            pair_id = st_init["pair_id"]
            assert pair_id and pair_id.startswith("pair-")

            # Concurrent start must return 409
            dup = await client.post(
                "/admin/test/paired/start",
                headers=headers,
                json={"duration_s": 0.5, "cooldown_s": 0.1, "repeats": 1},
            )
            assert dup.status_code == 409

            # Fetch frozen schedule for Phase 1
            plan1 = (await client.get("/test/plan?client_id=client-a")).json()
            assert plan1["paired"] is True
            assert plan1["pair_id"] == pair_id
            assert plan1["mode"] == "milp"
            sched1 = plan1["schedule"]
            assert len(sched1) >= 1

            # Wait for RUNNING Phase 1, dispatch frozen schedule
            saw_states: list[str] = []
            plan2_sched: list[dict[str, Any]] | None = None
            cooldown_409_verified = False
            phase1_dispatched = False
            phase2_dispatched = False
            deadline = asyncio.get_running_loop().time() + 12.0
            while asyncio.get_running_loop().time() < deadline:
                st = (await client.get("/test/status?client_id=client-a&sync=1")).json()
                s_name = st["state"]
                if not saw_states or saw_states[-1] != s_name:
                    saw_states.append(s_name)
                if s_name == "running" and st.get("phase_index") == 0 and not phase1_dispatched:
                    phase1_dispatched = True
                    for item in sched1:
                        resp = await client.post(
                            "/tasks",
                            json={"client_id": "client-a", "task_type": item["task_type"]},
                        )
                        assert resp.status_code == 200
                    assert get_solver_call_count() >= len(sched1)
                elif s_name == "cooldown" and not cooldown_409_verified:
                    cooldown_409_verified = True
                    # Tasks sent during cooldown must be rejected with 409 (no phase overlap)
                    c409 = await client.post(
                        "/tasks", json={"client_id": "client-a", "task_type": "light"}
                    )
                    assert c409.status_code == 409
                    # Per-phase state reset verified during cooldown
                    assert get_solver_call_count() == 0
                    assert get_fallback_call_count() == 0
                    assert live_dispatch_tracker.get_current_test_totals() == {
                        "worker-1": 0,
                        "worker-2": 0,
                        "worker-3": 0,
                    }
                elif s_name in ("armed", "running") and st.get("phase_index") == 1 and plan2_sched is None:
                    plan2 = (await client.get("/test/plan?client_id=client-a")).json()
                    assert plan2["mode"] == "round_robin"
                    plan2_sched = plan2["schedule"]
                if s_name == "running" and st.get("phase_index") == 1 and not phase2_dispatched:
                    phase2_dispatched = True
                    assert plan2_sched == sched1
                    for item in plan2_sched:
                        resp = await client.post(
                            "/tasks",
                            json={"client_id": "client-a", "task_type": item["task_type"]},
                        )
                        assert resp.status_code == 200
                if s_name == "idle" and phase2_dispatched:
                    break
                await asyncio.sleep(0.04)

            assert phase1_dispatched and phase2_dispatched
            assert cooldown_409_verified
            assert "cooldown" in saw_states
            assert plan2_sched == sched1

            # Verify CSV has 40 cols with pair_id, pair_index, phase_order populated
            csv_logger.flush()
            with open(sum_path, encoding="utf-8") as f:
                reader = csv.DictReader(f)
                assert reader.fieldnames == TEST_SUMMARY_COLUMNS
                rows = list(reader)
            assert len(rows) == 2
            assert {r["pair_id"] for r in rows} == {pair_id}
            assert {r["pair_index"] for r in rows} == {"0"}
            assert {r["phase_order"] for r in rows} == {"milp_first"}
            assert {r["mode"] for r in rows} == {"milp", "round_robin"}

            # Verify /admin/test/paired/results returns 1 valid pair (<3 -> insufficient data)
            pr_resp = await client.get(f"/admin/test/paired/results?pair_id={pair_id}", headers=headers)
            assert pr_resp.status_code == 200
            pr = pr_resp.json()
            assert pr["valid_pair_count"] == 1
            assert pr["invalid_pair_count"] == 0
            assert pr["status"] == "insufficient data"
            assert pr["verdict"] is None
    finally:
        test_manager.arming_delay_sec = orig_arm
        test_manager.drain_timeout_sec = orig_drain
        test_manager.sample_interval_sec = orig_sample
        await test_manager.stop()
        end_test()
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_paired_clean_abort_marks_partial_pair_invalid_and_leaves_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aborting a paired run mid-execution marks partial pairs invalid and returns cluster to idle."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod
    from app.api.admin import test_manager

    log_path = tmp_path / "abort_log.csv"
    sum_path = tmp_path / "abort_summary.csv"
    samples_path = tmp_path / "abort_samples.csv"
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)
    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path

    secret_tok = "phase2-abort-secret-tok"
    worker_http = httpx.AsyncClient(transport=_make_worker_transport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    await _seed_idle_workers(app, cpu_pct=4.0, queue_len=0)

    orig_arm = test_manager.arming_delay_sec
    orig_drain = test_manager.drain_timeout_sec
    test_manager.arming_delay_sec = 0.05
    test_manager.drain_timeout_sec = 0.5
    try:
        headers = {"Authorization": f"Bearer {secret_tok}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://abort-test"
        ) as client:
            started = (
                await client.post(
                    "/admin/test/paired/start",
                    headers=headers,
                    json={
                        "duration_s": 5.0,
                        "cooldown_s": 5.0,
                        "order": "alternate",
                        "repeats": 2,
                        "lambda_per_client": 3.0,
                        "heavy_ratio": 0.5,
                        "seed": 77,
                    },
                )
            ).json()
            pair_id = started["pair_id"]

            # Wait briefly until RUNNING phase 0, then abort via /admin/test/stop
            for _ in range(40):
                st = (await client.get("/test/status")).json()
                if st["state"] == "running":
                    break
                await asyncio.sleep(0.02)

            stop_resp = await client.post("/admin/test/stop", headers=headers)
            assert stop_resp.status_code == 200
            assert stop_resp.json()["state"] == "idle"

            # Cluster must remain idle and partial pair marked invalid
            st_after = (await client.get("/test/status")).json()
            assert st_after["state"] == "idle"
            pr = (
                await client.get(f"/admin/test/paired/results?pair_id={pair_id}", headers=headers)
            ).json()
            assert pr["aborted"] is True
            assert pr["valid_pair_count"] == 0
            assert pr["verdict"] is None
            assert all(not p["valid"] for p in pr["pairs"])

            # Verify no duplicate summary rows for any test_id after abort
            with open(sum_path, encoding="utf-8") as f:
                srows = list(csv.DictReader(f))
            tids = [r["test_id"] for r in srows]
            assert len(tids) == len(set(tids)), f"Duplicate summary rows after abort: {tids}"

            # Reset stats must also clear _aborted_pairs_by_id so stale aborted pairs don't persist
            reset_resp = await client.post("/admin/stats/reset", headers=headers)
            assert reset_resp.status_code == 200
            pr_after_reset = (await client.get("/admin/test/paired/results", headers=headers)).json()
            assert pr_after_reset["pair_id"] is None
            assert pr_after_reset["status"] == "no_paired_runs"
    finally:
        test_manager.arming_delay_sec = orig_arm
        test_manager.drain_timeout_sec = orig_drain
        await test_manager.stop()
        end_test()
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_single_mode_milp_and_rr_regression_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'MILP and RR' single-run mode keeps exact existing behaviour with blank pair columns."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod
    from app.api.admin import test_manager

    log_path = tmp_path / "single_log.csv"
    sum_path = tmp_path / "single_summary.csv"
    samples_path = tmp_path / "single_samples.csv"
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)
    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path

    secret_tok = "phase2-single-secret-tok"
    worker_http = httpx.AsyncClient(transport=_make_worker_transport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    await _seed_idle_workers(app, cpu_pct=5.0, queue_len=0)

    orig_arm = test_manager.arming_delay_sec
    orig_drain = test_manager.drain_timeout_sec
    test_manager.arming_delay_sec = 0.05
    test_manager.drain_timeout_sec = 0.5
    try:
        headers = {"Authorization": f"Bearer {secret_tok}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://single-test"
        ) as client:
            resp = await client.post(
                "/admin/test/start",
                headers=headers,
                json={
                    "mode": "round_robin",
                    "duration_s": 0.25,
                    "lambda_per_client": 3.0,
                    "heavy_ratio": 0.3,
                    "seed": 42,
                    "load_source": "external",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["mode"] == "round_robin"
            assert data.get("pair_id") is None

            for _ in range(50):
                st = (await client.get("/test/status")).json()
                if st["state"] == "idle":
                    break
                await asyncio.sleep(0.05)

            csv_logger.flush()
            with open(sum_path, encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            assert len(rows) == 1
            assert rows[0]["pair_id"] == ""
            assert rows[0]["pair_index"] == ""
            assert rows[0]["phase_order"] == ""
    finally:
        test_manager.arming_delay_sec = orig_arm
        test_manager.drain_timeout_sec = orig_drain
        await test_manager.stop()
        end_test()
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_paired_cooldown_waits_for_cpu_below_threshold_and_respects_timeout() -> None:
    """Cooldown waits >= C sec AND until worker CPU <= threshold (or bounded timeout)."""
    from app.api.admin import test_manager
    from app.core.paired_eval import PairedTestPlan

    secret_tok = "phase2-cd-secret-tok"
    worker_http = httpx.AsyncClient(transport=_make_worker_transport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    try:
        # Start with hot worker (45% > 10% threshold)
        await _seed_idle_workers(app, cpu_pct=45.0, queue_len=0)
        plan = PairedTestPlan.create(
            duration_s=1.0,
            cooldown_s=0.1,
            order="alternate",
            repeats=2,
            lambda_per_client=3.0,
            heavy_ratio=0.5,
            base_seed=42,
            load_source="external",
            arming_delay_sec=0.05,
            idle_cpu_threshold_pct=10.0,
            cooldown_timeout_sec=0.35,
        )
        # Verify alternate ordering: pair 0 = milp_first, pair 1 = rr_first
        assert [p.mode for p in plan.phases] == ["milp", "round_robin", "round_robin", "milp"]
        assert [p.phase_order for p in plan.phases] == [
            "milp_first",
            "milp_first",
            "rr_first",
            "rr_first",
        ]

        # Hot worker hits cooldown timeout cleanly without hanging
        await test_manager._run_cooldown_wait(app, plan)
        assert len(plan.cooldown_warnings) == 1
        assert "Cooldown timeout" in plan.cooldown_warnings[0]

        # Now cool workers to 5% (<= 10%) -> cooldown finishes without warning
        await _seed_idle_workers(app, cpu_pct=5.0, queue_len=0)
        plan2 = PairedTestPlan.create(
            duration_s=1.0,
            cooldown_s=0.05,
            order="rr_first",
            repeats=1,
            lambda_per_client=3.0,
            heavy_ratio=0.5,
            base_seed=42,
            load_source="external",
            arming_delay_sec=0.05,
            idle_cpu_threshold_pct=10.0,
            cooldown_timeout_sec=2.0,
        )
        assert [p.mode for p in plan2.phases] == ["round_robin", "milp"]
        await test_manager._run_cooldown_wait(app, plan2)
        assert plan2.cooldown_warnings == []
    finally:
        test_manager._reset_to_idle()
        end_test()
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_paired_finalization_no_duplicate_summary_on_concurrent_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sealing inside _finalize_phase_summary_only prevents _finalize_async from writing a duplicate row."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod
    from app.api.admin import TestState, test_manager
    from app.core.paired_eval import PairedTestPlan

    log_path = tmp_path / "test_log.csv"
    summary_path = tmp_path / "test_summary.csv"
    samples_path = tmp_path / "worker_samples.csv"
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", summary_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", summary_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)

    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path
    try:
        plan = PairedTestPlan.create(
            duration_s=1.0,
            cooldown_s=0.05,
            order="milp_first",
            repeats=1,
            lambda_per_client=2.0,
            heavy_ratio=0.5,
            base_seed=42,
            load_source="external",
            arming_delay_sec=0.05,
            idle_cpu_threshold_pct=10.0,
            cooldown_timeout_sec=1.0,
        )
        phase0 = plan.phases[0]
        test_manager.state = TestState.DRAINING
        test_manager.test_mode = "paired"
        test_manager._paired_plan = plan
        test_manager._active_phase = phase0
        test_manager.test_id = phase0.test_id
        test_manager.mode = phase0.mode
        test_manager.seed = phase0.seed
        test_manager.duration_s = plan.duration_s
        test_manager.lambda_per_client = plan.lambda_per_client
        test_manager.heavy_ratio = plan.heavy_ratio

        await test_manager._finalize_phase_summary_only(phase0, plan)
        assert test_manager.test_id is None
        assert test_manager.is_test_sealed(phase0.test_id)

        # Even if stop() forces test_id back and invokes _finalize_async, sealed guard blocks duplicate
        test_manager.test_id = phase0.test_id
        await test_manager._finalize_async()

        with open(summary_path, encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r["test_id"] == phase0.test_id]
        assert len(rows) == 1, f"Expected exactly 1 summary row, got {len(rows)}"
    finally:
        test_manager._reset_to_idle()
        end_test()
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv


def test_fixed_uniform_schedule_exact_counts_spacing_and_determinism() -> None:
    """build_fixed_uniform_schedule yields exact task count, exact heavy/light split, uniform staggered offsets."""
    from app.core.simulator import build_fixed_uniform_schedule

    sched_a = build_fixed_uniform_schedule(
        duration_s=30.0,
        lambda_rate=3.0,
        heavy_ratio=0.5,
        seed=42,
        client_no=1,
        num_clients=3,
    )
    sched_b = build_fixed_uniform_schedule(
        duration_s=30.0,
        lambda_rate=3.0,
        heavy_ratio=0.5,
        seed=42,
        client_no=1,
        num_clients=3,
    )
    sched_c2 = build_fixed_uniform_schedule(
        duration_s=30.0,
        lambda_rate=3.0,
        heavy_ratio=0.5,
        seed=42,
        client_no=2,
        num_clients=3,
    )
    assert sched_a == sched_b
    assert len(sched_a) == 90
    assert sum(1 for _, t in sched_a if t == "heavy") == 45
    assert sum(1 for _, t in sched_a if t == "light") == 45
    # All timestamps strictly inside [0, duration_s) and strictly increasing
    offsets = [ts for ts, _ in sched_a]
    assert offsets[0] >= 0.0
    assert offsets[-1] < 30.0
    assert all(offsets[i] < offsets[i + 1] for i in range(len(offsets) - 1))
    # Client 2 is staggered after Client 1 on the same step
    assert sched_c2[0][0] > sched_a[0][0]


@pytest.mark.asyncio
async def test_paired_default_server_side_fixed_workload_exact_parity_and_rejects_external_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default MILP vs RR runs fixed 3-sim-client workload, rejects external 409, and yields 3/3 valid pairs."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod
    from app.api.admin import StartPairedTestRequest, test_manager

    # Default schema values match standard paired configuration
    default_req = StartPairedTestRequest()
    assert default_req.load_source == "simulator"
    assert default_req.cooldown_s == 20.0
    assert default_req.duration_s == 30.0
    assert default_req.lambda_per_client == 3.0
    assert default_req.heavy_ratio == 0.5
    assert default_req.repeats == 3

    log_path = tmp_path / "sim_paired_log.csv"
    sum_path = tmp_path / "sim_paired_summary.csv"
    samples_path = tmp_path / "sim_paired_samples.csv"
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)
    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path

    # Capture worker payloads to assert identical intensity across MILP and RR
    seen_payloads: list[dict[str, Any]] = []

    def _capture_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "task_id": body.get("task_id", "tsk"),
                "task_type": body.get("task_type", "light"),
                "queue_wait_ms": 1.0,
                "execution_ms": 2.0,
                "result": {"ok": True},
            },
        )

    secret_tok = "phase2b-sim-secret-tok"
    worker_http = httpx.AsyncClient(transport=httpx.MockTransport(_capture_handler))
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    await _seed_idle_workers(app, cpu_pct=4.0, queue_len=0)

    orig_arm = test_manager.arming_delay_sec
    orig_drain = test_manager.drain_timeout_sec
    orig_sample = test_manager.sample_interval_sec
    test_manager.arming_delay_sec = 0.05
    test_manager.drain_timeout_sec = 2.0
    test_manager.sample_interval_sec = 0.1
    try:
        headers = {"Authorization": f"Bearer {secret_tok}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sim-paired-test"
        ) as client:
            # Start paired run WITHOUT load_source (defaults to server-side fixed simulator)
            start_resp = await client.post(
                "/admin/test/paired/start",
                headers=headers,
                json={
                    "duration_s": 0.4,
                    "cooldown_s": 0.05,
                    "order": "alternate",
                    "repeats": 3,
                    "lambda_per_client": 5.0,  # round(0.4 * 5.0) = 2 tasks/client * 3 = 6 tasks/phase
                    "heavy_ratio": 0.5,        # exact 1 heavy + 1 light per client = 3 heavy + 3 light/phase
                    "seed": 42,
                    "idle_cpu_threshold_pct": 10.0,
                    "cooldown_timeout_sec": 2.0,
                },
            )
            assert start_resp.status_code == 200
            st0 = start_resp.json()
            assert st0["load_source"] == "simulator"
            pair_id = st0["pair_id"]

            external_409_seen = False
            deadline = asyncio.get_running_loop().time() + 15.0
            while asyncio.get_running_loop().time() < deadline:
                st = (await client.get("/test/status")).json()
                if st["state"] == "running" and not external_409_seen:
                    ext = await client.post(
                        "/tasks",
                        json={"client_id": "stray-browser", "task_type": "light"},
                    )
                    assert ext.status_code == 409
                    external_409_seen = True
                if st["state"] == "idle":
                    break
                await asyncio.sleep(0.02)

            assert external_409_seen, "Expected external POST /tasks to return 409 during simulator paired run"

            pr = (
                await client.get(f"/admin/test/paired/results?pair_id={pair_id}", headers=headers)
            ).json()
            assert pr["valid_pair_count"] == 3, f"Expected 3/3 valid pairs, got {pr}"
            assert pr["invalid_pair_count"] == 0
            assert pr["status"] == "evaluated"
            assert pr["verdict"] in {
                "MILP better balanced",
                "RR better balanced",
                "No clear difference",
            }

            with open(sum_path, encoding="utf-8") as f:
                srows = list(csv.DictReader(f))
            assert len(srows) == 6
            for row in srows:
                assert int(row["requests"]) == 6
                assert int(row["clients_seen"]) == 3

            # Verify identical heavy/light payload intensities sent to workers
            heavy_payloads = [p["payload"] for p in seen_payloads if p["task_type"] == "heavy"]
            light_payloads = [p["payload"] for p in seen_payloads if p["task_type"] == "light"]
            assert len(heavy_payloads) == 18  # 3 heavy/phase * 6 phases
            assert len(light_payloads) == 18  # 3 light/phase * 6 phases
            assert all(hp.get("iterations") == 150000 for hp in heavy_payloads)
            assert all(len(lp.get("courses", [])) == 4 for lp in light_payloads)
    finally:
        test_manager.arming_delay_sec = orig_arm
        test_manager.drain_timeout_sec = orig_drain
        test_manager.sample_interval_sec = orig_sample
        await test_manager.stop()
        end_test()
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_download_stats_scope_separates_single_and_paired_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /admin/stats/download supports scope='single' and scope='paired' filtering."""
    import app.api.admin as admin_mod
    import app.core.logger as logger_mod

    log_path = tmp_path / "scoped_log.csv"
    sum_path = tmp_path / "scoped_summary.csv"
    samples_path = tmp_path / "scoped_samples.csv"
    monkeypatch.setattr(logger_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(logger_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(logger_mod, "WORKER_SAMPLES_PATH", samples_path)
    monkeypatch.setattr(admin_mod, "TEST_LOG_PATH", log_path)
    monkeypatch.setattr(admin_mod, "TEST_SUMMARY_PATH", sum_path)
    monkeypatch.setattr(admin_mod, "WORKER_SAMPLES_PATH", samples_path)

    orig_log_csv = logger_mod.csv_logger._path
    orig_sample_csv = logger_mod.sample_logger._path
    logger_mod.csv_logger._path = log_path
    logger_mod.csv_logger._log_path = log_path
    logger_mod.sample_logger._path = samples_path
    logger_mod.sample_logger._samples_path = samples_path

    def _summary_row(
        test_id: str,
        mode: str,
        pair_id: str = "",
        pair_index: str = "",
        phase_order: str = "",
    ) -> dict[str, str]:
        row = {col: "0" for col in TEST_SUMMARY_COLUMNS}
        row["test_id"] = test_id
        row["mode"] = mode
        row["pair_id"] = pair_id
        row["pair_index"] = pair_index
        row["phase_order"] = phase_order
        return row

    secret_tok = "phase2-scope-download-secret"
    worker_http = httpx.AsyncClient(transport=_make_worker_transport())
    cfg = Settings(local_mode=True, seed_demo_workers=False, admin_token=secret_tok)
    app = create_app(settings=cfg, worker_http_client=worker_http)
    headers = {"Authorization": f"Bearer {secret_tok}"}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://scope-download-test"
        ) as client:
            # Verify missing summary file is initialized cleanly with header under scope filter
            missing_resp = await client.get(
                "/admin/stats/download?file=log&scope=paired",
                headers=headers,
            )
            assert missing_resp.status_code == 200
            assert 'filename="test_log.csv"' in missing_resp.headers.get("content-disposition", "")
            assert sum_path.exists()
            missing_reader = csv.DictReader(missing_resp.text.splitlines())
            assert missing_reader.fieldnames == TEST_SUMMARY_COLUMNS
            assert list(missing_reader) == []

            # Populate mixed single (pair_id="") and paired (pair_id="pair-x") rows
            seeded_rows = [
                _summary_row("single-milp-1", "milp", pair_id=""),
                _summary_row("single-rr-1", "round_robin", pair_id=""),
                _summary_row(
                    "pair-x-p0-milp",
                    "milp",
                    pair_id="pair-x",
                    pair_index="0",
                    phase_order="milp_first",
                ),
                _summary_row(
                    "pair-x-p0-rr",
                    "round_robin",
                    pair_id="pair-x",
                    pair_index="0",
                    phase_order="milp_first",
                ),
            ]
            with open(sum_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=TEST_SUMMARY_COLUMNS)
                writer.writeheader()
                writer.writerows(seeded_rows)

            # 1. scope=single returns ONLY single rows with filename="test_summary.csv"
            single_resp = await client.get(
                "/admin/stats/download?file=summary&scope=single",
                headers=headers,
            )
            assert single_resp.status_code == 200
            assert "text/csv" in single_resp.headers.get("content-type", "")
            assert 'filename="test_summary.csv"' in single_resp.headers.get(
                "content-disposition", ""
            )
            single_reader = csv.DictReader(single_resp.text.splitlines())
            assert single_reader.fieldnames == TEST_SUMMARY_COLUMNS
            single_rows = list(single_reader)
            assert [r["test_id"] for r in single_rows] == ["single-milp-1", "single-rr-1"]
            assert all(r["pair_id"] == "" for r in single_rows)

            # 2. scope=paired returns ONLY paired rows with filename="test_log.csv"
            paired_resp = await client.get(
                "/admin/stats/download?file=log&scope=paired",
                headers=headers,
            )
            assert paired_resp.status_code == 200
            assert "text/csv" in paired_resp.headers.get("content-type", "")
            assert 'filename="test_log.csv"' in paired_resp.headers.get(
                "content-disposition", ""
            )
            paired_reader = csv.DictReader(paired_resp.text.splitlines())
            assert paired_reader.fieldnames == TEST_SUMMARY_COLUMNS
            paired_rows = list(paired_reader)
            assert [r["test_id"] for r in paired_rows] == ["pair-x-p0-milp", "pair-x-p0-rr"]
            assert all(r["pair_id"] == "pair-x" for r in paired_rows)

            # 3. No scope returns ALL rows unchanged
            all_resp = await client.get(
                "/admin/stats/download?file=summary",
                headers=headers,
            )
            assert all_resp.status_code == 200
            all_reader = csv.DictReader(all_resp.text.splitlines())
            assert all_reader.fieldnames == TEST_SUMMARY_COLUMNS
            all_rows = list(all_reader)
            assert [r["test_id"] for r in all_rows] == [
                "single-milp-1",
                "single-rr-1",
                "pair-x-p0-milp",
                "pair-x-p0-rr",
            ]
    finally:
        logger_mod.csv_logger._path = orig_log_csv
        logger_mod.csv_logger._log_path = orig_log_csv
        logger_mod.sample_logger._path = orig_sample_csv
        logger_mod.sample_logger._samples_path = orig_sample_csv
        await worker_http.aclose()
