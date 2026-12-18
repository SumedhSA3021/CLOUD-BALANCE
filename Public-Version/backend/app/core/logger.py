"""CSV Logger and Summary Engine for Automated Test Execution (C3 & C4).

Contract:
- Single-writer buffered append to data/test_log.csv with exact contract columns.
- Non-blocking in-memory queue with background disk writer.
- At test end, appends ONE row to data/test_summary.csv with performance percentiles and busy_time_stddev.
"""

from __future__ import annotations

import csv
import os
import queue
import shutil
import statistics
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_TEST_LOG_FILENAME,
    DEFAULT_TEST_SUMMARY_FILENAME,
    ROOT_DIR,
)

DEFAULT_WORKER_SAMPLES_FILENAME = "worker_samples.csv"


def _resolve_data_dir(raw_dir: str | None = None) -> Path:
    if raw_dir is None:
        try:
            from app.core.config import Settings

            raw_dir = Settings().data_dir
        except Exception:
            raw_dir = os.getenv("CB_DATA_DIR") or os.getenv("DATA_DIR") or DEFAULT_DATA_DIR
    val = raw_dir.strip() or DEFAULT_DATA_DIR
    p = Path(val)
    return p if p.is_absolute() else (ROOT_DIR / p)


DATA_DIR = _resolve_data_dir()
TEST_LOG_PATH = DATA_DIR / DEFAULT_TEST_LOG_FILENAME
TEST_SUMMARY_PATH = DATA_DIR / DEFAULT_TEST_SUMMARY_FILENAME
WORKER_SAMPLES_PATH = DATA_DIR / DEFAULT_WORKER_SAMPLES_FILENAME

WORKER_SAMPLES_COLUMNS: list[str] = [
    "test_id",
    "ts",
    "worker_id",
    "cpu_pct",
    "mem_used_mb",
    "queue_len",
    "inflight",
]

TEST_LOG_COLUMNS: list[str] = [
    "test_id",
    "mode",
    "seed",
    "duration_s",
    "lambda_per_client",
    "heavy_ratio",
    "client_id",
    "task_id",
    "task_type",
    "sent_at",
    "scheduler_used",
    "dispatch_seq",
    "assigned_worker",
    "worker_inflight_at_dispatch",
    "worker_cpu_pct_at_dispatch",
    "queue_ms",
    "exec_ms",
    "total_ms",
    "status",
    "failover",
    "client_rate",
    "client_task_type",
]

TEST_SUMMARY_COLUMNS: list[str] = [
    "test_id",
    "mode",
    "seed",
    "duration_s",
    "lambda_per_client",
    "heavy_ratio",
    "requests",
    "failed",
    "avg_ms",
    "p50_ms",
    "p95_ms",
    "max_ms",
    "max_queue_ms",
    "throughput_rps",
    "worker1_busy_ms",
    "worker2_busy_ms",
    "worker3_busy_ms",
    "busy_time_stddev",
    "clients_seen",
    "ok_count",
    "rejected_503_count",
    "other_failed_count",
    "rejection_rate_pct",
    "goodput_rps",
    "milp_fallback_count",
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
    # Phase 2 paired metadata columns appended at end (never reorder existing columns above).
    "pair_id",
    "pair_index",
    "phase_order",
]


def _format_sample_row(row: dict[str, Any]) -> dict[str, str]:
    """Format worker sample row cleanly for worker_samples.csv output."""
    return {
        k: (
            ""
            if v is None
            else f"{v:.3f}"
            if isinstance(v, float) and k == "ts"
            else f"{v:.2f}"
            if isinstance(v, float) and k in ("cpu_pct", "mem_used_mb")
            else str(v)
        )
        for k, v in row.items()
    }


def _format_csv_row(row: dict[str, Any]) -> dict[str, str]:
    """Format row dictionary values cleanly for CSV output (None -> empty string)."""
    return {
        k: (
            ""
            if v is None
            else f"{v:.2f}"
            if isinstance(v, float)
            and k in ("queue_ms", "exec_ms", "total_ms", "worker_cpu_pct_at_dispatch")
            else ("true" if v is True else "false" if v is False else str(v))
        )
        for k, v in row.items()
    }


