"""Worker Telemetry Agent sampling psutil and reporting to Controller."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx
import psutil

from worker.executor import (
    DEFAULT_AGENT_INTERVAL_SEC,
    WorkerRuntimeState,
    load_worker_settings,
)

logger = logging.getLogger("worker.agent")
_DEFAULT_WORKER_SETTINGS = load_worker_settings()


def _get_os_load_avg(fallback_cpu_pct: float) -> float:
    """Return 1-minute OS load average, with safe fallback on Windows."""
    getloadavg_fn: Any = getattr(os, "getloadavg", None)
    if callable(getloadavg_fn):
        try:
            load_vals: Any = getloadavg_fn()
            return round(float(load_vals[0]), 2)
        except OSError:
            pass
    return round(fallback_cpu_pct / 25.0, 2)


def sample_worker_telemetry(
    worker_id: str,
    ip_address: str,
    port: int = int(_DEFAULT_WORKER_SETTINGS.worker_port),
    runtime_state: WorkerRuntimeState | None = None,
    virtual_profile: bool = True,
    active_task_count_override: int | None = None,
    queue_length_override: int | None = None,
    concurrency_limit_override: int | None = None,
    queue_capacity_override: int | None = None,
) -> dict[str, Any]:
    """Sample real OS utilization via psutil and combine with worker runtime state.

    When `virtual_profile` is True and `runtime_state` is provided (inline multi-worker
    local mode), blends host `psutil` readings with active task CPU/RAM allocations.
    In standalone agent mode (`runtime_state=None`), `active_task_count_override` and
    `queue_length_override` supply live counts queried from the local executor `/status`.
    """
    raw_cpu = float(psutil.cpu_percent(interval=None))
    vm = psutil.virtual_memory()
    raw_mem_total_mb = float(vm.total) / (1024.0 * 1024.0)
    raw_mem_used_mb = float(vm.used) / (1024.0 * 1024.0)

    if runtime_state is not None and virtual_profile:
        total_mem_mb = runtime_state.total_mem_mb
        # Blend real host CPU jitter with the worker's own baseline + active task load
        cpu_pct = min(
            100.0,
            round(
                runtime_state.base_cpu_pct
                + (raw_cpu * 0.15)
                + runtime_state.active_cpu_demand_pct,
                2,
            ),
        )
        mem_used_mb = min(
            total_mem_mb,
            round(runtime_state.base_mem_mb + runtime_state.active_mem_demand_mb, 2),
        )
        mem_pct = min(100.0, round((mem_used_mb / total_mem_mb) * 100.0, 2))
        active_tasks = runtime_state.active_task_count
        queue_len = runtime_state.current_queue_length
    else:
        total_mem_mb = round(raw_mem_total_mb, 2)
        mem_used_mb = round(raw_mem_used_mb, 2)
        cpu_pct = min(100.0, max(0.0, round(raw_cpu, 2)))
        mem_pct = min(100.0, max(0.0, round(float(vm.percent), 2)))
        if active_task_count_override is not None:
            active_tasks = active_task_count_override
        elif runtime_state is not None:
            active_tasks = runtime_state.active_task_count
        else:
            active_tasks = 0
        if queue_length_override is not None:
            queue_len = queue_length_override
        elif runtime_state is not None:
            queue_len = runtime_state.current_queue_length
        else:
            queue_len = 0

    concurrency_limit = (
        concurrency_limit_override
        if concurrency_limit_override is not None
        else (runtime_state.concurrency_limit if runtime_state is not None else None)
    )
    queue_capacity = (
        queue_capacity_override
        if queue_capacity_override is not None
        else (runtime_state.queue_capacity if runtime_state is not None else None)
    )

    load_1m = _get_os_load_avg(cpu_pct)

    payload: dict[str, Any] = {
        "worker_id": worker_id,
        "ip_address": ip_address,
        "port": port,
        "timestamp": datetime.now(UTC).isoformat(),
        "cpu_percent": cpu_pct,
        "memory_total_mb": round(total_mem_mb, 2),
        "memory_used_mb": round(mem_used_mb, 2),
        "memory_percent": mem_pct,
        "load_avg_1m": load_1m,
        "active_task_count": active_tasks,
        "queue_length": queue_len,
    }
    if concurrency_limit is not None:
        payload["concurrency_limit"] = concurrency_limit
    if queue_capacity is not None:
        payload["queue_capacity"] = queue_capacity
    return payload


class WorkerTelemetryAgent:
    """Periodic telemetry reporter sending psutil snapshots to Controller."""

    def __init__(
        self,
        worker_id: str,
        ip_address: str,
        port: int = int(_DEFAULT_WORKER_SETTINGS.worker_port),
        controller_url: str = str(_DEFAULT_WORKER_SETTINGS.controller_url),
        interval_sec: float = DEFAULT_AGENT_INTERVAL_SEC,
        api_key: str | None = None,
        worker_secret: str | None = None,
        runtime_state: WorkerRuntimeState | None = None,
        virtual_profile: bool = True,
        executor_url: str | None = None,
    ) -> None:
        ws = load_worker_settings()
        self.worker_id = worker_id
        self.ip_address = ip_address
        self.port = port
        self.controller_url = controller_url.rstrip("/")
        self.executor_url = (executor_url or f"http://127.0.0.1:{int(port)}").rstrip("/")
        self.interval_sec = interval_sec
        self.api_key = api_key if api_key is not None else ws.api_key
        resolved_secret = worker_secret if worker_secret is not None else ws.worker_secret
        self.worker_secret = resolved_secret.strip() if resolved_secret else None
        self.runtime_state = runtime_state
        self.virtual_profile = virtual_profile
        self._running = False
        self.consecutive_executor_failures = 0
        self.last_status_error: str | None = None
        # Prime psutil CPU baseline interval without blocking
        with contextlib.suppress(RuntimeError, OSError):
            psutil.cpu_percent(interval=None)

    async def _fetch_executor_status(self, client: httpx.AsyncClient) -> tuple[int, int, int | None, int | None]:
        """Fetch live active/queue counts and optional concurrency/capacity from local executor GET /status."""
        resp = await client.get(f"{self.executor_url}/status", timeout=2.0)
        if resp.status_code != 200:
            raise RuntimeError(f"GET {self.executor_url}/status returned HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise TypeError("Executor /status payload is not a JSON object")
        if "active_task_count" not in data or "current_queue_length" not in data:
            raise KeyError("Executor /status missing active_task_count or current_queue_length")
        active = int(data["active_task_count"])
        queue_len = int(data["current_queue_length"])
        if active < 0 or queue_len < 0:
            raise ValueError(f"Invalid negative executor counts: active={active}, queue={queue_len}")
        raw_conc = data.get("concurrency_limit")
        concurrency_limit = int(raw_conc) if raw_conc is not None else None
        if concurrency_limit is not None and concurrency_limit < 1:
            raise ValueError(f"Invalid executor concurrency_limit={concurrency_limit}")
        raw_cap = data.get("queue_capacity")
        queue_capacity = int(raw_cap) if raw_cap is not None else None
        if queue_capacity is not None and queue_capacity < 0:
            raise ValueError(f"Invalid executor queue_capacity={queue_capacity}")
        return active, queue_len, concurrency_limit, queue_capacity

    async def _query_executor_status(self, client: httpx.AsyncClient) -> tuple[int, int]:
        """Fetch live active_task_count and current_queue_length from local executor GET /status."""
        active, queue_len, _conc, _cap = await self._fetch_executor_status(client)
        return active, queue_len

    async def send_once(self, client: httpx.AsyncClient) -> bool:
        """Sample telemetry once and POST to Controller `/api/v1/telemetry`."""
        active_override: int | None = None
        queue_override: int | None = None
        concurrency_override: int | None = None
        capacity_override: int | None = None

        if self.runtime_state is None:
            try:
                (
                    active_override,
                    queue_override,
                    concurrency_override,
                    capacity_override,
                ) = await self._fetch_executor_status(client)
                self.consecutive_executor_failures = 0
                self.last_status_error = None
            except (httpx.HTTPError, OSError, TimeoutError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                self.consecutive_executor_failures += 1
                self.last_status_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "executor_status_unreachable worker_id=%s executor_url=%s failures=%d error=%s",
                    self.worker_id,
                    self.executor_url,
                    self.consecutive_executor_failures,
                    self.last_status_error,
                )
                return False

        payload = sample_worker_telemetry(
            worker_id=self.worker_id,
            ip_address=self.ip_address,
            port=self.port,
            runtime_state=self.runtime_state,
            virtual_profile=self.virtual_profile,
            active_task_count_override=active_override,
            queue_length_override=queue_override,
            concurrency_limit_override=concurrency_override,
            queue_capacity_override=capacity_override,
        )
        headers: dict[str, str] = {}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if self.worker_secret:
            headers["X-Worker-Secret"] = self.worker_secret

        # Retry only before delivery. A lost response may already have
        # recorded the sample, so never replay it after a read timeout.
        for attempt in (1, 2):
            try:
                resp = await client.post(
                    f"{self.controller_url}/api/v1/telemetry",
                    json=payload,
                    headers=headers,
                )
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                retry = attempt == 1 and isinstance(
                    exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                )
                logger.warning(
                    "telemetry_failed worker_id=%s error=%s retry=%s",
                    self.worker_id, type(exc).__name__, retry,
                )
                if retry:
                    await asyncio.sleep(0.2)
                    continue
                return False
            if resp.status_code not in (200, 201, 202):
                logger.warning("telemetry_failed worker_id=%s status=%s",
                               self.worker_id, resp.status_code)
                return False
            if resp.content:
                try:
                    result = resp.json()
                except ValueError:
                    result = None
                if isinstance(result, dict) and result.get("accepted") is False:
                    logger.warning("telemetry_rejected worker_id=%s", self.worker_id)
                    return False
            return True
        return False

    async def run_forever(self, max_iterations: int | None = None) -> None:
        """Continuously sample and post telemetry every `interval_sec` seconds."""
        self._running = True
        iterations = 0
        async with httpx.AsyncClient(timeout=5.0) as client:
            while self._running:
                if max_iterations is not None and iterations >= max_iterations:
                    break
                iterations += 1
                try:
                    await self.send_once(client)
                except (httpx.HTTPError, OSError, TimeoutError) as exc:
                    logger.warning("telemetry_cycle_failed worker_id=%s error=%s",
                                   self.worker_id, type(exc).__name__)
                await asyncio.sleep(self.interval_sec)

    def stop(self) -> None:
        """Stop the telemetry reporting loop."""
        self._running = False


def main() -> None:
    """CLI entrypoint for standalone worker telemetry agent."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    ws = load_worker_settings()
    parser = argparse.ArgumentParser(description="CloudBalance Worker Telemetry Agent")
    parser.add_argument("--worker-id", default=ws.worker_id)
    parser.add_argument("--ip-address", default=ws.worker_ip)
    parser.add_argument("--port", type=int, default=int(ws.worker_port))
    parser.add_argument("--controller-url", default=ws.controller_url)
    parser.add_argument("--executor-url", default=None)
    parser.add_argument("--interval", type=float, default=DEFAULT_AGENT_INTERVAL_SEC)
    parser.add_argument("--api-key", default=ws.api_key)
    parser.add_argument("--worker-secret", default=ws.worker_secret)
    args = parser.parse_args()

    agent = WorkerTelemetryAgent(
        worker_id=args.worker_id,
        ip_address=args.ip_address,
        port=args.port,
        controller_url=args.controller_url,
        interval_sec=args.interval,
        api_key=args.api_key,
        worker_secret=args.worker_secret,
        executor_url=args.executor_url,
    )
    asyncio.run(agent.run_forever())


if __name__ == "__main__":
    main()
