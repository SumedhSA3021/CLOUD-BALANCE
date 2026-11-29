"""TDD Tests for Part 1a: Standalone worker.agent Telemetry (WORKER_ENABLE_AGENT=false)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from worker.agent import WorkerTelemetryAgent
from worker.executor import WorkerRuntimeState, create_worker_app

from app.core.config import Settings
from app.main import create_app


@pytest.mark.asyncio
async def test_standalone_agent_reports_real_active_and_queue_under_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With runtime_state=None (WORKER_ENABLE_AGENT=false), agent must query local /status."""
    monkeypatch.setenv("WORKER_ENABLE_AGENT", "false")
    worker_state = WorkerRuntimeState(
        worker_id="worker-gcp-1",
        ip_address="10.128.0.11",
        port=8001,
        concurrency_limit=1,
        queue_capacity=4,
        task_timeout_sec=5.0,
    )
    worker_app = create_worker_app(state=worker_state)

    secret = "part1a-worker-secret-32chars-minimum-ok"
    ctrl_cfg = Settings(local_mode=True, seed_demo_workers=False, worker_secret=secret)
    ctrl_app = create_app(settings=ctrl_cfg)

    worker_transport = httpx.ASGITransport(app=worker_app)
    ctrl_transport = httpx.ASGITransport(app=ctrl_app)

    recorded_payloads: list[dict[str, Any]] = []
    recorded_secrets: list[str | None] = []

    class SplitRouterTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/status" and request.url.port == 8001:
                return await worker_transport.handle_async_request(request)
            if request.url.path == "/api/v1/telemetry":
                recorded_secrets.append(request.headers.get("x-worker-secret"))
                recorded_payloads.append(json.loads(request.content.decode("utf-8")))
                return await ctrl_transport.handle_async_request(request)
            raise AssertionError(f"Unexpected agent request: {request.method} {request.url}")

    agent = WorkerTelemetryAgent(
        worker_id="worker-gcp-1",
        ip_address="10.128.0.11",
        port=8001,
        controller_url="http://controller-test",
        worker_secret=secret,
        runtime_state=None,
    )

    async with httpx.AsyncClient(transport=worker_transport, base_url="http://worker-exec") as exec_client:
        # Run 2 concurrent heavy tasks (1 active on concurrency_limit=1, 1 queued in bounded queue)
        heavy_1 = asyncio.create_task(
            exec_client.post(
                "/execute",
                json={
                    "task_id": "tsk-part1a-1",
                    "task_type": "heavy",
                    "payload": {"data": "p1a-1", "iterations": 600000},
                },
            )
        )
        heavy_2 = asyncio.create_task(
            exec_client.post(
                "/execute",
                json={
                    "task_id": "tsk-part1a-2",
                    "task_type": "heavy",
                    "payload": {"data": "p1a-2", "iterations": 600000},
                },
            )
        )

        # Wait until 1 task is active and 1 is queued inside executor runtime
        for _ in range(50):
            if worker_state.active_task_count >= 1 and worker_state.current_queue_length >= 1:
                break
            await asyncio.sleep(0.01)

        assert worker_state.active_task_count == 1
        assert worker_state.current_queue_length == 1

        async with httpx.AsyncClient(transport=SplitRouterTransport()) as agent_client:
            sent_ok = await agent.send_once(agent_client)

        await asyncio.gather(heavy_1, heavy_2)

    assert sent_ok is True
    assert len(recorded_payloads) == 1
    assert recorded_secrets[0] == secret
    assert recorded_payloads[0]["active_task_count"] == 1
    assert recorded_payloads[0]["queue_length"] == 1

    workers = await ctrl_app.state.cluster_state.get_active_workers()
    assert len(workers) == 1
    assert workers[0].active_task_count == 1
    assert workers[0].queue_length == 1


@pytest.mark.asyncio
async def test_standalone_agent_skips_fake_zeros_when_executor_unreachable() -> None:
    """When runtime_state=None and executor /status is unreachable, do not silently report 0/0."""
    telemetry_posts: list[dict[str, Any]] = []

    class DeadExecutorTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/status":
                raise httpx.ConnectError("Connection refused", request=request)
            if request.url.path == "/api/v1/telemetry":
                telemetry_posts.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"accepted": True})
            raise AssertionError(f"Unexpected request: {request.url}")

    agent = WorkerTelemetryAgent(
        worker_id="worker-dead-1",
        ip_address="10.128.0.12",
        port=8001,
        controller_url="http://controller-test",
        worker_secret="secret-32chars-minimum-123456789012",
        runtime_state=None,
    )

    async with httpx.AsyncClient(transport=DeadExecutorTransport()) as client:
        ok = await agent.send_once(client)

    assert ok is False
    assert telemetry_posts == []
    assert getattr(agent, "last_status_error", None)
    assert agent.consecutive_executor_failures == 1

    # Also verify non-200 HTTP response from executor /status skips fake zeros
    class BadStatusExecutorTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/status":
                return httpx.Response(503, json={"detail": "starting"})
            telemetry_posts.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"accepted": True})

    async with httpx.AsyncClient(transport=BadStatusExecutorTransport()) as client:
        ok_503 = await agent.send_once(client)

    assert ok_503 is False
    assert telemetry_posts == []
    assert agent.consecutive_executor_failures == 2


@pytest.mark.asyncio
async def test_inline_agent_with_runtime_state_still_works_without_http_status_call() -> None:
    """When WORKER_ENABLE_AGENT=true (runtime_state provided), inline agent reads state directly."""
    runtime = WorkerRuntimeState(
        worker_id="worker-inline-1",
        ip_address="127.0.0.1",
        port=8001,
        concurrency_limit=2,
        queue_capacity=4,
    )
    runtime.active_task_count = 2
    runtime.current_queue_length = 3
    runtime.active_cpu_demand_pct = 35.0
    runtime.active_mem_demand_mb = 256.0

    telemetry_posts: list[dict[str, Any]] = []

    class TelemetryOnlyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/status":
                raise AssertionError("Inline agent should read runtime_state directly without HTTP /status")
            if request.url.path == "/api/v1/telemetry":
                telemetry_posts.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"accepted": True})
            raise AssertionError(f"Unexpected request: {request.url}")

    agent = WorkerTelemetryAgent(
        worker_id="worker-inline-1",
        ip_address="127.0.0.1",
        port=8001,
        controller_url="http://controller-test",
        worker_secret="secret-32chars-minimum-123456789012",
        runtime_state=runtime,
        virtual_profile=True,
    )

    async with httpx.AsyncClient(transport=TelemetryOnlyTransport()) as client:
        ok = await agent.send_once(client)

    assert ok is True
    assert len(telemetry_posts) == 1
    assert telemetry_posts[0]["active_task_count"] == 2
    assert telemetry_posts[0]["queue_length"] == 3