def _ensure_csv_header(
    csv_path: Path,
    columns: list[str],
    defaults: dict[str, str] | None = None,
) -> None:
    """Create parent directory and write or migrate a CSV header without losing existing rows."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(columns)
        return

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        current_header = next(reader, None)
        if current_header == columns:
            return
        # Only legacy files need their rows read for migration.
        existing_rows = list(reader)

    if current_header is None:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(columns)
        return

    fallback_defaults = defaults or {}
    tmp_path = csv_path.with_suffix(".tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for raw in existing_rows:
            if not raw:
                continue
            row_map = {
                col: (raw[idx] if idx < len(raw) else "")
                for idx, col in enumerate(current_header)
            }
            for key, default_val in fallback_defaults.items():
                if not row_map.get(key):
                    row_map[key] = default_val
            writer.writerow({col: row_map.get(col, "") for col in columns})
    tmp_path.replace(csv_path)


class _AsyncCSVAppender:
    """Thread-safe, non-blocking queued single-writer CSV appender."""

    def __init__(
        self,
        csv_path: Path,
        columns: list[str],
        formatter: Callable[[dict[str, Any]], dict[str, str]],
        thread_name: str,
        defaults: dict[str, str] | None = None,
    ) -> None:
        self._path = csv_path
        self._columns = columns
        self._formatter = formatter
        self._thread_name = thread_name
        self._defaults = defaults
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=100000)
        self._shutdown_event = threading.Event()
        self._lock = threading.RLock()
        self._ensure_file_header()

        self._thread = threading.Thread(
            target=self._writer_loop, daemon=True, name=self._thread_name
        )
        self._thread.start()

    def _ensure_file_header(self) -> None:
        """Create directory and write or migrate header if missing or outdated."""
        with self._lock:
            _ensure_csv_header(self._path, self._columns, defaults=self._defaults)

    def _writer_loop(self) -> None:
        """Single-writer consumer draining queue and writing to disk."""
        batch: list[dict[str, Any]] = []
        while not self._shutdown_event.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.2)
                if item is None:
                    self._queue.task_done()
                    break
                batch.append(item)
                while len(batch) < 200:
                    try:
                        next_item = self._queue.get_nowait()
                        if next_item is None:
                            self._queue.task_done()
                            break
                        batch.append(next_item)
                    except queue.Empty:
                        break
            except queue.Empty:
                item = None

            if batch:
                try:
                    with self._lock:
                        self._ensure_file_header()
                        with open(self._path, "a", newline="", encoding="utf-8") as f:
                            writer = csv.DictWriter(
                                f, fieldnames=self._columns, extrasaction="ignore"
                            )
                            for row in batch:
                                writer.writerow(self._formatter(row))
                            f.flush()
                except Exception as err:
                    print(f"[!] CSV writer error ({self._thread_name}): {err}")
                finally:
                    for _ in range(len(batch)):
                        try:
                            self._queue.task_done()
                        except ValueError:
                            pass
                    batch.clear()

    def _ensure_writer_alive(self) -> None:
        """Restart background writer thread if closed previously."""
        if not self._thread.is_alive():
            self._shutdown_event.clear()
            self._thread = threading.Thread(
                target=self._writer_loop, daemon=True, name=self._thread_name
            )
            self._thread.start()

    def enqueue(self, record: dict[str, Any]) -> None:
        """Asynchronously enqueue one CSV record without blocking callers."""
        with self._lock:
            self._ensure_writer_alive()
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            with self._lock:
                self._ensure_file_header()
                with open(self._path, "a", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(
                        f, fieldnames=self._columns, extrasaction="ignore"
                    )
                    writer.writerow(self._formatter(record))

    def flush(self, timeout: float = 3.0) -> None:
        """Wait until all queued records are written to disk, with safety timeout."""
        deadline = time.time() + timeout
        while self._queue.unfinished_tasks > 0 and time.time() < deadline:
            time.sleep(0.01)

    def close(self) -> None:
        """Flush and stop background writer thread."""
        self._shutdown_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)


class CSVTaskLogger(_AsyncCSVAppender):
    """Thread-safe, non-blocking single-writer CSV logger for task telemetry."""

    def __init__(self, log_path: Path = TEST_LOG_PATH) -> None:
        self._log_path = log_path
        super().__init__(
            csv_path=log_path,
            columns=TEST_LOG_COLUMNS,
            formatter=_format_csv_row,
            thread_name="csv-task-logger",
            defaults={"failover": "false"},
        )

    def log_task(self, record: dict[str, Any]) -> None:
        """Asynchronously enqueue a task log record without slowing down dispatch."""
        self.enqueue(record)

    def reset_logs(
        self,
        log_path: Path | None = None,
        summary_path: Path = TEST_SUMMARY_PATH,
    ) -> None:
        """Flush pending records, archive non-empty CSVs with timestamp, and reset fresh headers."""
        self.flush()
        target_log = log_path if log_path is not None else self._log_path
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        with self._lock:
            for p, cols in ((target_log, TEST_LOG_COLUMNS), (summary_path, TEST_SUMMARY_COLUMNS)):
                p.parent.mkdir(parents=True, exist_ok=True)
                if p.exists() and p.stat().st_size > 0:
                    with open(p, encoding="utf-8") as check_f:
                        lines = sum(1 for _ in check_f)
                    if lines > 1:
                        archive_dir = p.parent / "archive"
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, archive_dir / f"{p.stem}_{stamp}{p.suffix}")
                with open(p, "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(cols)


class CSVWorkerSampleLogger(_AsyncCSVAppender):
    """Append-only single-writer CSV logger for per-second worker samples.

    Note: worker telemetry updates roughly every 1.5s, so real telemetry
    resolution captured in worker_samples.csv is ~1.5s even when sampled every 1s.
    """

    def __init__(self, samples_path: Path = WORKER_SAMPLES_PATH) -> None:
        self._samples_path = samples_path
        super().__init__(
            csv_path=samples_path,
            columns=WORKER_SAMPLES_COLUMNS,
            formatter=_format_sample_row,
            thread_name="csv-worker-sample-logger",
        )

    def log_sample(self, record: dict[str, Any]) -> None:
        """Asynchronously enqueue one worker sample row."""
        self.enqueue(record)


# Module-level singletons
csv_logger = CSVTaskLogger()
sample_logger = CSVWorkerSampleLogger()


def log_task_record(
    test_id: str,
    mode: str,
    seed: int | str,
    duration_s: float | int | str,
    lambda_per_client: float | str,
    heavy_ratio: float | str,
    client_id: str,
    task_id: str,
    task_type: str,
    sent_at: float | str,
    scheduler_used: str,
    dispatch_seq: int | str,
    assigned_worker: str,
    worker_inflight_at_dispatch: int | str,
    worker_cpu_pct_at_dispatch: float | str,
    queue_ms: float,
    exec_ms: float,
    total_ms: float,
    status: str,
    failover: bool | str = False,
    client_rate: float | str | None = None,
    client_task_type: str | None = None,
) -> None:
    """Convenience helper to append a task record to test_log.csv."""
    failover_str = (
        failover.lower()
        if isinstance(failover, str)
        else ("true" if failover else "false")
    )
    row = {
        "test_id": test_id,
        "mode": mode,
        "seed": seed,
        "duration_s": duration_s,
        "lambda_per_client": lambda_per_client,
        "heavy_ratio": heavy_ratio,
        "client_id": client_id,
        "task_id": task_id,
        "task_type": task_type,
        "sent_at": sent_at,
        "scheduler_used": scheduler_used,
        "dispatch_seq": dispatch_seq,
        "assigned_worker": assigned_worker,
        "worker_inflight_at_dispatch": worker_inflight_at_dispatch,
        "worker_cpu_pct_at_dispatch": worker_cpu_pct_at_dispatch,
        "queue_ms": queue_ms,
        "exec_ms": exec_ms,
        "total_ms": total_ms,
        "status": status,
        "failover": failover_str,
        "client_rate": "" if client_rate is None else client_rate,
        "client_task_type": "" if client_task_type is None else client_task_type,
    }
    csv_logger.log_task(row)


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Safely convert CSV field to finite float."""
    try:
        parsed = float(val)
        return parsed if parsed == parsed and parsed not in (float("inf"), float("-inf")) else default
    except (ValueError, TypeError):
        return default


