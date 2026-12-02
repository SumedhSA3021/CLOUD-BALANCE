import React from "react";
import { Download } from "lucide-react";
import type {
  PairedBalanceFieldStat,
  PairedResultsResponse,
  TestSummaryRow,
} from "../lib/api";

interface SummaryComparisonPanelProps {
  summaryRows: TestSummaryRow[];
  summaryError: string | null;
  onRefresh: () => void;
  onDownload: (file: "summary" | "log") => void;
  showDownloads?: boolean;
  pairedResults?: PairedResultsResponse | null;
  singleTableOnly?: boolean;
  opsMode?: "single" | "paired";
}

const BALANCE_FIELDS: ReadonlyArray<{
  key: keyof TestSummaryRow;
  label: string;
  unit: string;
  digits: number;
}> = [
  { key: "cpu_stddev_mean", label: "CPU StdDev Mean", unit: "%", digits: 2 },
  { key: "cpu_peak_max", label: "CPU Peak Max", unit: "%", digits: 2 },
  { key: "cpu_imbalance_mean", label: "CPU Imbalance Mean", unit: "%", digits: 2 },
  { key: "busy_time_cv", label: "Worker Busy Time CV (ok only)", unit: "", digits: 4 },
  { key: "heavy_count_spread", label: "Heavy Task Spread (ok only)", unit: "", digits: 2 },
  { key: "task_count_spread", label: "Task Count Spread (ok only)", unit: "", digits: 2 },
  { key: "max_queue_ms", label: "Max Queue Wait (ok only)", unit: " ms", digits: 2 },
];

const DEFAULT_CORRELATION_NOTE =
  "cpu_stddev_mean and cpu_imbalance_mean are strongly related, so the 7 fields are not 7 independent signals.";
const DEFAULT_LATENCY_NOTE = "MILP optimizes load balance, not latency.";

const calcDiffPct = (milpVal: number, rrVal: number): number | null => {
  if (!Number.isFinite(milpVal) || !Number.isFinite(rrVal) || rrVal === 0) {
    return null;
  }
  return ((milpVal - rrVal) / rrVal) * 100;
};

const compareLowerWins = (
  milpVal: number,
  rrVal: number
): { winner: "MILP" | "RR" | "Tie"; pctDiff: number | null } => {
  const absEps = 1e-6;
  const relTol = 0.02;
  const diff = milpVal - rrVal;
  const absDiff = Math.abs(diff);
  const scale = Math.max(Math.abs(milpVal), Math.abs(rrVal));
  const pctDiff =
    Math.abs(rrVal) <= absEps
      ? Math.abs(milpVal) <= absEps
        ? 0.0
        : null
      : ((milpVal - rrVal) / Math.abs(rrVal)) * 100;

  if (scale <= absEps || absDiff <= absEps || absDiff / scale < relTol) {
    return { winner: "Tie", pctDiff };
  }
  return { winner: milpVal < rrVal ? "MILP" : "RR", pctDiff };
};

interface PctDeltaOptions {
  lowerIsBetter: boolean | null;
  betterLabel?: string;
  worseClass?: string;
  zeroLabel?: string;
}

const renderPctDelta = (
  milpVal: number,
  rrVal: number,
  {
    lowerIsBetter,
    betterLabel = "",
    worseClass = "text-[#B91C1C]",
    zeroLabel = "Equal (0)",
  }: PctDeltaOptions
): React.ReactNode => {
  if (!Number.isFinite(milpVal) || !Number.isFinite(rrVal)) {
    return <span className="text-[#57534E] font-medium">N/A</span>;
  }
  if (milpVal === 0 && rrVal === 0) {
    return <span className="text-[#57534E] font-medium">{zeroLabel}</span>;
  }
  const diff = calcDiffPct(milpVal, rrVal);
  if (diff === null) {
    return <span className="text-[#57534E] font-medium">N/A (baseline 0)</span>;
  }
  const rounded = Number(diff.toFixed(1));
  if (rounded === 0) {
    return <span className="text-[#57534E] font-medium">0.0% (Equal)</span>;
  }
  const formatted = diff > 0 ? `+${diff.toFixed(1)}%` : `${diff.toFixed(1)}%`;
  const isBetter =
    lowerIsBetter === null ? null : lowerIsBetter ? diff < 0 : diff > 0;
  if (isBetter === true) {
    return (
      <span className="font-semibold text-[#15803D]">
        {formatted}
        {betterLabel ? ` ${betterLabel}` : ""}
      </span>
    );
  }
  if (isBetter === false) {
    return <span className={`font-semibold ${worseClass}`}>{formatted}</span>;
  }
  return <span className="font-semibold text-[#44403C]">{formatted}</span>;
};

