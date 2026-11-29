"""Tests for run_cluster --equal-workers, arming_delay_sec, clients-ready tracking, and deploy scripts."""

from __future__ import annotations

import asyncio
import importlib
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from worker.agent import WorkerTelemetryAgent, sample_worker_telemetry
from worker.executor import WorkerRuntimeState, create_worker_app

from app.api.admin import StartTestRequest, test_manager
from app.core.config import Settings, parse_worker_endpoints
from app.core.security import resolve_app_settings
from app.main import create_app
from app.models.schemas import Telemetry
from app.schedulers.test_hooks import end_test


def test_run_cluster_equal_workers_flag_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 1: run_cluster supports --equal-workers and CB_LOCAL_EQUAL_WORKERS=true while keeping default unchanged."""
    backend_dir = Path(__file__).resolve().parent.parent
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    import run_cluster

    endpoints = parse_worker_endpoints(
        "worker-1=http://127.0.0.1:8001,worker-2=http://127.0.0.1:8002,worker-3=http://127.0.0.1:8003"
    )

    # Default (no flag, env unset) stays asymmetrical (12%, 18%, 9%)
    monkeypatch.delenv("CB_LOCAL_EQUAL_WORKERS", raising=False)
    args_default = run_cluster.parse_args([])
    assert args_default.equal_workers is False
    default_cfgs = run_cluster._build_worker_configs(
        endpoints, "http://127.0.0.1:8000", "secret-x", telemetry_interval=1.5, equal_workers=False
    )
    assert [c["WORKER_BASE_CPU_PCT"] for c in default_cfgs] == ["12.0", "18.0", "9.0"]
    assert [c["WORKER_TOTAL_MEM_MB"] for c in default_cfgs] == ["4096.0", "4096.0", "8192.0"]

    # CLI --equal-workers yields identical profiles across all 3 workers
    args_eq = run_cluster.parse_args(["--equal-workers"])
    assert args_eq.equal_workers is True
    eq_cfgs = run_cluster._build_worker_configs(
        endpoints,
        "http://127.0.0.1:8000",
        "secret-x",
        telemetry_interval=1.5,
        equal_workers=args_eq.equal_workers,
    )
    assert len({(c["WORKER_TOTAL_MEM_MB"], c["WORKER_BASE_CPU_PCT"], c["WORKER_BASE_MEM_MB"]) for c in eq_cfgs}) == 1

    # Env opt-in CB_LOCAL_EQUAL_WORKERS=true activates equal_workers without CLI flag
    monkeypatch.setenv("CB_LOCAL_EQUAL_WORKERS", "true")
    args_env = run_cluster.parse_args([])
    assert args_env.equal_workers is True


@pytest.mark.asyncio
async def test_arming_delay_sec_default_and_bounded_range() -> None:
    """Task 3: arming_delay_sec defaults to 5.0 and enforces [3.0, 30.0] bounds on /admin/test/start."""
    end_test()
    cfg = Settings(local_mode=True, seed_demo_workers=False)
    app = create_app(settings=cfg)
    admin_headers = {"Authorization": f"Bearer {cfg.admin_token}"}

    # Schema validation bounds
    req_default = StartTestRequest(mode="round_robin")
    assert req_default.arming_delay_sec is None
    assert test_manager.arming_delay_sec == 5.0
    assert StartTestRequest(mode="round_robin", arming_delay_sec=3.0).arming_delay_sec == 3.0
    assert StartTestRequest(mode="round_robin", arming_delay_sec=30.0).arming_delay_sec == 30.0

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://arming-test") as client:
        for bad_val in (2.9, 30.1):
            bad_resp = await client.post(
                "/admin/test/start",
                headers=admin_headers,
                json={"mode": "round_robin", "duration_s": 5.0, "arming_delay_sec": bad_val},
            )
            assert bad_resp.status_code == 422

        # Explicit bounded value 12.0 sets start_at ~ now + 12.0s
        ok_resp = await client.post(
            "/admin/test/start",
            headers=admin_headers,
            json={"mode": "round_robin", "duration_s": 5.0, "arming_delay_sec": 12.0},
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        delay = float(body["start_at"]) - float(body["server_time"])
        assert 10.5 <= delay <= 12.5

        orig_drain = test_manager.drain_timeout_sec
        test_manager.drain_timeout_sec = 0.05
        try:
            await client.post("/admin/test/stop", headers=admin_headers)
        finally:
            test_manager.drain_timeout_sec = orig_drain
            end_test()

        # Omitted arming_delay_sec uses default 5.0s
        def_resp = await client.post(
            "/admin/test/start",
            headers=admin_headers,
            json={"mode": "round_robin", "duration_s": 5.0},
        )
        assert def_resp.status_code == 200
        def_body = def_resp.json()
        def_delay = float(def_body["start_at"]) - float(def_body["server_time"])
        assert 4.0 <= def_delay <= 5.5

        test_manager.drain_timeout_sec = 0.05
        try:
            await client.post("/admin/test/stop", headers=admin_headers)
        finally:
            test_manager.drain_timeout_sec = orig_drain
            end_test()


@pytest.mark.asyncio
async def test_clients_ready_tracked_from_test_status_polls_and_admin_auth() -> None:
    """Task 3: /test/status?client_id=...&sync=1 registers synced clients; /admin/test/clients requires auth."""
    end_test()
    test_manager.clear_ready_clients()
    cfg = resolve_app_settings(None)
    app = create_app(settings=cfg)
    admin_headers = {"Authorization": f"Bearer {cfg.admin_token}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ready-clients") as client:
        # Admin endpoint enforces 401 without Bearer token
        assert (await client.get("/admin/test/clients")).status_code == 401

        # Public polls with sync=1 register clients without adding any new public endpoint
        assert (await client.get("/test/status?client_id=client-a&sync=1")).status_code == 200
        assert (await client.get("/test/status?client_id=client-b&sync=1")).status_code == 200
        # Anonymous or sync=0 poll must not keep spurious entries
        assert (await client.get("/test/status")).status_code == 200

        admin_res = await client.get("/admin/test/clients", headers=admin_headers)
        assert admin_res.status_code == 200
        data = admin_res.json()
        assert data["count"] == 2
        assert data["clients"] == ["client-a", "client-b"]

        # Switching sync=0 unregisters immediately
        assert (await client.get("/test/status?client_id=client-b&sync=0")).status_code == 200
        admin_res2 = await client.get("/admin/test/clients", headers=admin_headers)
        assert admin_res2.json()["count"] == 1
        assert admin_res2.json()["clients"] == ["client-a"]

        # Prune stale polls cleanly
        test_manager.clear_ready_clients(max_age_sec=0.0)
        await asyncio.sleep(0.01)
        admin_res3 = await client.get("/admin/test/clients", headers=admin_headers)
        assert admin_res3.json()["count"] == 0
        assert admin_res3.json()["clients"] == []


def test_check_tree_parity_detects_drift_and_passes_when_synced(tmp_path: Path) -> None:
    """Task 4: scripts/check_tree_parity.py detects missing/mismatched files and ignores caches."""
    parity_mod = importlib.import_module("scripts.check_tree_parity")

    pv = tmp_path / "Public-Version"
    root = tmp_path
    for rel in (
        "backend/a.py",
        "worker/b.py",
        "scripts/c.py",
        "frontend/dist/index.html",
        "backend/__pycache__/ignored.pyc",
        "backend/.ruff_cache/x",
    ):
        (pv / rel).parent.mkdir(parents=True, exist_ok=True)
        (pv / rel).write_text(f"content:{rel}", encoding="utf-8")

    # Identical trees (even with cache drift) must pass (exit 0)
    for rel in ("backend/a.py", "worker/b.py", "scripts/c.py", "frontend/dist/index.html"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"content:{rel}", encoding="utf-8")

    mismatches_ok = parity_mod.compare_trees(source_dir=pv, target_dir=root)
    assert mismatches_ok == []
    assert parity_mod.main(["--source", str(pv), "--target", str(root)]) == 0

    # Content mismatch or missing file fails (exit 1)
    (root / "worker/b.py").write_text("tampered", encoding="utf-8")
    (root / "scripts/c.py").unlink()
    mismatches_bad = parity_mod.compare_trees(source_dir=pv, target_dir=root)
    assert len(mismatches_bad) == 2
    assert parity_mod.main(["--source", str(pv), "--target", str(root)]) == 1


def test_build_deploy_zip_matches_v2_layout_and_exclusions(tmp_path: Path) -> None:
    """Task 4: scripts/build_deploy_zip.py reads only Public-Version/ with v2 layout & exclusions."""
    builder_mod = importlib.import_module("scripts.build_deploy_zip")

    pv = tmp_path / "Public-Version"
    root = tmp_path
    # Files that SHOULD be included from Public-Version/
    included_rel = (
        "backend/app/main.py",
        "worker/agent.py",
        "scripts/smoke_test.py",
        "deploy/gcp/RUNBOOK.md",
        "frontend/dist/index.html",
        "pytest.ini",
        "conftest.py",
        "requirements-extra.txt",
    )
    for rel in included_rel:
        p = pv / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"pv:{rel}", encoding="utf-8")

    # Files that MUST be excluded from Public-Version/ (and root files must never leak in)
    excluded_rel = (
        ".env",
        "backend/.env",
        "frontend/node_modules/pkg/index.js",
        "data/test_log.csv",
        "backend/data/test_summary.csv",
        "archive/old.csv",
        "backend/__pycache__/main.cpython-314.pyc",
        ".ruff_cache/state",
    )
    for rel in excluded_rel:
        p = pv / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("secret-or-cache", encoding="utf-8")

    (root / "backend/only_in_root.py").parent.mkdir(parents=True, exist_ok=True)
    (root / "backend/only_in_root.py").write_text("should-never-pack", encoding="utf-8")

    out_zip = tmp_path / "out-deploy.zip"
    rc = builder_mod.main([str(out_zip), "--source", str(pv)])
    assert rc == 0
    assert out_zip.is_file()

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())

    assert names == set(included_rel)
    assert "backend/only_in_root.py" not in names
    tops = {n.split("/")[0] for n in names}
    expected_tops = {
        "backend",
        "worker",
        "scripts",
        "deploy",
        "frontend",
        "pytest.ini",
        "conftest.py",
        "requirements-extra.txt",
    }
    assert tops == expected_tops


@pytest.mark.asyncio
async def test_heartbeat_carries_additive_concurrency_limit_and_queue_capacity() -> None:
    """Task 2: Heartbeat & Telemetry carry additive concurrency_limit and queue_capacity safely."""
    # Backward compatibility: legacy Telemetry payload omitting concurrency_limit / queue_capacity still works
    legacy = Telemetry(
        worker_id="worker-legacy",
        ip_address="127.0.0.1",
        port=8001,
        cpu_percent=20.0,
        memory_total_mb=4096.0,
        memory_used_mb=512.0,
        memory_percent=12.5,
        load_avg_1m=0.8,
        active_task_count=1,
        queue_length=0,
    )
    assert legacy.concurrency_limit is None
    assert legacy.queue_capacity is None

    # Inline worker runtime_state populates fields
    inline_state = WorkerRuntimeState(
        worker_id="worker-inline",
        ip_address="127.0.0.1",
        port=8001,
        concurrency_limit=1,
        queue_capacity=4,
    )
    inline_payload = sample_worker_telemetry("worker-inline", "127.0.0.1", 8001, runtime_state=inline_state)
    assert inline_payload["concurrency_limit"] == 1
    assert inline_payload["queue_capacity"] == 4

    # Standalone GCP-style agent queries local executor /status and reports concurrency_limit & queue_capacity
    worker_app = create_worker_app(state=inline_state)
    secret = "task2-heartbeat-secret-32chars-minimum"
    ctrl_app = create_app(settings=Settings(local_mode=True, seed_demo_workers=False, worker_secret=secret))
    w_transport = httpx.ASGITransport(app=worker_app)
    c_transport = httpx.ASGITransport(app=ctrl_app)

    class RouterTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/status":
                return await w_transport.handle_async_request(request)
            if request.url.path == "/api/v1/telemetry":
                return await c_transport.handle_async_request(request)
            raise AssertionError(f"Unexpected {request.url}")

    agent = WorkerTelemetryAgent(
        worker_id="worker-inline",
        ip_address="10.128.0.11",
        port=8001,
        controller_url="http://ctrl",
        worker_secret=secret,
        runtime_state=None,
    )
    async with httpx.AsyncClient(transport=RouterTransport()) as client:
        assert await agent.send_once(client) is True

    workers = await ctrl_app.state.cluster_state.get_active_workers()
    assert len(workers) == 1
    assert workers[0].concurrency_limit == 1
    assert workers[0].queue_capacity == 4
    snapshots = await ctrl_app.state.cluster_state.get_worker_snapshots()
    assert snapshots[0].concurrency_limit == 1
    assert snapshots[0].queue_capacity == 4
