"""Phase 2 Paired Controller Plan, Frozen Schedule Generator, and Fixed Balance Verdict Evaluator."""

from __future__ import annotations

import hashlib
import math
import random
import statistics
import uuid
from dataclasses import dataclass, field
from typing import Any

# Fixed 7 primary balance fields (all lower-is-better; identical to Phase 1).
BALANCE_PRIMARY_FIELDS: tuple[str, ...] = (
    "cpu_stddev_mean",
    "cpu_peak_max",
    "cpu_imbalance_mean",
    "busy_time_cv",
    "heavy_count_spread",
    "task_count_spread",
    "max_queue_ms",
)

BALANCE_FIELD_LABELS: dict[str, str] = {
    "cpu_stddev_mean": "CPU StdDev Mean (%)",
    "cpu_peak_max": "CPU Peak Max (%)",
    "cpu_imbalance_mean": "CPU Imbalance Mean (%)",
    "busy_time_cv": "Worker Busy Time CV (ok only)",
    "heavy_count_spread": "Heavy Task Spread (ok only)",
    "task_count_spread": "Task Count Spread (ok only)",
    "max_queue_ms": "Max Queue Wait (ok only, ms)",
}

INFO_FIELDS_SPEC: tuple[tuple[str, str, bool], ...] = (
    ("avg_ms", "Avg Latency (ok only, ms)", True),
    ("p50_ms", "P50 Latency (ok only, ms)", True),
    ("p95_ms", "P95 Latency (ok only, ms)", True),
    ("failed", "Failed Requests (count)", True),
    ("rejected_503_count", "503 Rejections (count)", True),
    ("rejection_rate_pct", "503 Rejection Rate (%)", True),
    ("goodput_rps", "Goodput (ok/s)", False),
    ("throughput_rps", "Throughput (req/s)", False),
    ("busy_time_stddev", "Busy-Time Std-Dev (ms)", True),
)

BALANCE_REL_TIE_TOL: float = 0.02
BALANCE_ABS_EPS: float = 1e-6
BALANCE_MIN_VALID_PAIRS: int = 3
CORRELATION_NOTE: str = (
    "cpu_stddev_mean and cpu_imbalance_mean are strongly related, "
    "so the 7 fields are not 7 independent signals."
)
LATENCY_NOTE: str = "MILP optimizes load balance, not latency."


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        parsed = float(val)
        return int(parsed) if math.isfinite(parsed) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _betacf(a: float, b: float, x: float) -> float:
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
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_critical_95(df: int) -> float:
    """Two-sided 95% Student-t critical value t_{0.975, df} using stdlib math."""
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
        rm = round(mean_v, 4)
        return rm, 0.0, rm, rm
    sd_v = float(statistics.stdev(values))
    se = sd_v / math.sqrt(len(values))
    margin = t_critical_95(len(values) - 1) * se
    return (
        round(mean_v, 4),
        round(sd_v, 4),
        round(mean_v - margin, 4),
        round(mean_v + margin, 4),
    )


def build_frozen_client_schedule(
    *,
    seed: int,
    client_id: str,
    duration_s: float,
    lambda_per_client: float,
    heavy_ratio: float,
) -> list[dict[str, Any]]:
    """Build deterministic seeded random Poisson schedule (order-statistic) owned by the controller.

    Uses the Conditional Poisson Order-Statistics theorem: conditioned on N = round(duration * lambda)
    arrivals in [0, cutoff], sorted i.i.d. Uniform(0, cutoff) timestamps produce realistic random
    Poisson bursts and lulls while guaranteeing exact request and heavy/light count parity across
    MILP and Round Robin phases.
    """
    safe_dur = max(0.05, float(duration_s))
    safe_rate = max(0.01, float(lambda_per_client))
    safe_heavy = min(1.0, max(0.0, float(heavy_ratio)))
    margin = min(1.5, safe_dur * 0.12) if safe_dur >= 5.0 else min(0.5, safe_dur * 0.1)
    cutoff_s = max(0.05, safe_dur - margin)

    digest = hashlib.sha256(f"{int(seed)}:{client_id.strip()}".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))

    count = min(5000, max(1, round(safe_dur * safe_rate)))
    heavy_count = round(count * safe_heavy)
    light_count = count - heavy_count

    types = ["heavy"] * heavy_count + ["light"] * light_count
    rng.shuffle(types)
    offsets = sorted(rng.uniform(0.0, cutoff_s) for _ in range(count))

    return [
        {"offset_ms": int(round(ts * 1000.0)), "task_type": ttype}
        for ts, ttype in zip(offsets, types, strict=True)
    ]