def _compute_worker_sample_metrics(
    test_id: str,
    samples_path: Path = WORKER_SAMPLES_PATH,
) -> tuple[float, float, float, set[str]]:
    """Compute (cpu_stddev_mean, cpu_peak_max, cpu_imbalance_mean, sampled_workers) for test_id."""
    sample_logger.flush()
    sample_rows: list[dict[str, str]] = []
    with sample_logger._lock:
        if not samples_path.exists() or samples_path.stat().st_size == 0:
            return 0.0, 0.0, 0.0, set()
        with open(samples_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fields = set(reader.fieldnames or [])
            if "test_id" not in fields or "cpu_pct" not in fields:
                return 0.0, 0.0, 0.0, set()
            for row in reader:
                if row.get("test_id") == test_id:
                    sample_rows.append(row)

    if not sample_rows:
        return 0.0, 0.0, 0.0, set()

    by_ts: dict[str, list[float]] = {}
    all_cpus: list[float] = []
    sampled_workers: set[str] = set()
    for row in sample_rows:
        wid = str(row.get("worker_id") or "").strip()
        if wid:
            sampled_workers.add(wid)
        raw_cpu = row.get("cpu_pct")
        if raw_cpu in (None, ""):
            continue
        cpu_val = _safe_float(raw_cpu, -1.0)
        if cpu_val < 0.0:
            continue
        all_cpus.append(cpu_val)
        ts_key = str(row.get("ts") or "").strip() or "_single"
        by_ts.setdefault(ts_key, []).append(cpu_val)

    if not all_cpus:
        return 0.0, 0.0, 0.0, sampled_workers

    per_ts_std: list[float] = []
    per_ts_imb: list[float] = []
    for vals in by_ts.values():
        if len(vals) >= 2:
            per_ts_std.append(statistics.pstdev(vals))
            per_ts_imb.append(max(vals) - min(vals))

    cpu_stddev_mean = round(statistics.mean(per_ts_std), 4) if per_ts_std else 0.0
    cpu_peak_max = round(max(all_cpus), 2)
    cpu_imbalance_mean = round(statistics.mean(per_ts_imb), 4) if per_ts_imb else 0.0
    return cpu_stddev_mean, cpu_peak_max, cpu_imbalance_mean, sampled_workers


def write_test_summary(
    test_id: str,
    mode: str,
    seed: int | str,
    duration_s: float,
    lambda_per_client: float,
    heavy_ratio: float,
    log_path: Path = TEST_LOG_PATH,
    summary_path: Path = TEST_SUMMARY_PATH,
    milp_fallback_count: int | None = None,
    samples_path: Path = WORKER_SAMPLES_PATH,
    pair_id: str = "",
    pair_index: int | str = "",
    phase_order: str = "",
) -> dict[str, Any]:
    """Read test_log.csv and worker_samples.csv for test_id, compute metrics, append summary."""
    csv_logger.flush()

    matching_rows: list[dict[str, str]] = []
    with csv_logger._lock:
        if log_path.exists():
            with open(log_path, encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get("test_id") == test_id:
                        matching_rows.append(row)

    total_requests = len(matching_rows)
    ok_rows = [r for r in matching_rows if r.get("status") == "ok"]
    ok_count = len(ok_rows)
    rejected_503_count = sum(1 for r in matching_rows if r.get("status") == "rejected_503")
    other_failed_count = sum(
        1 for r in matching_rows if r.get("status") not in ("ok", "rejected_503")
    )
    failed_count = rejected_503_count + other_failed_count
    rejection_rate_pct = (
        round((rejected_503_count / total_requests) * 100.0, 2) if total_requests > 0 else 0.0
    )

    heavy_types = ("heavy", "hash", "hashing")
    tasks_w1 = sum(1 for r in ok_rows if r.get("assigned_worker") == "worker-1")
    tasks_w2 = sum(1 for r in ok_rows if r.get("assigned_worker") == "worker-2")
    tasks_w3 = sum(1 for r in ok_rows if r.get("assigned_worker") == "worker-3")
    heavy_w1 = sum(
        1
        for r in ok_rows
        if r.get("assigned_worker") == "worker-1"
        and str(r.get("task_type", "")).strip().lower() in heavy_types
    )
    heavy_w2 = sum(
        1
        for r in ok_rows
        if r.get("assigned_worker") == "worker-2"
        and str(r.get("task_type", "")).strip().lower() in heavy_types
    )
    heavy_w3 = sum(
        1
        for r in ok_rows
        if r.get("assigned_worker") == "worker-3"
        and str(r.get("task_type", "")).strip().lower() in heavy_types
    )

    cpu_stddev_mean, cpu_peak_max, cpu_imbalance_mean, sampled_workers = (
        _compute_worker_sample_metrics(
            test_id=test_id,
            samples_path=samples_path,
        )
    )

    dur = float(duration_s) if float(duration_s) > 0.0 else 1.0
    if total_requests > 0:
        # Latency metrics are computed over successful ("ok") rows only so fast 503 rejections do not flatter latency.
        total_ms_list = [_safe_float(r["total_ms"]) for r in ok_rows if r.get("total_ms")]
        queue_ms_list = [_safe_float(r["queue_ms"]) for r in ok_rows if r.get("queue_ms")]

        avg_ms = round(statistics.mean(total_ms_list), 2) if total_ms_list else 0.0
        sorted_totals = sorted(total_ms_list) if total_ms_list else []

        # Calculate p50 and p95
        def _percentile(data: list[float], p: float) -> float:
            if not data:
                return 0.0
            idx = int(round((len(data) - 1) * p))
            return round(data[idx], 2)

        p50_ms = _percentile(sorted_totals, 0.50)
        p95_ms = _percentile(sorted_totals, 0.95)
        max_ms = round(max(total_ms_list), 2) if total_ms_list else 0.0
        max_queue_ms = round(max(queue_ms_list), 2) if queue_ms_list else 0.0

        throughput_rps = round(total_requests / dur, 2)
        goodput_rps = round(ok_count / dur, 2)

        # Worker busy times: sum of exec_ms per worker (only ok tasks)
        w1_busy = sum(
            _safe_float(r["exec_ms"])
            for r in matching_rows
            if r.get("assigned_worker") == "worker-1" and r.get("status") == "ok" and r.get("exec_ms")
        )
        w2_busy = sum(
            _safe_float(r["exec_ms"])
            for r in matching_rows
            if r.get("assigned_worker") == "worker-2" and r.get("status") == "ok" and r.get("exec_ms")
        )
        w3_busy = sum(
            _safe_float(r["exec_ms"])
            for r in matching_rows
            if r.get("assigned_worker") == "worker-3" and r.get("status") == "ok" and r.get("exec_ms")
        )

        busy_list = [w1_busy, w2_busy, w3_busy]
        # Standard deviation of worker busy times (population std dev across worker-1..3)
        busy_stddev = round(statistics.pstdev(busy_list), 2)

        # Evaluate Phase 1 CV & spreads over active workers (supports 2-worker scaling stages cleanly).
        observed_workers = sampled_workers | {
            w for r in matching_rows if (w := str(r.get("assigned_worker", "")).strip())
        }
        active_workers = (
            sorted(observed_workers)
            if len(observed_workers) >= 2
            else ["worker-1", "worker-2", "worker-3"]
        )
        busy_by_w = {w: 0.0 for w in active_workers}
        tasks_by_w = {w: 0 for w in active_workers}
        heavy_by_w = {w: 0 for w in active_workers}
        for r in ok_rows:
            w = str(r.get("assigned_worker", "")).strip()
            if w in busy_by_w:
                if r.get("exec_ms"):
                    busy_by_w[w] += _safe_float(r["exec_ms"])
                tasks_by_w[w] += 1
                if str(r.get("task_type", "")).strip().lower() in heavy_types:
                    heavy_by_w[w] += 1

        active_busy = list(busy_by_w.values())
        active_mean_busy = statistics.mean(active_busy) if active_busy else 0.0
        busy_time_cv = (
            round(statistics.pstdev(active_busy) / active_mean_busy, 4)
            if len(active_busy) >= 2 and active_mean_busy > 0.0
            else 0.0
        )
        active_tasks = list(tasks_by_w.values())
        active_heavy = list(heavy_by_w.values())
        task_count_spread = (
            (max(active_tasks) - min(active_tasks))
            if ok_count > 0 and len(active_tasks) >= 2
            else 0
        )
        heavy_count_spread = (
            (max(active_heavy) - min(active_heavy))
            if ok_count > 0 and len(active_heavy) >= 2
            else 0
        )
    else:
        avg_ms = p50_ms = p95_ms = max_ms = max_queue_ms = throughput_rps = goodput_rps = 0.0
        w1_busy = w2_busy = w3_busy = busy_stddev = busy_time_cv = 0.0
        task_count_spread = heavy_count_spread = 0

    clients_seen = len(
        {str(r.get("client_id", "")).strip() for r in matching_rows if str(r.get("client_id", "")).strip()}
    )

    if milp_fallback_count is None:
        normalized_mode = str(mode).lower().strip()
        if normalized_mode in ("milp", "ortools_milp"):
            from app.schedulers.ortools_milp import get_fallback_call_count

            resolved_fb_count = get_fallback_call_count()
        else:
            resolved_fb_count = 0
    else:
        resolved_fb_count = int(milp_fallback_count)

    summary_row = {
        "test_id": test_id,
        "mode": mode,
        "seed": seed,
        "duration_s": duration_s,
        "lambda_per_client": lambda_per_client,
        "heavy_ratio": heavy_ratio,
        "requests": total_requests,
        "failed": failed_count,
        "avg_ms": avg_ms,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "max_ms": max_ms,
        "max_queue_ms": max_queue_ms,
        "throughput_rps": throughput_rps,
        "worker1_busy_ms": round(w1_busy, 2),
        "worker2_busy_ms": round(w2_busy, 2),
        "worker3_busy_ms": round(w3_busy, 2),
        "busy_time_stddev": busy_stddev,
        "clients_seen": clients_seen,
        "ok_count": ok_count,
        "rejected_503_count": rejected_503_count,
        "other_failed_count": other_failed_count,
        "rejection_rate_pct": rejection_rate_pct,
        "goodput_rps": goodput_rps,
        "milp_fallback_count": resolved_fb_count,
        "cpu_stddev_mean": cpu_stddev_mean,
        "cpu_peak_max": cpu_peak_max,
        "cpu_imbalance_mean": cpu_imbalance_mean,
        "busy_time_cv": busy_time_cv,
        "heavy_count_spread": heavy_count_spread,
        "task_count_spread": task_count_spread,
        "tasks_w1": tasks_w1,
        "tasks_w2": tasks_w2,
        "tasks_w3": tasks_w3,
        "heavy_w1": heavy_w1,
        "heavy_w2": heavy_w2,
        "heavy_w3": heavy_w3,
        "pair_id": "" if pair_id is None else str(pair_id),
        "pair_index": "" if pair_index is None or pair_index == "" else str(pair_index),
        "phase_order": "" if phase_order is None else str(phase_order),
    }

    # Append to data/test_summary.csv under lock (migrating legacy headers non-destructively)
    with csv_logger._lock:
        _ensure_csv_header(summary_path, TEST_SUMMARY_COLUMNS)
        with open(summary_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=TEST_SUMMARY_COLUMNS)
            writer.writerow(summary_row)

    return summary_row
