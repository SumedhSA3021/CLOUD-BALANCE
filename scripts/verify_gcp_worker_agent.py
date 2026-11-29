"""GCP-Equivalent Worker Verification Script (WORKER_ENABLE_AGENT=false + separate worker.agent).

Spawns an isolated controller, a worker executor with WORKER_ENABLE_AGENT=false, and a separate
`python -m worker.agent` subprocess, then verifies:
1. Before agent starts, WORKER_ENABLE_AGENT=false sends zero executor heartbeats (active_workers == 0).
2. With standalone worker.agent running, controller sees the worker via authenticated telemetry.
3. Under concurrent heavy load (WORKER_CONCURRENCY_LIMIT=1), controller observes active_tasks >= 1
   and queue_length >= 1 from the standalone agent.
4. When executor terminates while worker.agent keeps running, fake 0/0 heartbeats are NOT sent
   and Redis worker key TTL decays cleanly rather than refreshing.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import socket
import sys
import tempfile
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _kill_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc is not None and proc.returncode is None:
        proc.kill()
        with contextlib.suppress(TimeoutError, OSError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)


async def run_verification() -> int:
    ctrl_port = _free_port()
    worker_port = _free_port()
    ctrl_url = f"http://127.0.0.1:{ctrl_port}"
    worker_url = f"http://127.0.0.1:{worker_port}"

    admin_token = secrets.token_urlsafe(32)
    worker_secret = secrets.token_urlsafe(32)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    data_dir = Path(tempfile.mkdtemp(prefix="cb_gcp_agent_check_"))

    base_env = os.environ.copy()
    base_env["PYTHONIOENCODING"] = "utf-8"
    base_env["CB_LOCAL_MODE"] = "true"
    base_env["CB_SEED_DEMO_WORKERS"] = "false"
    base_env["CB_DATA_DIR"] = str(data_dir)
    base_env["ADMIN_TOKEN"] = admin_token
    base_env["WORKER_SECRET"] = worker_secret
    base_env["CONTROLLER_URL"] = ctrl_url
    base_env["CONTROLLER_HOST"] = "127.0.0.1"
    base_env["CONTROLLER_PORT"] = str(ctrl_port)
    base_env["WORKER_URLS"] = f"worker-gcp-check={worker_url}"
    base_env["WORKER_ID"] = "worker-gcp-check"
    base_env["WORKER_IP"] = "127.0.0.1"
    base_env["WORKER_PORT"] = str(worker_port)
    base_env["WORKER_ENABLE_AGENT"] = "false"
    base_env["WORKER_CONCURRENCY_LIMIT"] = "1"
    base_env["WORKER_QUEUE_CAPACITY"] = "4"
    base_env["WORKER_TELEMETRY_INTERVAL"] = "0.25"
    base_env["HEAVY_TASK_ITERATIONS"] = "450000"

    ctrl_proc: asyncio.subprocess.Process | None = None
    exec_proc: asyncio.subprocess.Process | None = None
    agent_proc: asyncio.subprocess.Process | None = None

    try:
        ctrl_env = base_env.copy()
        ctrl_env["PYTHONPATH"] = f"{BACKEND_DIR}{os.pathsep}{ROOT_DIR}"
        ctrl_proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(ctrl_port),
            "--log-level",
            "warning",
            cwd=str(BACKEND_DIR),
            env=ctrl_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        exec_env = base_env.copy()
        exec_env["PYTHONPATH"] = f"{ROOT_DIR}{os.pathsep}{BACKEND_DIR}"
        exec_proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "worker.executor:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(worker_port),
            "--log-level",
            "warning",
            cwd=str(ROOT_DIR),
            env=exec_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        async with httpx.AsyncClient(base_url=ctrl_url, timeout=15.0) as client:
            for _ in range(40):
                try:
                    r_ctrl = await client.get("/healthz")
                    r_wrk = await client.get(f"{worker_url}/health", timeout=1.0)
                    if r_ctrl.status_code == 200 and r_wrk.status_code == 200:
                        break
                except (httpx.HTTPError, OSError):
                    pass
                await asyncio.sleep(0.2)
            else:
                raise RuntimeError("Controller or worker executor failed to start cleanly")

            # 1. With WORKER_ENABLE_AGENT=false and no separate agent yet, 0 workers are active
            await asyncio.sleep(0.8)
            ready_before = (await client.get("/api/v1/ready")).json()
            assert ready_before["active_workers"] == 0, (
                f"Expected 0 workers before standalone agent starts, got {ready_before}"
            )
            print("[OK] 1/4 WORKER_ENABLE_AGENT=false sends zero inline heartbeats.")

            # 2. Launch separate standalone python -m worker.agent subprocess (GCP systemd mode)
            agent_env = base_env.copy()
            agent_env["PYTHONPATH"] = f"{ROOT_DIR}{os.pathsep}{BACKEND_DIR}"
            agent_proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "worker.agent",
                "--worker-id",
                "worker-gcp-check",
                "--ip-address",
                "127.0.0.1",
                "--port",
                str(worker_port),
                "--controller-url",
                ctrl_url,
                "--interval",
                "0.25",
                cwd=str(ROOT_DIR),
                env=agent_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )

            for _ in range(30):
                r = (await client.get("/api/v1/ready")).json()
                if r.get("active_workers") == 1:
                    break
                await asyncio.sleep(0.2)
            else:
                raise RuntimeError("Standalone worker.agent failed to register worker on controller")
            print("[OK] 2/4 Standalone worker.agent registered worker on controller.")

            # 3. Fire overlapping heavy tasks so concurrency=1 activates & queues (>0 active, >0 queue)
            async def _send_heavy(idx: int) -> httpx.Response:
                return await client.post(
                    "/tasks",
                    json={
                        "client_id": f"gcp-check-{idx}",
                        "task_type": "heavy",
                        "size": 450000,
                        "payload": {"data": f"gcp-load-{idx}", "iterations": 450000},
                    },
                    timeout=30.0,
                )

            task_futs = [asyncio.create_task(_send_heavy(i)) for i in range(4)]
            observed_active = 0
            observed_queue = 0
            key = "cluster:worker:worker-gcp-check"
            for _ in range(40):
                redis_live = (await client.get("/api/v1/telemetry/redis", headers=admin_headers)).json()
                raw_entry = redis_live.get("keys", {}).get(key, {}).get("value", {})
                if isinstance(raw_entry, dict):
                    observed_active = max(observed_active, int(raw_entry.get("active_task_count", 0)))
                    observed_queue = max(observed_queue, int(raw_entry.get("queue_length", 0)))
                    if observed_active >= 1 and observed_queue >= 1:
                        break
                await asyncio.sleep(0.15)

            responses = await asyncio.gather(*task_futs)
            assert all(r.status_code == 200 for r in responses), (
                f"Expected HTTP 200 for tasks, got {[r.status_code for r in responses]}"
            )
            assert observed_active >= 1 and observed_queue >= 1, (
                f"Expected Redis heartbeat active>=1 & queue>=1 from standalone agent; got "
                f"active={observed_active}, queue={observed_queue}"
            )
            print(
                f"[OK] 3/4 Controller Redis telemetry observed real standalone heartbeat under load "
                f"(max_active={observed_active}, max_queue={observed_queue})."
            )

            # 4. Kill executor ONLY while agent remains alive -> verify agent skips fake 0/0 heartbeats
            await _kill_proc(exec_proc)
            exec_proc = None
            redis_before = (await client.get("/api/v1/telemetry/redis", headers=admin_headers)).json()
            ttl_start = int(redis_before["keys"][key]["ttl_seconds"])
            await asyncio.sleep(2.5)
            assert agent_proc.returncode is None, "Standalone agent exited when executor disappeared"
            redis_after = (await client.get("/api/v1/telemetry/redis", headers=admin_headers)).json()
            ttl_end = int(redis_after["keys"].get(key, {}).get("ttl_seconds", 0))
            assert ttl_end < ttl_start - 1, (
                f"Expected TTL to decay without fake 0/0 refreshes; start={ttl_start}, end={ttl_end}"
            )
            print(
                f"[OK] 4/4 Dead executor stopped telemetry refresh cleanly (TTL decayed {ttl_start}s -> {ttl_end}s)."
            )

        print("[PASS] GCP-equivalent worker.agent verification completed!")
        return 0
    finally:
        await _kill_proc(agent_proc)
        await _kill_proc(exec_proc)
        await _kill_proc(ctrl_proc)


def main() -> int:
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    return asyncio.run(run_verification())


if __name__ == "__main__":
    raise SystemExit(main())