def compute_expected_paired_seconds(
    *,
    duration_s: float,
    cooldown_s: float,
    repeats: int,
    arming_delay_sec: float = 5.0,
    est_drain_s: float = 2.0,
) -> float:
    """Estimate total runtime in seconds for N paired MILP vs RR repeats."""
    n = max(1, int(repeats))
    total_phases = n * 2
    cooldown_gaps = max(0, total_phases - 1)
    total = total_phases * (float(arming_delay_sec) + float(duration_s) + float(est_drain_s))
    total += cooldown_gaps * max(0.0, float(cooldown_s))
    return round(total, 1)


@dataclass(frozen=True)
class PhaseSpec:
    """Immutable execution specification for a single phase inside a paired run."""

    pair_index: int
    phase_index: int  # 0 or 1 within pair
    global_phase_index: int  # 0 .. 2*repeats-1
    phase_order: str  # 'milp_first' or 'rr_first'
    mode: str  # 'milp' or 'round_robin'
    seed: int
    test_id: str


@dataclass
class PairedTestPlan:
    """Server-owned paired test plan frozen at arm time."""

    pair_id: str
    duration_s: float
    cooldown_s: float
    order: str
    repeats: int
    lambda_per_client: float
    heavy_ratio: float
    base_seed: int
    load_source: str
    arming_delay_sec: float
    idle_cpu_threshold_pct: float
    cooldown_timeout_sec: float
    expected_total_s: float
    phases: tuple[PhaseSpec, ...]
    frozen_schedules: dict[tuple[int, str], list[dict[str, Any]]] = field(default_factory=dict)
    aborted: bool = False
    aborted_pair_indices: set[int] = field(default_factory=set)
    cooldown_warnings: list[str] = field(default_factory=list)

    @classmethod
    def create(
        cls,
        *,
        duration_s: float,
        cooldown_s: float,
        order: str,
        repeats: int,
        lambda_per_client: float,
        heavy_ratio: float,
        base_seed: int,
        load_source: str,
        arming_delay_sec: float,
        idle_cpu_threshold_pct: float,
        cooldown_timeout_sec: float,
        ready_clients: list[str] | None = None,
    ) -> PairedTestPlan:
        pair_id = f"pair-{uuid.uuid4().hex[:8]}"
        phases_list: list[PhaseSpec] = []
        frozen_schedules: dict[tuple[int, str], list[dict[str, Any]]] = {}

        g_idx = 0
        for p_idx in range(repeats):
            pair_seed = int(base_seed) + p_idx * 100
            if order == "milp_first":
                pair_order = "milp_first"
                modes = ("milp", "round_robin")
            elif order == "rr_first":
                pair_order = "rr_first"
                modes = ("round_robin", "milp")
            else:
                if p_idx % 2 == 0:
                    pair_order = "milp_first"
                    modes = ("milp", "round_robin")
                else:
                    pair_order = "rr_first"
                    modes = ("round_robin", "milp")

            for ph_idx, mode in enumerate(modes):
                phases_list.append(
                    PhaseSpec(
                        pair_index=p_idx,
                        phase_index=ph_idx,
                        global_phase_index=g_idx,
                        phase_order=pair_order,
                        mode=mode,
                        seed=pair_seed,
                        test_id=f"test-{uuid.uuid4().hex[:8]}",
                    )
                )
                g_idx += 1

            for cid in sorted(set(ready_clients or [])):
                frozen_schedules[(p_idx, cid)] = build_frozen_client_schedule(
                    seed=pair_seed,
                    client_id=cid,
                    duration_s=duration_s,
                    lambda_per_client=lambda_per_client,
                    heavy_ratio=heavy_ratio,
                )

        est = compute_expected_paired_seconds(
            duration_s=duration_s,
            cooldown_s=cooldown_s,
            repeats=repeats,
            arming_delay_sec=arming_delay_sec,
        )
        return cls(
            pair_id=pair_id,
            duration_s=duration_s,
            cooldown_s=cooldown_s,
            order=order,
            repeats=repeats,
            lambda_per_client=lambda_per_client,
            heavy_ratio=heavy_ratio,
            base_seed=base_seed,
            load_source=load_source,
            arming_delay_sec=arming_delay_sec,
            idle_cpu_threshold_pct=idle_cpu_threshold_pct,
            cooldown_timeout_sec=cooldown_timeout_sec,
            expected_total_s=est,
            phases=tuple(phases_list),
            frozen_schedules=frozen_schedules,
        )

    def get_schedule_for_client(self, pair_index: int, client_id: str) -> list[dict[str, Any]]:
        """Return immutable copy of frozen schedule for (pair_index, client_id)."""
        cid = client_id.strip()[:64] or "client-default"
        key = (int(pair_index), cid)
        cached = self.frozen_schedules.get(key)
        if cached is not None:
            return [dict(item) for item in cached]
        pair_seed = self.base_seed + int(pair_index) * 100
        schedule = build_frozen_client_schedule(
            seed=pair_seed,
            client_id=cid,
            duration_s=self.duration_s,
            lambda_per_client=self.lambda_per_client,
            heavy_ratio=self.heavy_ratio,
        )
        # Bound cached schedules to prevent memory DoS from rotating client_ids
        if len(self.frozen_schedules) < 64 * max(1, self.repeats):
            self.frozen_schedules[key] = schedule
        return [dict(item) for item in schedule]


