import React from "react";
import { Download } from "lucide-react";
import type { TestSummaryRow } from "../lib/api";

interface SummaryComparisonPanelProps {
  summaryRows: TestSummaryRow[];
  summaryError: string | null;
  onRefresh: () => void;
  onDownload: (file: "summary" | "log") => void;
  showDownloads?: boolean;
}

const calcDiffPct = (milpVal: number, rrVal: number): number | null => {
  if (!Number.isFinite(milpVal) || !Number.isFinite(rrVal) || rrVal === 0) {
    return null;
  }
  return ((milpVal - rrVal) / rrVal) * 100;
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

export const SummaryComparisonPanel: React.FC<SummaryComparisonPanelProps> = ({
  summaryRows,
  summaryError,
  onRefresh,
  onDownload,
  showDownloads = true,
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
          <p className="text-xs text-[#78716C] mt-0.5">
            Live test results from test_summary.csv comparing OR-Tools MILP vs
            Round Robin with difference %.
          </p>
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
                onClick={() => onDownload("summary")}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#E8F3F5] text-[#0F5C6E] border border-[#D6CFC2] hover:border-[#B8DCE3] flex items-center gap-1.5 transition-colors"
              >
                <Download className="w-3.5 h-3.5" />
                <span>test_summary.csv</span>
              </button>
              <button
                type="button"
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
      ) : summaryRows.length === 0 ? (
        <div className="p-8 text-center text-xs text-[#78716C] rounded-xl bg-[#FAF7F2] border border-dashed border-[#D6CFC2]">
          No completed tests yet
        </div>
      ) : (
        <div className="space-y-5">
          {latestMilpSummary && latestRrSummary ? (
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
                    <th className="py-2.5 px-3">Difference %</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#EFEAE0]">
                  <tr>
                    <td className="py-2.5 px-3 font-medium text-[#44403C]">
                      Avg Latency (avg_ms, ok only)
                    </td>
                    <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                      {Number(latestMilpSummary.avg_ms).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3 text-[#57534E]">
                      {Number(latestRrSummary.avg_ms).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3">
                      {renderPctDelta(
                        Number(latestMilpSummary.avg_ms),
                        Number(latestRrSummary.avg_ms),
                        { lowerIsBetter: true, betterLabel: "(Faster)" }
                      )}
                    </td>
                  </tr>

                  <tr>
                    <td className="py-2.5 px-3 font-medium text-[#44403C]">
                      P95 Latency (p95_ms, ok only)
                    </td>
                    <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                      {Number(latestMilpSummary.p95_ms).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3 text-[#57534E]">
                      {Number(latestRrSummary.p95_ms).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3">
                      {renderPctDelta(
                        Number(latestMilpSummary.p95_ms),
                        Number(latestRrSummary.p95_ms),
                        {
                          lowerIsBetter: true,
                          betterLabel: "(Lower Tail Latency)",
                        }
                      )}
                    </td>
                  </tr>

                  <tr>
                    <td className="py-2.5 px-3 font-medium text-[#44403C]">
                      Failed Requests (failed)
                    </td>
                    <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                      {latestMilpSummary.failed}
                    </td>
                    <td className="py-2.5 px-3 text-[#57534E]">
                      {latestRrSummary.failed}
                    </td>
                    <td className="py-2.5 px-3">
                      {(() => {
                        const milpFail = Number(latestMilpSummary.failed) || 0;
                        const rrFail = Number(latestRrSummary.failed) || 0;
                        if (milpFail === rrFail) {
                          return (
                            <span className="text-[#57534E] font-medium">
                              Equal ({milpFail})
                            </span>
                          );
                        }
                        if (milpFail < rrFail) {
                          return (
                            <span className="text-[#15803D] font-semibold">
                              -{rrFail - milpFail} fewer failures
                            </span>
                          );
                        }
                        return (
                          <span className="text-[#B91C1C] font-semibold">
                            +{milpFail - rrFail} more failures
                          </span>
                        );
                      })()}
                    </td>
                  </tr>

                  {(latestMilpSummary.rejected_503_count !== undefined ||
                    latestRrSummary.rejected_503_count !== undefined) && (
                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        503 Rejections (rejected_503_count)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {Number(latestMilpSummary.rejected_503_count ?? 0)} (
                        {Number(latestMilpSummary.rejection_rate_pct ?? 0).toFixed(1)}%)
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {Number(latestRrSummary.rejected_503_count ?? 0)} (
                        {Number(latestRrSummary.rejection_rate_pct ?? 0).toFixed(1)}%)
                      </td>
                      <td className="py-2.5 px-3">
                        {(() => {
                          const milpRej =
                            Number(latestMilpSummary.rejected_503_count ?? 0) || 0;
                          const rrRej =
                            Number(latestRrSummary.rejected_503_count ?? 0) || 0;
                          if (milpRej === rrRej) {
                            return (
                              <span className="text-[#57534E] font-medium">
                                Equal ({milpRej})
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

                  {(latestMilpSummary.goodput_rps !== undefined ||
                    latestRrSummary.goodput_rps !== undefined) && (
                    <tr>
                      <td className="py-2.5 px-3 font-medium text-[#44403C]">
                        Goodput (goodput_rps, ok/s)
                      </td>
                      <td className="py-2.5 px-3 text-[#1C1917] font-semibold">
                        {Number(
                          latestMilpSummary.goodput_rps ??
                            latestMilpSummary.throughput_rps
                        ).toFixed(2)}{" "}
                        req/s
                      </td>
                      <td className="py-2.5 px-3 text-[#57534E]">
                        {Number(
                          latestRrSummary.goodput_rps ??
                            latestRrSummary.throughput_rps
                        ).toFixed(2)}{" "}
                        req/s
                      </td>
                      <td className="py-2.5 px-3">
                        {renderPctDelta(
                          Number(
                            latestMilpSummary.goodput_rps ??
                              latestMilpSummary.throughput_rps
                          ),
                          Number(
                            latestRrSummary.goodput_rps ??
                              latestRrSummary.throughput_rps
                          ),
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
                      {Number(latestMilpSummary.busy_time_stddev).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3 text-[#57534E]">
                      {Number(latestRrSummary.busy_time_stddev).toFixed(2)} ms
                    </td>
                    <td className="py-2.5 px-3">
                      {renderPctDelta(
                        Number(latestMilpSummary.busy_time_stddev),
                        Number(latestRrSummary.busy_time_stddev),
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
                      {Number(latestMilpSummary.throughput_rps).toFixed(2)} req/s
                    </td>
                    <td className="py-2.5 px-3 text-[#57534E]">
                      {Number(latestRrSummary.throughput_rps).toFixed(2)} req/s
                    </td>
                    <td className="py-2.5 px-3">
                      {renderPctDelta(
                        Number(latestMilpSummary.throughput_rps),
                        Number(latestRrSummary.throughput_rps),
                        { lowerIsBetter: null }
                      )}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          ) : null}

          <div className="space-y-2">
            <h4 className="text-xs font-medium uppercase text-[#57534E] tracking-wider">
              All Completed Test Summaries ({summaryRows.length} runs)
            </h4>
            <div className="overflow-x-auto border border-[#E5DFD3] rounded-xl">
              <table className="w-full text-left text-xs font-mono border-collapse tabular-nums">
                <thead>
                  <tr className="bg-[#F3EFE6] text-[#57534E] border-b border-[#E5DFD3]">
                    <th className="py-2 px-3">Test ID</th>
                    <th className="py-2 px-3">Mode</th>
                    <th className="py-2 px-3">Duration</th>
                    <th className="py-2 px-3">Reqs</th>
                    <th className="py-2 px-3">Failed</th>
                    <th className="py-2 px-3">Clients Seen</th>
                    <th className="py-2 px-3">Avg Latency</th>
                    <th className="py-2 px-3">P95 Latency</th>
                    <th className="py-2 px-3">Busy StdDev</th>
                    <th className="py-2 px-3">Throughput</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#EFEAE0]">
                  {summaryRows.map((r, i) => (
                    <tr key={r.test_id || i} className="hover:bg-[#FAF7F2] transition-colors">
                      <td className="py-2 px-3 text-[#0F5C6E] font-medium">
                        {r.test_id}
                      </td>
                      <td className="py-2 px-3">
                        <span
                          className={`px-2 py-0.5 rounded text-[10px] font-medium ${
                            r.mode === "milp" || r.mode === "ortools_milp"
                              ? "bg-[#E8F3F5] text-[#0F5C6E] border border-[#B8DCE3]"
                              : "bg-[#FEF3C7] text-[#B45309] border border-[#FDE68A]"
                          }`}
                        >
                          {r.mode}
                        </span>
                      </td>
                      <td className="py-2 px-3 text-[#57534E]">{r.duration_s}s</td>
                      <td className="py-2 px-3 text-[#1C1917] font-semibold">
                        {r.requests}
                      </td>
                      <td
                        className={`py-2 px-3 ${
                          Number(r.failed) > 0
                            ? "text-[#B91C1C] font-semibold"
                            : "text-[#15803D]"
                        }`}
                      >
                        {r.failed}
                      </td>
                      <td className="py-2 px-3 text-[#57534E]">
                        {r.clients_seen && r.clients_seen !== "" ? r.clients_seen : "—"}
                      </td>
                      <td className="py-2 px-3 text-[#1C1917]">
                        {Number(r.avg_ms).toFixed(1)} ms
                      </td>
                      <td className="py-2 px-3 text-[#1C1917]">
                        {Number(r.p95_ms).toFixed(1)} ms
                      </td>
                      <td className="py-2 px-3 text-[#1C1917]">
                        {Number(r.busy_time_stddev).toFixed(1)} ms
                      </td>
                      <td className="py-2 px-3 text-[#57534E]">
                        {Number(r.throughput_rps).toFixed(1)} rps
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </section>
  );
};