const renderWinnerPill = (winner: "MILP" | "RR" | "Tie"): React.ReactNode => {
  if (winner === "MILP") {
    return (
      <span className="px-2 py-0.5 rounded text-[11px] font-semibold bg-[#E8F3F5] text-[#0F5C6E] border border-[#B8DCE3]">
        MILP
      </span>
    );
  }
  if (winner === "RR") {
    return (
      <span className="px-2 py-0.5 rounded text-[11px] font-semibold bg-[#FEF3C7] text-[#B45309] border border-[#FDE68A]">
        RR
      </span>
    );
  }
  return (
    <span className="px-2 py-0.5 rounded text-[11px] font-medium bg-[#F3EFE6] text-[#57534E] border border-[#D6CFC2]">
      Tie
    </span>
  );
};

const renderInfoPill = (): React.ReactNode => (
  <span className="px-2 py-0.5 rounded text-[11px] font-medium bg-[#FAF7F2] text-[#78716C] border border-[#E5DFD3]">
    Info
  </span>
);

const fmtNum = (
  raw: string | number | undefined,
  digits: number,
  suffix: string
): string => {
  if (raw === undefined || raw === "") return "—";
  const num = Number(raw);
  return Number.isFinite(num) ? `${num.toFixed(digits)}${suffix}` : "—";
};

const formatOkCount = (row: TestSummaryRow): string => {
  if (row.ok_count !== undefined && row.ok_count !== "") {
    return row.ok_count;
  }
  const reqNum = Number(row.requests);
  const failNum = Number(row.failed);
  if (Number.isFinite(reqNum) && Number.isFinite(failNum)) {
    return String(Math.max(0, reqNum - failNum));
  }
  return "—";
};