def compare_balance_field(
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


def _normalize_mode(raw: Any) -> str:
    m = str(raw or "").strip().lower()
    if m in ("milp", "ortools_milp"):
        return "milp"
    if m in ("round_robin", "rr"):
        return "round_robin"
    return m


def evaluate_paired_summaries(
    summary_rows: list[dict[str, Any]],
    *,
    log_rows: list[dict[str, Any]] | None = None,
    pair_id: str | None = None,
    aborted_pairs_by_id: dict[str, set[int]] | None = None,
) -> dict[str, Any]:
    """Evaluate paired test_summary rows into validity badges, 95% t-CIs, and fixed balance verdict."""
    paired_rows = [r for r in summary_rows if str(r.get("pair_id") or "").strip()]
    aborted_map = aborted_pairs_by_id or {}

    target_pair_id = (pair_id or "").strip()
    if not target_pair_id:
        if paired_rows:
            target_pair_id = str(paired_rows[-1].get("pair_id", "")).strip()
        elif aborted_map:
            target_pair_id = list(aborted_map.keys())[-1]

    if not target_pair_id:
        return {
            "pair_id": None,
            "aborted": False,
            "status": "no_paired_runs",
            "verdict": None,
            "valid_pair_count": 0,
            "invalid_pair_count": 0,
            "min_valid_pairs": BALANCE_MIN_VALID_PAIRS,
            "milp_field_wins": 0,
            "rr_field_wins": 0,
            "field_ties": 0,
            "fields": {},
            "informational": {},
            "pairs": [],
            "correlation_note": CORRELATION_NOTE,
            "latency_note": LATENCY_NOTE,
        }

    matching = [r for r in paired_rows if str(r.get("pair_id") or "").strip() == target_pair_id]
    aborted_indices = set(aborted_map.get(target_pair_id, set()))

    # Optional log task-type counts per test_id for exact light/heavy parity validation
    log_counts_by_tid: dict[str, tuple[int, int]] = {}
    if log_rows:
        for lr in log_rows:
            tid = str(lr.get("test_id") or "").strip()
            if not tid or tid == "none":
                continue
            l_cnt, h_cnt = log_counts_by_tid.get(tid, (0, 0))
            ttype = str(lr.get("task_type") or "").strip().lower()
            if ttype in ("heavy", "hash", "hashing"):
                h_cnt += 1
            else:
                l_cnt += 1
            log_counts_by_tid[tid] = (l_cnt, h_cnt)

    by_idx: dict[int, dict[str, dict[str, Any]]] = {}
    for row in matching:
        pidx = _safe_int(row.get("pair_index"), -1)
        if pidx < 0:
            continue
        mode_key = _normalize_mode(row.get("mode"))
        by_idx.setdefault(pidx, {})[mode_key] = row

    all_indices = sorted(set(by_idx.keys()) | aborted_indices)
    pairs_out: list[dict[str, Any]] = []
    valid_recs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    valid_pair_entries: list[dict[str, Any]] = []

    for pidx in all_indices:
        modes = by_idx.get(pidx, {})
        m_row = modes.get("milp")
        r_row = modes.get("round_robin")
        phase_order = str(
            (m_row or r_row or {}).get("phase_order") or ""
        ).strip()
        reasons: list[str] = []

        if pidx in aborted_indices:
            reasons.append("aborted before pair completed")
        if m_row is None or r_row is None:
            reasons.append("incomplete pair (missing milp or round_robin phase)")

        if m_row is not None and r_row is not None:
            m_req = _safe_int(m_row.get("requests"))
            r_req = _safe_int(r_row.get("requests"))
            m_cli = _safe_int(m_row.get("clients_seen"))
            r_cli = _safe_int(r_row.get("clients_seen"))
            if m_req != r_req:
                reasons.append(f"requests mismatch (milp={m_req}, rr={r_req})")
            if m_req <= 0 or r_req <= 0:
                reasons.append(f"zero requests recorded (milp={m_req}, rr={r_req})")
            if m_cli != r_cli:
                reasons.append(f"clients_seen mismatch (milp={m_cli}, rr={r_cli})")
            if m_cli <= 0 or r_cli <= 0:
                reasons.append(f"clients_seen <= 0 (milp={m_cli}, rr={r_cli})")

            m_tid = str(m_row.get("test_id") or "")
            r_tid = str(r_row.get("test_id") or "")
            if m_tid in log_counts_by_tid and r_tid in log_counts_by_tid:
                ml, mh = log_counts_by_tid[m_tid]
                rl, rh = log_counts_by_tid[r_tid]
                if ml != rl:
                    reasons.append(f"light task count mismatch (milp={ml}, rr={rl})")
                if mh != rh:
                    reasons.append(f"heavy task count mismatch (milp={mh}, rr={rh})")

        is_valid = len(reasons) == 0 and m_row is not None and r_row is not None
        pair_fields: dict[str, dict[str, Any]] = {}
        pair_verdict: str | None = None
        if is_valid and m_row is not None and r_row is not None:
            m_wins = 0
            r_wins = 0
            for key in BALANCE_PRIMARY_FIELDS:
                cmp_res = compare_balance_field(
                    _safe_float(m_row.get(key)),
                    _safe_float(r_row.get(key)),
                )
                pair_fields[key] = cmp_res
                if cmp_res["winner"] == "MILP":
                    m_wins += 1
                elif cmp_res["winner"] == "RR":
                    r_wins += 1
            if m_wins >= 4 and r_wins < m_wins:
                pair_verdict = "MILP better balanced"
            elif r_wins >= 4 and m_wins < r_wins:
                pair_verdict = "RR better balanced"
            else:
                pair_verdict = "No clear difference"
            valid_recs.append((m_row, r_row))

        entry = {
            "pair_index": pidx,
            "phase_order": phase_order,
            "valid": is_valid,
            "invalid_reasons": reasons,
            "milp_test_id": m_row.get("test_id") if m_row else None,
            "rr_test_id": r_row.get("test_id") if r_row else None,
            "fields": pair_fields,
            "verdict": pair_verdict,
        }
        pairs_out.append(entry)
        if is_valid:
            valid_pair_entries.append(entry)

    field_stats: dict[str, dict[str, Any]] = {}
    milp_field_wins = 0
    rr_field_wins = 0
    field_ties = 0
    for key in BALANCE_PRIMARY_FIELDS:
        m_vals = [_safe_float(m.get(key)) for m, _r in valid_recs]
        r_vals = [_safe_float(r.get(key)) for _m, r in valid_recs]
        m_mean, m_sd, m_lo, m_hi = compute_mean_ci95(m_vals)
        r_mean, r_sd, r_lo, r_hi = compute_mean_ci95(r_vals)
        m_won = sum(1 for p in valid_pair_entries if p["fields"][key]["winner"] == "MILP")
        r_won = sum(1 for p in valid_pair_entries if p["fields"][key]["winner"] == "RR")
        t_cnt = sum(1 for p in valid_pair_entries if p["fields"][key]["winner"] == "Tie")
        mean_cmp = compare_balance_field(m_mean, r_mean)
        if valid_recs:
            if mean_cmp["winner"] == "MILP":
                milp_field_wins += 1
            elif mean_cmp["winner"] == "RR":
                rr_field_wins += 1
            else:
                field_ties += 1
        field_stats[key] = {
            "label": BALANCE_FIELD_LABELS[key],
            "milp_mean": m_mean,
            "milp_sd": m_sd,
            "milp_ci95_low": m_lo,
            "milp_ci95_high": m_hi,
            "rr_mean": r_mean,
            "rr_sd": r_sd,
            "rr_ci95_low": r_lo,
            "rr_ci95_high": r_hi,
            "mean_pct_diff": mean_cmp["pct_diff"],
            "winner": mean_cmp["winner"] if valid_recs else "Tie",
            "milp_pairs_won": m_won,
            "rr_pairs_won": r_won,
            "ties": t_cnt,
        }

    info_stats: dict[str, dict[str, Any]] = {}
    for key, label, lower_is_better in INFO_FIELDS_SPEC:
        m_vals = [_safe_float(m.get(key)) for m, _r in valid_recs]
        r_vals = [_safe_float(r.get(key)) for _m, r in valid_recs]
        m_mean = round(float(statistics.mean(m_vals)), 2) if m_vals else 0.0
        r_mean = round(float(statistics.mean(r_vals)), 2) if r_vals else 0.0
        if abs(r_mean) <= BALANCE_ABS_EPS:
            pct_diff = 0.0 if abs(m_mean) <= BALANCE_ABS_EPS else None
        else:
            pct_diff = round(((m_mean - r_mean) / abs(r_mean)) * 100.0, 2)
        info_stats[key] = {
            "label": label,
            "lower_is_better": lower_is_better,
            "milp_mean": m_mean,
            "rr_mean": r_mean,
            "pct_diff": pct_diff,
        }

    valid_n = len(valid_pair_entries)
    invalid_n = len(pairs_out) - valid_n
    if valid_n < BALANCE_MIN_VALID_PAIRS:
        status_str = "insufficient data"
        verdict_val: str | None = None
    else:
        status_str = "evaluated"
        if milp_field_wins >= 4 and rr_field_wins < milp_field_wins:
            verdict_val = "MILP better balanced"
        elif rr_field_wins >= 4 and milp_field_wins < rr_field_wins:
            verdict_val = "RR better balanced"
        else:
            verdict_val = "No clear difference"

    return {
        "pair_id": target_pair_id,
        "aborted": len(aborted_indices) > 0,
        "status": status_str,
        "verdict": verdict_val,
        "valid_pair_count": valid_n,
        "invalid_pair_count": invalid_n,
        "min_valid_pairs": BALANCE_MIN_VALID_PAIRS,
        "milp_field_wins": milp_field_wins,
        "rr_field_wins": rr_field_wins,
        "field_ties": field_ties,
        "fields": field_stats,
        "informational": info_stats,
        "pairs": pairs_out,
        "correlation_note": CORRELATION_NOTE,
        "latency_note": LATENCY_NOTE,
    }