export const SummaryComparisonPanel: React.FC<SummaryComparisonPanelProps> = ({
  summaryRows,
  summaryError,
  onRefresh,
  onDownload,
  showDownloads = true,
  pairedResults = null,
  singleTableOnly = false,
  opsMode,
}) => {
  const latestMilpSummary = summaryRows
    .slice()
    .reverse()
    .find((r) => {
      const m = r.mode?.toLowerCase();
      return m === "milp" || m === "ortools_milp";
    });
  const latestRrSummary = summaryRows
    .slice()
    .reverse()
    .find((r) => {
      const m = r.mode?.toLowerCase();
      return m === "round_robin" || m === "rr";
    });

  const latestSummaryRow =
    summaryRows.length > 0 ? summaryRows[summaryRows.length - 1] : undefined;
  const pairedMatchesLatest =
    summaryRows.length === 0 ||
    Boolean(
      latestSummaryRow?.pair_id &&
        pairedResults?.pair_id &&
        latestSummaryRow.pair_id === pairedResults.pair_id
    );
  const hasPairedEval = Boolean(
    pairedResults &&
      pairedResults.pair_id &&
      pairedResults.status !== "no_paired_runs" &&
      pairedMatchesLatest
  );

  const pairedInfo = hasPairedEval ? pairedResults?.informational : undefined;
  const usePairedInfoMeans = Boolean(
    hasPairedEval &&
      pairedResults &&
      pairedResults.valid_pair_count > 0 &&
      pairedInfo &&
      Object.keys(pairedInfo).length > 0
  );
  const pairedSameIdMilp = hasPairedEval
    ? summaryRows
        .slice()
        .reverse()
        .find((r) => {
          const m = r.mode?.toLowerCase();
          return (
            r.pair_id === pairedResults?.pair_id &&
            (m === "milp" || m === "ortools_milp")
          );
        })
    : undefined;
  const pairedSameIdRr = hasPairedEval
    ? summaryRows
        .slice()
        .reverse()
        .find((r) => {
          const m = r.mode?.toLowerCase();
          return (
            r.pair_id === pairedResults?.pair_id &&
            (m === "round_robin" || m === "rr")
          );
        })
    : undefined;

  const infoSource = (() => {
    if (usePairedInfoMeans && pairedInfo) {
      return {
        avgMilp: pairedInfo.avg_ms?.milp_mean ?? 0,
        avgRr: pairedInfo.avg_ms?.rr_mean ?? 0,
        p95Milp: pairedInfo.p95_ms?.milp_mean ?? 0,
        p95Rr: pairedInfo.p95_ms?.rr_mean ?? 0,
        failedMilp: pairedInfo.failed?.milp_mean ?? 0,
        failedRr: pairedInfo.failed?.rr_mean ?? 0,
        rejMilp: pairedInfo.rejected_503_count?.milp_mean ?? 0,
        rejRr: pairedInfo.rejected_503_count?.rr_mean ?? 0,
        rejRateMilp: pairedInfo.rejection_rate_pct?.milp_mean ?? 0,
        rejRateRr: pairedInfo.rejection_rate_pct?.rr_mean ?? 0,
        showRej: true,
        goodputMilp:
          pairedInfo.goodput_rps?.milp_mean ??
          pairedInfo.throughput_rps?.milp_mean ??
          0,
        goodputRr:
          pairedInfo.goodput_rps?.rr_mean ??
          pairedInfo.throughput_rps?.rr_mean ??
          0,
        showGoodput: true,
        busyStdMilp: pairedInfo.busy_time_stddev?.milp_mean ?? 0,
        busyStdRr: pairedInfo.busy_time_stddev?.rr_mean ?? 0,
        tpMilp: pairedInfo.throughput_rps?.milp_mean ?? 0,
        tpRr: pairedInfo.throughput_rps?.rr_mean ?? 0,
        isPairedMeans: true,
      };
    }
    if (hasPairedEval && pairedResults && pairedResults.valid_pair_count === 0) {
      return null;
    }
    const mRow = hasPairedEval ? pairedSameIdMilp : latestMilpSummary;
    const rRow = hasPairedEval ? pairedSameIdRr : latestRrSummary;
    if (!mRow || !rRow) {
      return null;
    }
    return {
      avgMilp: Number(mRow.avg_ms),
      avgRr: Number(rRow.avg_ms),
      p95Milp: Number(mRow.p95_ms),
      p95Rr: Number(rRow.p95_ms),
      failedMilp: Number(mRow.failed) || 0,
      failedRr: Number(rRow.failed) || 0,
      rejMilp: Number(mRow.rejected_503_count ?? 0) || 0,
      rejRr: Number(rRow.rejected_503_count ?? 0) || 0,
      rejRateMilp: Number(mRow.rejection_rate_pct ?? 0) || 0,
      rejRateRr: Number(rRow.rejection_rate_pct ?? 0) || 0,
      showRej:
        mRow.rejected_503_count !== undefined ||
        rRow.rejected_503_count !== undefined,
      goodputMilp: Number(mRow.goodput_rps ?? mRow.throughput_rps),
      goodputRr: Number(rRow.goodput_rps ?? rRow.throughput_rps),
      showGoodput:
        mRow.goodput_rps !== undefined || rRow.goodput_rps !== undefined,
      busyStdMilp: Number(mRow.busy_time_stddev),
      busyStdRr: Number(rRow.busy_time_stddev),
      tpMilp: Number(mRow.throughput_rps),
      tpRr: Number(rRow.throughput_rps),
      isPairedMeans: false,
    };
  })();

  const formatCount = (val: number) =>
    Number.isInteger(val) ? String(val) : val.toFixed(2);

  const renderBalanceRow = (
    key: keyof TestSummaryRow,
    label: string,
    unit: string,
    digits: number
  ) => {
    const pField: PairedBalanceFieldStat | undefined = hasPairedEval
      ? pairedResults?.fields?.[String(key)]
      : undefined;

    let milpVal = 0;
    let rrVal = 0;
    let winner: "MILP" | "RR" | "Tie" = "Tie";
    let pctDiff: number | null = 0;
    let pairBreakdown: string | null = null;

    if (pField) {
      milpVal = pField.milp_mean;
      rrVal = pField.rr_mean;
      winner = pField.winner;
      pctDiff = pField.mean_pct_diff;
      pairBreakdown = `${pField.milp_pairs_won}/${pField.ties}/${pField.rr_pairs_won}`;
    } else if (latestMilpSummary && latestRrSummary) {
      milpVal = Number(latestMilpSummary[key] ?? 0) || 0;
      rrVal = Number(latestRrSummary[key] ?? 0) || 0;
      const cmp = compareLowerWins(milpVal, rrVal);
      winner = cmp.winner;
      pctDiff = cmp.pctDiff;
    }

    const diffText =
      pctDiff === null
        ? "N/A"
        : `${pctDiff > 0 ? "+" : ""}${pctDiff.toFixed(1)}%`;

    return (
      <tr key={String(key)}>
        <td className="py-2.5 px-3 font-medium text-[#44403C]">
          {label}
          {pairBreakdown ? (
            <span className="ml-2 text-[10px] text-[#78716C]">
              (M/T/R: {pairBreakdown})
            </span>
          ) : null}
        </td>
        <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
          {milpVal.toFixed(digits)}
          {unit}
        </td>
        <td className="py-2.5 px-3 text-[#57534E]">
          {rrVal.toFixed(digits)}
          {unit}
        </td>
        <td className="py-2.5 px-3">{renderWinnerPill(winner)}</td>
        <td className="py-2.5 px-3 text-[#44403C] font-semibold">{diffText}</td>
      </tr>
    );
  };

  const verdictText = hasPairedEval
    ? pairedResults?.verdict
      ? `${pairedResults.verdict} (MILP ${pairedResults.milp_field_wins}/7 · RR ${pairedResults.rr_field_wins}/7 · Tie ${pairedResults.field_ties}/7 · ${pairedResults.valid_pair_count} valid pairs)`
      : `Insufficient data (${pairedResults?.valid_pair_count ?? 0}/${pairedResults?.min_valid_pairs ?? 3} valid pairs)`
    : "Single-run preview (use MILP vs RR paired mode for verdict)";

  const resolvedOpsMode: "single" | "paired" =
    opsMode ?? (hasPairedEval ? "paired" : "single");

  const subtitleText = singleTableOnly
    ? resolvedOpsMode === "paired"
      ? "Live paired results for the current session only (previous CSV history is excluded)."
      : "Live results for tests run in this session only (previous CSV history is excluded)."
    : "Live test results from test_summary.csv comparing OR-Tools MILP vs Round Robin (load balance separated from latency/reliability).";

  const renderFailedDelta = (milpFail: number, rrFail: number): React.ReactNode => {
    if (Math.abs(milpFail - rrFail) < 1e-6) {
      return (
        <span className="text-[#57534E] font-medium">
          Equal ({formatCount(milpFail)})
        </span>
      );
    }
    if (milpFail < rrFail) {
      return (
        <span className="text-[#15803D] font-semibold">
          -{formatCount(rrFail - milpFail)} fewer failures
        </span>
      );
    }
    return (
      <span className="text-[#B91C1C] font-semibold">
        +{formatCount(milpFail - rrFail)} more failures
      </span>
    );
  };

  const renderRejectionDelta = (milpRej: number, rrRej: number): React.ReactNode => {
    if (Math.abs(milpRej - rrRej) < 1e-6) {
      return (
        <span className="text-[#57534E] font-medium">
          Equal ({formatCount(milpRej)})
        </span>
      );
    }
    return renderPctDelta(milpRej, rrRej, {
      lowerIsBetter: true,
      betterLabel: "(Fewer Rejections)",
    });
  };

  const renderLatestRunTable = (
    row: TestSummaryRow,
    testId?: string
  ): React.ReactNode => {
    const modeLower = String(row.mode ?? "").toLowerCase();
    const isMilpRow = modeLower === "milp" || modeLower === "ortools_milp";
    return (
      <div className="overflow-x-auto border border-[#E5DFD3] rounded-xl">
        <table
          data-testid={testId}
          className="w-full text-left text-xs font-mono border-collapse tabular-nums"
        >
          <thead>
            <tr className="bg-[#F3EFE6] text-[#57534E] border-b border-[#E5DFD3]">
              <th scope="col" className="py-2.5 px-3">Test ID</th>
              <th scope="col" className="py-2.5 px-3">Mode</th>
              <th scope="col" className="py-2.5 px-3">Duration</th>
              <th scope="col" className="py-2.5 px-3">Reqs</th>
              <th scope="col" className="py-2.5 px-3">OK</th>
              <th scope="col" className="py-2.5 px-3">Failed</th>
              <th scope="col" className="py-2.5 px-3">Clients</th>
              <th scope="col" className="py-2.5 px-3">Avg Latency</th>
              <th scope="col" className="py-2.5 px-3">P95 Latency</th>
              <th scope="col" className="py-2.5 px-3">Max Queue</th>
              <th scope="col" className="py-2.5 px-3">CPU StdDev</th>
              <th scope="col" className="py-2.5 px-3">Busy StdDev</th>
              <th scope="col" className="py-2.5 px-3">Throughput</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[#EFEAE0]">
            <tr
              key={row.test_id || "latest"}
              className="hover:bg-[#FAF7F2] transition-colors"
            >
              <td className="py-2.5 px-3 text-[#0F5C6E] font-medium">
                {row.test_id || "—"}
              </td>
              <td className="py-2.5 px-3">
                <span
                  className={`px-2 py-0.5 rounded text-[10px] font-medium ${
                    isMilpRow
                      ? "bg-[#E8F3F5] text-[#0F5C6E] border border-[#B8DCE3]"
                      : "bg-[#FEF3C7] text-[#B45309] border border-[#FDE68A]"
                  }`}
                >
                  {row.mode}
                </span>
              </td>
              <td className="py-2.5 px-3 text-[#57534E]">
                {row.duration_s ? `${row.duration_s}s` : "—"}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                {row.requests || "0"}
              </td>
              <td className="py-2.5 px-3 text-[#15803D] font-semibold">
                {formatOkCount(row)}
              </td>
              <td
                className={`py-2.5 px-3 ${
                  Number(row.failed) > 0
                    ? "text-[#B91C1C] font-semibold"
                    : "text-[#15803D]"
                }`}
              >
                {row.failed || "0"}
              </td>
              <td className="py-2.5 px-3 text-[#57534E]">
                {row.clients_seen && row.clients_seen !== ""
                  ? row.clients_seen
                  : "—"}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917]">
                {fmtNum(row.avg_ms, 1, " ms")}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917]">
                {fmtNum(row.p95_ms, 1, " ms")}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917]">
                {fmtNum(row.max_queue_ms, 1, " ms")}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917]">
                {fmtNum(row.cpu_stddev_mean, 2, "%")}
              </td>
              <td className="py-2.5 px-3 text-[#1C1917]">
                {fmtNum(row.busy_time_stddev, 1, " ms")}
              </td>
              <td className="py-2.5 px-3 text-[#57534E]">
                {fmtNum(row.throughput_rps, 2, " rps")}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    );
  };

  const renderSingleSessionBody = (): React.ReactNode => {
    if (resolvedOpsMode === "single") {
      if (!latestSummaryRow) {
        return (
          <div className="p-8 text-center text-xs text-[#78716C] rounded-xl bg-[#FAF7F2] border border-dashed border-[#D6CFC2]">
            No test run in this session yet. Start a test above to view its live
            metrics here.
          </div>
        );
      }

      return renderLatestRunTable(latestSummaryRow, "ops-session-results-table");
    }

    if (!hasPairedEval || !pairedResults) {
      return (
        <div className="p-8 text-center text-xs text-[#78716C] rounded-xl bg-[#FAF7F2] border border-dashed border-[#D6CFC2]">
          No paired test run in this session yet. Start MILP vs RR above to view
          live paired results here.
        </div>
      );
    }

    return (
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="text-xs font-semibold uppercase tracking-wider text-[#1C1917]">
            Balance (verdict)
          </h4>
          <span
            data-testid="balance-verdict-badge"
            className="px-2.5 py-1 rounded-full text-xs font-mono font-semibold bg-[#F3EFE6] text-[#1C1917] border border-[#D6CFC2]"
          >
            {verdictText}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono">
          <span className="text-[#78716C]">
            Pair ID:{" "}
            <strong className="text-[#1C1917]">{pairedResults.pair_id}</strong>
          </span>
          {pairedResults.pairs.map((p) => (
            <span
              key={p.pair_index}
              title={
                p.valid
                  ? `Pair ${p.pair_index + 1} (${p.phase_order}) — ${p.verdict ?? "evaluated"}`
                  : `Invalid: ${p.invalid_reasons.join("; ")}`
              }
              className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md border ${
                p.valid
                  ? "bg-[#DCFCE7]/70 border-[#BBF7D0] text-[#15803D]"
                  : "bg-[#FEE2E2] border-[#FECACA] text-[#B91C1C]"
              }`}
            >
              <span>Pair {p.pair_index + 1}</span>
              <span className="font-bold">{p.valid ? "VALID" : "INVALID"}</span>
              {!p.valid && p.invalid_reasons.length > 0 ? (
                <span className="text-[10px] font-normal">
                  ({p.invalid_reasons[0]})
                </span>
              ) : null}
            </span>
          ))}
        </div>

        {pairedResults.valid_pair_count === 0 ? (
          <div className="p-4 bg-[#FAF8F4] border border-[#E5DFD3] rounded-xl text-xs text-[#57534E]">
            No valid paired runs yet — all pairs in this session were invalid or
            incomplete.
          </div>
        ) : (
          <div className="overflow-x-auto border border-[#E5DFD3] rounded-xl">
            <table
              data-testid="ops-session-results-table"
              className="w-full text-left text-xs font-mono border-collapse tabular-nums"
            >
              <thead>
                <tr className="border-b border-[#E5DFD3] text-[#57534E] bg-[#F3EFE6]">
                  <th scope="col" className="py-2.5 px-3">Metric</th>
                  <th
                    scope="col"
                    className="py-2.5 px-3 text-[#0F5C6E] font-semibold"
                  >
                    OR-Tools MILP
                  </th>
                  <th
                    scope="col"
                    className="py-2.5 px-3 text-[#B45309] font-semibold"
                  >
                    Round Robin
                  </th>
                  <th scope="col" className="py-2.5 px-3">Better</th>
                  <th scope="col" className="py-2.5 px-3">Difference %</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#EFEAE0]">
                {BALANCE_FIELDS.map((f) =>
                  renderBalanceRow(f.key, f.label, f.unit, f.digits)
                )}

                {infoSource && (
                  <>
                    <tr className="bg-[#FAF7F2]">
                      <td
                        colSpan={5}
                        className="py-2 px-3 text-[11px] font-semibold uppercase tracking-wider text-[#57534E]"
                      >
                        Speed and reliability (informational, not part of balance
                        verdict)
                        {infoSource.isPairedMeans
                          ? ` · Mean across ${pairedResults.valid_pair_count} valid pair(s)`
                          : ""}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Avg Latency (avg_ms, ok only)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.avgMilp.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.avgRr.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3">{renderInfoPill()}</td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.avgMilp, infoSource.avgRr, {
                          lowerIsBetter: true,
                          betterLabel: "(Faster)",
                        })}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        P95 Latency (p95_ms, ok only)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.p95Milp.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.p95Rr.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3">{renderInfoPill()}</td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.p95Milp, infoSource.p95Rr, {
                          lowerIsBetter: true,
                          betterLabel: "(Lower Tail Latency)",
                        })}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Failed Requests (failed)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {formatCount(infoSource.failedMilp)}
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {formatCount(infoSource.failedRr)}
                      </td>
                      <td className="py-2.5 px-3">{renderInfoPill()}</td>
                      <td className="py-2.5 px-3">
                        {renderFailedDelta(
                          infoSource.failedMilp,
                          infoSource.failedRr
                        )}
                      </td>
                    </tr>

                    {infoSource.showRej && (
                      <tr>
                        <td className="py-2.5 px-3 font-medium text-[#44403C]">
                          503 Rejections (rejected_503_count)
                        </td>
                        <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                          {formatCount(infoSource.rejMilp)} (
                          {infoSource.rejRateMilp.toFixed(1)}%)
                        </td>
                        <td className="py-2.5 px-3 text-[#57534E]">
                          {formatCount(infoSource.rejRr)} (
                          {infoSource.rejRateRr.toFixed(1)}%)
                        </td>
                        <td className="py-2.5 px-3">{renderInfoPill()}</td>
                        <td className="py-2.5 px-3">
                          {renderRejectionDelta(
                            infoSource.rejMilp,
                            infoSource.rejRr
                          )}
                        </td>
                      </tr>
                    )}

                    {infoSource.showGoodput && (
                      <tr>
                        <td className="py-2.5 px-3 font-medium text-[#44403C]">
                          Goodput (goodput_rps, ok/s)
                        </td>
                        <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                          {infoSource.goodputMilp.toFixed(2)} req/s
                        </td>
                        <td className="py-2.5 px-3 text-[#57534E]">
                          {infoSource.goodputRr.toFixed(2)} req/s
                        </td>
                        <td className="py-2.5 px-3">{renderInfoPill()}</td>
                        <td className="py-2.5 px-3">
                          {renderPctDelta(
                            infoSource.goodputMilp,
                            infoSource.goodputRr,
                            {
                              lowerIsBetter: false,
                              betterLabel: "(Higher Goodput)",
                            }
                          )}
                        </td>
                      </tr>
                    )}

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Throughput (throughput_rps)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.tpMilp.toFixed(2)} req/s
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.tpRr.toFixed(2)} req/s
                      </td>
                      <td className="py-2.5 px-3">{renderInfoPill()}</td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.tpMilp, infoSource.tpRr, {
                          lowerIsBetter: null,
                        })}
                      </td>
                    </tr>
                  </>
                )}
              </tbody>
            </table>
          </div>
        )}

        <div className="space-y-1 text-[11px] text-[#78716C]">
          <p>
            Note: {pairedResults.correlation_note ?? DEFAULT_CORRELATION_NOTE}
          </p>
          <p>Note: {pairedResults.latency_note ?? DEFAULT_LATENCY_NOTE}</p>
        </div>
      </div>
    );
  };

  return (
    <section
      aria-label="Test Results Comparison"
      className="p-5 rounded-2xl bg-white border border-[#E5DFD3] shadow-xs space-y-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-[#1C1917]">
            Benchmark Results &amp; Comparison
          </h3>
          <p className="text-xs text-[#78716C] mt-0.5">{subtitleText}</p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onRefresh}
            className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#F3EFE6] text-[#44403C] border border-[#D6CFC2] transition-colors"
          >
            Refresh
          </button>
          {showDownloads && (
            <>
              <button
                type="button"
                title="Download all MILP and RR single-run history"
                onClick={() => onDownload("summary")}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#E8F3F5] text-[#0F5C6E] border border-[#D6CFC2] hover:border-[#B8DCE3] flex items-center gap-1.5 transition-colors"
              >
                <Download className="w-3.5 h-3.5" />
                <span>test_summary.csv</span>
              </button>
              <button
                type="button"
                title="Download all MILP vs RR paired-run history"
                onClick={() => onDownload("log")}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#E8F3F5] text-[#0F5C6E] border border-[#D6CFC2] hover:border-[#B8DCE3] flex items-center gap-1.5 transition-colors"
              >
                <Download className="w-3.5 h-3.5" />
                <span>test_log.csv</span>
              </button>
            </>
          )}
        </div>
      </div>

      {summaryError ? (
        <div
          role="alert"
          className="p-4 text-center text-xs text-[#B91C1C] rounded-xl bg-[#FEE2E2] border border-[#FECACA]"
        >
          Could not load test summaries: {summaryError}
        </div>
      ) : singleTableOnly ? (
        renderSingleSessionBody()
      ) : summaryRows.length === 0 && !hasPairedEval ? (
        <div className="p-8 text-center text-xs text-[#78716C] rounded-xl bg-[#FAF7F2] border border-dashed border-[#D6CFC2]">
          No completed tests yet
        </div>
      ) : (
        <div className="space-y-6">
          {/* Section 1: Balance (verdict) */}
          {(hasPairedEval || (latestMilpSummary && latestRrSummary)) && (
            <div className="space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-[#1C1917]">
                  Balance (verdict)
                </h4>
                <span
                  data-testid="balance-verdict-badge"
                  className="px-2.5 py-1 rounded-full text-xs font-mono font-semibold bg-[#F3EFE6] text-[#1C1917] border border-[#D6CFC2]"
                >
                  {verdictText}
                </span>
              </div>

              {hasPairedEval && pairedResults && pairedResults.pairs.length > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono">
                  <span className="text-[#78716C]">
                    Pair ID: <strong className="text-[#1C1917]">{pairedResults.pair_id}</strong>
                  </span>
                  {pairedResults.pairs.map((p) => (
                    <span
                      key={p.pair_index}
                      title={
                        p.valid
                          ? `Pair ${p.pair_index + 1} (${p.phase_order}) — ${p.verdict ?? "evaluated"}`
                          : `Invalid: ${p.invalid_reasons.join("; ")}`
                      }
                      className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md border ${
                        p.valid
                          ? "bg-[#DCFCE7]/70 border-[#BBF7D0] text-[#15803D]"
                          : "bg-[#FEE2E2] border-[#FECACA] text-[#B91C1C]"
                      }`}
                    >
                      <span>Pair {p.pair_index + 1}</span>
                      <span className="font-bold">
                        {p.valid ? "VALID" : "INVALID"}
                      </span>
                      {!p.valid && p.invalid_reasons.length > 0 ? (
                        <span className="text-[10px] font-normal">
                          ({p.invalid_reasons[0]})
                        </span>
                      ) : null}
                    </span>
                  ))}
                </div>
              )}

              {!hasPairedEval || (pairedResults?.valid_pair_count ?? 0) > 0 ? (
                <div className="overflow-x-auto border border-[#E5DFD3] rounded-xl">
                  <table className="w-full text-left text-xs font-mono border-collapse tabular-nums">
                    <thead>
                      <tr className="border-b border-[#E5DFD3] text-[#57534E] bg-[#F3EFE6]">
                        <th scope="col" className="py-2.5 px-3">Metric</th>
                        <th scope="col" className="py-2.5 px-3 text-[#0F5C6E] font-semibold">
                          OR-Tools MILP
                        </th>
                        <th scope="col" className="py-2.5 px-3 text-[#B45309] font-semibold">
                          Round Robin
                        </th>
                        <th scope="col" className="py-2.5 px-3">Better</th>
                        <th scope="col" className="py-2.5 px-3">Difference %</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#EFEAE0]">
                      {BALANCE_FIELDS.map((f) =>
                        renderBalanceRow(f.key, f.label, f.unit, f.digits)
                      )}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="p-3 bg-[#FAF8F4] border border-[#E5DFD3] rounded-xl text-xs text-[#57534E]">
                  No valid completed pairs available for balance evaluation yet.
                </div>
              )}
              <p className="text-[11px] text-[#78716C]">
                Note: {pairedResults?.correlation_note ?? DEFAULT_CORRELATION_NOTE}
              </p>
            </div>
          )}

          {/* Section 2: Speed and reliability (informational, not part of balance verdict) */}
          {infoSource ? (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-[#57534E]">
                  Speed and reliability (informational, not part of balance verdict)
                </h4>
                {infoSource.isPairedMeans ? (
                  <span className="text-[11px] font-mono text-[#78716C]">
                    Mean across {pairedResults?.valid_pair_count ?? 0} valid pair(s)
                  </span>
                ) : null}
              </div>
              <div className="overflow-x-auto border border-[#E5DFD3] rounded-xl">
                <table className="w-full text-left text-xs font-mono border-collapse tabular-nums">
                  <thead>
                    <tr className="border-b border-[#E5DFD3] text-[#57534E] bg-[#F3EFE6]">
                      <th className="py-2.5 px-3">Metric</th>
                      <th className="py-2.5 px-3 text-[#0F5C6E] font-semibold">
                        OR-Tools MILP
                      </th>
                      <th className="py-2.5 px-3 text-[#B45309] font-semibold">
                        Round Robin
                      </th>
                      <th className="py-2.5 px-3">Delta %</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#EFEAE0]">
                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Avg Latency (avg_ms, ok only)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.avgMilp.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.avgRr.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.avgMilp, infoSource.avgRr, {
                          lowerIsBetter: true,
                          betterLabel: "(Faster)",
                        })}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        P95 Latency (p95_ms, ok only)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.p95Milp.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.p95Rr.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.p95Milp, infoSource.p95Rr, {
                          lowerIsBetter: true,
                          betterLabel: "(Lower Tail Latency)",
                        })}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Failed Requests (failed)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {formatCount(infoSource.failedMilp)}
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {formatCount(infoSource.failedRr)}
                      </td>
                      <td className="py-2.5 px-3">
                        {(() => {
                          const milpFail = infoSource.failedMilp;
                          const rrFail = infoSource.failedRr;
                          if (Math.abs(milpFail - rrFail) < 1e-6) {
                            return (
                              <span className="text-[#57534E] font-medium">
                                Equal ({formatCount(milpFail)})
                              </span>
                            );
                          }
                          if (milpFail < rrFail) {
                            return (
                              <span className="text-[#15803D] font-semibold">
                                -{formatCount(rrFail - milpFail)} fewer failures
                              </span>
                            );
                          }
                          return (
                            <span className="text-[#B91C1C] font-semibold">
                              +{formatCount(milpFail - rrFail)} more failures
                            </span>
                          );
                        })()}
                      </td>
                    </tr>

                    {infoSource.showRej && (
                      <tr>
                        <td className="py-2.5 px-3 font-medium text-[#44403C]">
                          503 Rejections (rejected_503_count)
                        </td>
                        <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                          {formatCount(infoSource.rejMilp)} (
                          {infoSource.rejRateMilp.toFixed(1)}%)
                        </td>
                        <td className="py-2.5 px-3 text-[#57534E]">
                          {formatCount(infoSource.rejRr)} (
                          {infoSource.rejRateRr.toFixed(1)}%)
                        </td>
                        <td className="py-2.5 px-3">
                          {(() => {
                            const milpRej = infoSource.rejMilp;
                            const rrRej = infoSource.rejRr;
                            if (Math.abs(milpRej - rrRej) < 1e-6) {
                              return (
                                <span className="text-[#57534E] font-medium">
                                  Equal ({formatCount(milpRej)})
                                </span>
                              );
                            }
                            return renderPctDelta(milpRej, rrRej, {
                              lowerIsBetter: true,
                              betterLabel: "(Fewer Rejections)",
                            });
                          })()}
                        </td>
                      </tr>
                    )}

                    {infoSource.showGoodput && (
                      <tr>
                        <td className="py-2.5 px-3 font-medium text-[#44403C]">
                          Goodput (goodput_rps, ok/s)
                        </td>
                        <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                          {infoSource.goodputMilp.toFixed(2)} req/s
                        </td>
                        <td className="py-2.5 px-3 text-[#57534E]">
                          {infoSource.goodputRr.toFixed(2)} req/s
                        </td>
                        <td className="py-2.5 px-3">
                          {renderPctDelta(
                            infoSource.goodputMilp,
                            infoSource.goodputRr,
                            {
                              lowerIsBetter: false,
                              betterLabel: "(Higher Goodput)",
                            }
                          )}
                        </td>
                      </tr>
                    )}

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Busy-Time Std-Dev (busy_time_stddev)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.busyStdMilp.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.busyStdRr.toFixed(2)} ms
                      </td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(
                          infoSource.busyStdMilp,
                          infoSource.busyStdRr,
                          {
                            lowerIsBetter: true,
                            betterLabel: "(Fairer Distribution)",
                            worseClass: "text-[#B45309]",
                          }
                        )}
                      </td>
                    </tr>

                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Throughput (throughput_rps)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {infoSource.tpMilp.toFixed(2)} req/s
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {infoSource.tpRr.toFixed(2)} req/s
                      </td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(infoSource.tpMilp, infoSource.tpRr, {
                          lowerIsBetter: null,
                        })}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p className="text-[11px] text-[#78716C]">
                Note: {pairedResults?.latency_note ?? DEFAULT_LATENCY_NOTE}
              </p>
            </div>
          ) : hasPairedEval ? (
            <div className="space-y-1.5">
              <h4 className="text-xs font-semibold uppercase tracking-wider text-[#57534E]">
                Speed and reliability (informational, not part of balance verdict)
              </h4>
              <div className="p-3 bg-[#FAF8F4] border border-[#E5DFD3] rounded-xl text-xs text-[#57534E]">
                No valid completed pairs available for paired speed &amp; reliability aggregation.
              </div>
              <p className="text-[11px] text-[#78716C]">
                Note: {pairedResults?.latency_note ?? DEFAULT_LATENCY_NOTE}
              </p>
            </div>
          ) : null}

          {!hasPairedEval && !(latestMilpSummary && latestRrSummary) && latestSummaryRow ? (
            <div className="space-y-2">
              <p className="text-xs text-[#78716C]">
                Showing latest completed run — run both MILP and Round Robin to compare side-by-side.
              </p>
              {renderLatestRunTable(latestSummaryRow)}
            </div>
          ) : null}
        </div>
      )}
    </section>
  );
};
