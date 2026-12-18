import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Clock,
  Download,
  Lock,
  Play,
  RefreshCw,
  Server,
  Square,
  Trash2,
  Unlock,
  Zap,
} from "lucide-react";
import {
  BarElement,
  CategoryScale,
  Chart as ChartJS,
  Legend,
  LinearScale,
  LineElement,
  PointElement,
  Title,
  Tooltip,
} from "chart.js";
import { Bar, Line } from "react-chartjs-2";
import { Header } from "../components/Header";
import { SummaryComparisonPanel } from "../components/SummaryComparisonPanel";
import { useAdminAuth } from "../context/AdminAuthContext";
import { useWebSocket } from "../hooks/useWebSocket";
import {
  ApiError,
  downloadStatsFile,
  fetchLiveDispatchStats,
  fetchPairedResults,
  fetchRegisteredClients,
  fetchStatsSummary,
  fetchTestStatus,
  resetStats,
  startAdminTest,
  startPairedAdminTest,
  stopAdminTest,
  type LiveDispatchStatsResponse,
  type PairedResultsResponse,
  type RegisteredClientsResponse,
  type TestStatusResponse,
  type TestSummaryRow,
} from "../lib/api";

ChartJS.register(
  CategoryScale,
  LinearScale,
  PointElement,
  LineElement,
  BarElement,
  Title,
  Tooltip,
  Legend
);

const WORKER_NAMES = ["worker-1", "worker-2", "worker-3"];

const getBarColor = (pct: number): string => {
  if (pct >= 85.0) return "bg-[#DC2626]";
  if (pct >= 60.0) return "bg-[#D97706]";
  return "bg-[#16A34A]";
};

export const OpsCenterPage: React.FC = () => {
  const { token, logout } = useAdminAuth();

  // Test Controls State
  const [testMode, setTestMode] = useState<"single" | "paired">("single");
  const [pairedLoadSource, setPairedLoadSource] = useState<"external" | "simulator">("simulator");
  const pairedSourceManualRef = useRef<boolean>(false);
  const [mode, setMode] = useState<string>("milp");
  const [durationSec, setDurationSec] = useState<number>(60);
  const [cooldownSec, setCooldownSec] = useState<number>(20);
  const [pairOrder, setPairOrder] = useState<"milp_first" | "rr_first" | "alternate">("alternate");
  const [repeats, setRepeats] = useState<number>(3);
  const [idleCpuThreshold, setIdleCpuThreshold] = useState<number>(10);
  const [lambdaPerClient, setLambdaPerClient] = useState<number>(3.0);
  const [heavyRatio, setHeavyRatio] = useState<number>(0.3);
  const [seed, setSeed] = useState<number>(42);
  const [armingDelaySec, setArmingDelaySec] = useState<number>(5);

  // Live Test State
  const [testStatus, setTestStatus] = useState<TestStatusResponse>({
    state: "idle",
  });
  const [readyClients, setReadyClients] = useState<RegisteredClientsResponse>({
    count: 0,
    clients: [],
    window_sec: 10,
  });
  const [countdown, setCountdown] = useState<number | null>(null);
  const [actionLoading, setActionLoading] = useState<boolean>(false);
  const [actionMessage, setActionMessage] = useState<string | null>(null);

  // Live Dispatch Stats & Summary Results State
  const [liveStats, setLiveStats] = useState<LiveDispatchStatsResponse | null>(
    null
  );
  const [summaryRows, setSummaryRows] = useState<TestSummaryRow[]>([]);
  const [pairedResults, setPairedResults] = useState<PairedResultsResponse | null>(
    null
  );
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [sessionSingleTestId, setSessionSingleTestId] = useState<string | null>(null);
  const [sessionPairId, setSessionPairId] = useState<string | null>(null);
  const sessionPairIdRef = useRef<string | null>(null);

  // WebSocket Live Snapshot for header + worker telemetry
  const { snapshot, connectionState, isStale, error: wsError } = useWebSocket(
    token,
    logout
  );
  const pollSeqRef = useRef<number>(0);

  const handleAuthError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        logout();
        return true;
      }
      return false;
    },
    [logout]
  );

  // Each endpoint has its own in-flight guard. Slow stats must not block status.
  useEffect(() => {
    function subscribe<T>(
      read: (signal: AbortSignal) => Promise<T>,
      apply: (value: T) => void,
      authenticated = false
    ) {
      let pending: AbortController | undefined;
      const poll = async () => {
        if (pending) return;
        const seq = pollSeqRef.current;
        const controller = new AbortController();
        pending = controller;
        const current = () =>
          !controller.signal.aborted && seq === pollSeqRef.current;
        const timeout = setTimeout(() => controller.abort(), 10000);
        try {
          const value = await read(controller.signal);
          if (current()) apply(value);
        } catch (err) {
          if (authenticated && current()) handleAuthError(err);
        } finally {
          clearTimeout(timeout);
          pending = undefined;
        }
      };
      void poll();
      const interval = setInterval(() => void poll(), 1000);
      return () => {
        clearInterval(interval);
        pending?.abort();
      };
    }

    const stop = [
      subscribe((signal) => fetchTestStatus(undefined, undefined, signal), setTestStatus),
    ];
    if (token) {
      stop.push(
        subscribe((signal) => fetchLiveDispatchStats(token, signal), setLiveStats, true),
        subscribe((signal) => fetchRegisteredClients(token, signal), setReadyClients, true)
      );
    }
    return () => stop.forEach((unsubscribe) => unsubscribe());
  }, [token, handleAuthError]);

  // Auto-select External Clients for MILP vs RR whenever synced /client tabs are ready (unless manually overridden)
  useEffect(() => {
    if (pairedSourceManualRef.current || testStatus.state !== "idle") return;
    setPairedLoadSource(readyClients.count > 0 ? "external" : "simulator");
  }, [readyClients.count, testStatus.state]);

  // Anchor each snapshot to the controller clock, then tick independently.
  useEffect(() => {
    const { state, start_at, duration_s, server_time, cooldown_remaining_s } = testStatus;
    const now = server_time ?? Date.now() / 1000;
    let remaining: number;
    if (state === "armed" && start_at != null) {
      remaining = start_at - now;
    } else if (state === "running" && start_at != null && duration_s != null) {
      remaining = start_at + duration_s - now;
    } else if (state === "cooldown") {
      remaining = cooldown_remaining_s ?? 0;
    } else {
      setCountdown(null);
      return;
    }
    const deadline = performance.now() + remaining * 1000;
    const tick = () => setCountdown(Math.max(0, Math.ceil((deadline - performance.now()) / 1000)));
    tick();
    const timer = setInterval(tick, 250);
    return () => clearInterval(timer);
  }, [testStatus]);

  const loadSummaries = useCallback(async () => {
    if (!token) return;
    const activePairId = sessionPairIdRef.current;
    try {
      const rows = await fetchStatsSummary(token);
      setSummaryRows(rows);
      setSummaryError(null);
      if (activePairId) {
        try {
          const paired = await fetchPairedResults(token, activePairId);
          if (sessionPairIdRef.current === activePairId) {
            setPairedResults(paired.pair_id ? paired : null);
          }
        } catch {
          // paired results endpoint is additive; keep existing summaries intact if unavailable
        }
      } else {
        setPairedResults(null);
      }
    } catch (err) {
      if (!handleAuthError(err)) {
        setSummaryError(
          err instanceof Error ? err.message : "Failed to load test summaries"
        );
      }
    }
  }, [token, handleAuthError]);

  useEffect(() => {
    void loadSummaries();
  }, [loadSummaries]);

  // Reset graph when a new test starts; track session tests and refresh summaries when returning to idle/cooldown
  const prevStateRef = useRef<string>("idle");
  useEffect(() => {
    if (testStatus.state !== "idle") {
      if (testStatus.test_mode === "paired") {
        if (testStatus.pair_id && sessionPairIdRef.current !== testStatus.pair_id) {
          sessionPairIdRef.current = testStatus.pair_id;
          setSessionPairId(testStatus.pair_id);
        }
      } else if (testStatus.test_id && testStatus.test_id !== "none") {
        setSessionSingleTestId(testStatus.test_id);
      }
    }
    if (
      (prevStateRef.current !== "idle" && testStatus.state === "idle") ||
      (prevStateRef.current !== "cooldown" && testStatus.state === "cooldown")
    ) {
      void loadSummaries();
    }
    prevStateRef.current = testStatus.state;
  }, [
    testStatus.test_id,
    testStatus.state,
    testStatus.test_mode,
    testStatus.pair_id,
    token,
    handleAuthError,
    loadSummaries,
  ]);

  const handleStartTest = async () => {
    if (!token) {
      logout();
      return;
    }

    const dur = Number(durationSec);
    const lam = Number(lambdaPerClient);
    const hr = Number(heavyRatio);
    const sd = Number(seed);
    const arm = Number(armingDelaySec);

    if (!Number.isFinite(dur) || dur <= 0 || dur > 120) {
      setActionMessage(
        "Start Error: Duration must be between 1 and 120 seconds."
      );
      return;
    }
    if (!Number.isFinite(lam) || lam <= 0 || lam > 100) {
      setActionMessage(
        "Start Error: Rate λ must be between 0.1 and 100 req/s/client."
      );
      return;
    }
    if (!Number.isFinite(hr) || hr < 0 || hr > 1) {
      setActionMessage(
        "Start Error: Heavy ratio must be between 0.0 and 1.0."
      );
      return;
    }
    if (!Number.isFinite(sd)) {
      setActionMessage("Start Error: Seed must be a valid integer.");
      return;
    }
    if (!Number.isFinite(arm) || arm < 3 || arm > 30) {
      setActionMessage(
        "Start Error: Arming delay must be between 3 and 30 seconds."
      );
      return;
    }

    setActionLoading(true);
    setActionMessage(null);
    try {
      if (testMode === "paired") {
        const cd = Number(cooldownSec);
        const rep = Number(repeats);
        const idleThr = Number(idleCpuThreshold);
        if (!Number.isFinite(cd) || cd < 0 || cd > 300) {
          setActionMessage("Start Error: Cooldown must be between 0 and 300 seconds.");
          setActionLoading(false);
          return;
        }
        if (!Number.isFinite(rep) || rep < 1 || rep > 10) {
          setActionMessage("Start Error: Repeats N must be between 1 and 10.");
          setActionLoading(false);
          return;
        }
        if (pairedLoadSource === "external" && readyClients.count === 0) {
          setActionMessage(
            "Start Error: Open at least 1 /client tab (Sync with Admin ON) before starting External Clients paired mode, or switch Load Source to Built-in Simulator."
          );
          setActionLoading(false);
          return;
        }
        const res = await startPairedAdminTest(token, {
          duration_s: dur,
          cooldown_s: cd,
          order: pairOrder,
          repeats: Math.trunc(rep),
          lambda_per_client: lam,
          heavy_ratio: hr,
          seed: Math.trunc(sd),
          load_source: pairedLoadSource,
          arming_delay_sec: arm,
          idle_cpu_threshold_pct: Number.isFinite(idleThr) ? idleThr : 10,
        });
        pollSeqRef.current += 1;
        setTestStatus(res);
        setLiveStats(null);
        if (res.pair_id) {
          sessionPairIdRef.current = res.pair_id;
          setSessionPairId(res.pair_id);
          setPairedResults(null);
        }
        setActionMessage(
          `Paired run armed (${pairedLoadSource === "external" ? `${readyClients.count} external client(s)` : "built-in simulator"})! Pair ID: ${res.pair_id || "paired"} (${Math.trunc(rep)} repeats)`
        );
      } else {
        const res = await startAdminTest(token, {
          mode,
          duration_s: dur,
          lambda_per_client: lam,
          heavy_ratio: hr,
          seed: Math.trunc(sd),
          load_source: "external",
          arming_delay_sec: arm,
        });
        pollSeqRef.current += 1;
        setTestStatus(res);
        setLiveStats(null);
        setSessionSingleTestId(res.test_id || null);
        setActionMessage(`Test armed! Test ID: ${res.test_id || "armed"}`);
      }
    } catch (err) {
      if (!handleAuthError(err)) {
        setActionMessage(
          `Start Error: ${err instanceof Error ? err.message : String(err)}`
        );
      }
    } finally {
      setActionLoading(false);
    }
  };

  const handleStopTest = async () => {
    if (!token) {
      logout();
      return;
    }
    setActionLoading(true);
    setActionMessage(null);
    try {
      const res = await stopAdminTest(token);
      pollSeqRef.current += 1;
      setTestStatus(res);
      setActionMessage("Test stopped. Draining in-flight tasks...");
      void loadSummaries();
    } catch (err) {
      if (!handleAuthError(err)) {
        setActionMessage(
          `Stop Error: ${err instanceof Error ? err.message : String(err)}`
        );
      }
    } finally {
      setActionLoading(false);
    }
  };

  const handleDownload = async (file: "summary" | "log") => {
    if (!token) {
      logout();
      return;
    }
    try {
      if (file === "summary") {
        await downloadStatsFile(token, "summary", false, "single");
      } else {
        await downloadStatsFile(token, "log", false, "paired");
      }
    } catch (err) {
      if (!handleAuthError(err)) {
        setActionMessage(
          `Download failed: ${err instanceof Error ? err.message : String(err)}`
        );
      }
    }
  };

  const handleResetStats = async () => {
    if (!token) {
      logout();
      return;
    }
    if (
      !confirm("Are you sure you want to clear test_summary.csv and test_log.csv?")
    ) {
      return;
    }
    try {
      await resetStats(token);
      pollSeqRef.current += 1;
      sessionPairIdRef.current = null;
      setSessionSingleTestId(null);
      setSessionPairId(null);
      setLiveStats(null);
      setSummaryRows([]);
      setPairedResults(null);
      setTestStatus((prev) => ({ ...prev, sent: 0, ok: 0, failed: 0 }));
      setActionMessage("Test logs and summaries cleared.");
      void loadSummaries();
    } catch (err) {
      if (!handleAuthError(err)) {
        setActionMessage(
          `Reset failed: ${err instanceof Error ? err.message : String(err)}`
        );
      }
    }
  };

  const isLocked = testStatus.state !== "idle";

  const getWorkerTelemetry = (workerId: string) => {
    const w = snapshot?.workers.find((worker) => worker.worker_id === workerId);
    const isOnline = Boolean(w);
    const concurrencyLimit = w?.concurrency_limit ?? null;
    const queueCapacity = w?.queue_capacity ?? null;
    const effConc = concurrencyLimit ?? 2;
    const effQueueCap = queueCapacity ?? 4;
    const cpu = w ? w.cpu_percent : 0.0;
    const ram = w ? w.memory_percent : 0.0;
    const inFlight = w ? w.active_tasks : 0;
    const queueLength = w
      ? (w.queue_length ?? (inFlight > effConc ? inFlight - effConc : 0))
      : 0;
    const isOverloaded =
      isOnline &&
      (cpu >= 85.0 ||
        ram >= 90.0 ||
        (effQueueCap > 0 && queueLength >= effQueueCap));

    return {
      isOnline,
      cpu,
      ram,
      inFlight,
      queueLength,
      concurrencyLimit,
      queueCapacity,
      isOverloaded,
    };
  };

  // Live Chart Data: Last 60s Dispatched Rate
  const chartLabels =
    liveStats?.labels ??
    Array.from({ length: 60 }, (_, i) => (i === 59 ? "now" : `-${59 - i}s`));
  const w1Data = liveStats?.series?.["worker-1"] ?? Array(60).fill(0);
  const w2Data = liveStats?.series?.["worker-2"] ?? Array(60).fill(0);
  const w3Data = liveStats?.series?.["worker-3"] ?? Array(60).fill(0);
  const maxDispatchedPerSec = Math.max(1, ...w1Data, ...w2Data, ...w3Data);

  const lineChartData = {
    labels: chartLabels,
    datasets: [
      {
        label: "worker-1",
        data: w1Data,
        borderColor: "#0F5C6E",
        backgroundColor: "rgba(15, 92, 110, 0.08)",
        tension: 0.25,
        pointRadius: 0,
        borderWidth: 2,
      },
      {
        label: "worker-2",
        data: w2Data,
        borderColor: "#C26D1F",
        backgroundColor: "rgba(194, 109, 31, 0.08)",
        tension: 0.25,
        pointRadius: 0,
        borderWidth: 2,
      },
      {
        label: "worker-3",
        data: w3Data,
        borderColor: "#4F46E5",
        backgroundColor: "rgba(79, 70, 229, 0.08)",
        tension: 0.25,
        pointRadius: 0,
        borderWidth: 2,
      },
    ],
  };

  const totals = liveStats?.current_test_totals ?? {
    "worker-1": 0,
    "worker-2": 0,
    "worker-3": 0,
  };
  const maxTotalDispatched = Math.max(
    1,
    totals["worker-1"] ?? 0,
    totals["worker-2"] ?? 0,
    totals["worker-3"] ?? 0
  );
  const totalsBarData = {
    labels: ["worker-1", "worker-2", "worker-3"],
    datasets: [
      {
        label: "Tasks Dispatched",
        data: [totals["worker-1"], totals["worker-2"], totals["worker-3"]],
        backgroundColor: ["#0F5C6E", "#C26D1F", "#4F46E5"],
        borderRadius: 6,
      },
    ],
  };

  const displayedSummaryRows =
    testMode === "paired"
      ? sessionPairId
        ? summaryRows.filter((r) => r.pair_id === sessionPairId)
        : []
      : sessionSingleTestId
        ? summaryRows.filter((r) => r.test_id === sessionSingleTestId)
        : [];
  const displayedPairedResults =
    testMode === "paired" &&
    sessionPairId &&
    pairedResults?.pair_id === sessionPairId
      ? pairedResults
      : null;

  return (
    <div className="min-h-screen bg-[#FAF7F2] text-[#1C1917] flex flex-col font-sans">
      <Header
        mode="admin"
        snapshot={snapshot}
        connectionState={connectionState}
        isStale={isStale}
        onSignOut={logout}
      />

      <main className="flex-1 max-w-[1600px] w-full mx-auto px-4 sm:px-6 py-6 space-y-5">
        {actionMessage && (
          <div className="p-3 rounded-xl bg-[#E8F3F5] border border-[#B8DCE3] text-[#0B4857] text-xs font-medium flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Zap className="w-3.5 h-3.5 text-[#0F5C6E] shrink-0" />
              <span>{actionMessage}</span>
            </div>
            <button
              type="button"
              aria-label="Dismiss notification"
              onClick={() => setActionMessage(null)}
              className="text-[#57534E] hover:text-[#1C1917] text-xs ml-2 px-1"
            >
              ✕
            </button>
          </div>
        )}

        {/* Test Controls (Admin Only — includes CSV downloads & Reset) */}
        <section
          aria-label="Test Controls"
          className="bg-white border border-[#E5DFD3] rounded-2xl p-5 shadow-xs space-y-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#EFEAE0] pb-3">
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 className="text-xs font-semibold uppercase tracking-wider text-[#1C1917]">
                Test Controls
              </h2>

              {/* Test-mode selector: 'MILP and RR' (single) vs 'MILP vs RR' (paired) */}
              <div
                role="group"
                aria-label="Test Mode Selector"
                className="inline-flex rounded-lg border border-[#D6CFC2] bg-[#FAF7F2] p-0.5 text-[11px] font-medium"
              >
                <button
                  type="button"
                  disabled={isLocked}
                  onClick={() => setTestMode("single")}
                  className={`px-2.5 py-1 rounded-md transition-colors disabled:opacity-60 ${
                    testMode === "single"
                      ? "bg-[#0F5C6E] text-white"
                      : "text-[#57534E] hover:text-[#1C1917]"
                  }`}
                >
                  MILP and RR
                </button>
                <button
                  type="button"
                  disabled={isLocked}
                  onClick={() => {
                    setTestMode("paired");
                    if (!pairedSourceManualRef.current) {
                      setPairedLoadSource(readyClients.count > 0 ? "external" : "simulator");
                    }
                    setDurationSec((prev) => (prev === 60 ? 30 : prev));
                    setHeavyRatio((prev) => (prev === 0.3 ? 0.5 : prev));
                  }}
                  className={`px-2.5 py-1 rounded-md transition-colors disabled:opacity-60 ${
                    testMode === "paired"
                      ? "bg-[#0F5C6E] text-white"
                      : "text-[#57534E] hover:text-[#1C1917]"
                  }`}
                >
                  MILP vs RR
                </button>
              </div>

              {isLocked ? (
                <span className="inline-flex items-center gap-1 text-[11px] font-mono font-medium text-[#B45309] bg-[#FEF3C7] px-2.5 py-0.5 rounded-full border border-[#FDE68A]">
                  <Lock className="w-3 h-3" /> Locked ({testStatus.state})
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 text-[11px] font-mono font-medium text-[#15803D] bg-[#DCFCE7] px-2.5 py-0.5 rounded-full border border-[#BBF7D0]">
                  <Unlock className="w-3 h-3" /> Ready
                </span>
              )}

              {/* Live Test Counters */}
              <div className="flex items-center gap-1.5 text-[11px] font-mono tabular-nums ml-1">
                <span className="px-2.5 py-0.5 rounded-md bg-[#FAF7F2] border border-[#E5DFD3] text-[#57534E]">
                  Sent:{" "}
                  <strong className="text-[#1C1917]">
                    {testStatus.sent ?? 0}
                  </strong>
                </span>
                <span className="px-2.5 py-0.5 rounded-md bg-[#DCFCE7]/60 border border-[#BBF7D0] text-[#15803D]">
                  OK: <strong>{testStatus.ok ?? 0}</strong>
                </span>
                <span
                  className={`px-2.5 py-0.5 rounded-md border ${
                    Number(testStatus.failed ?? 0) > 0
                      ? "bg-[#FEE2E2] border-[#FECACA] text-[#B91C1C] font-semibold"
                      : "bg-[#FAF7F2] border-[#E5DFD3] text-[#78716C]"
                  }`}
                >
                  Failed: <strong>{testStatus.failed ?? 0}</strong>
                </span>
                <span
                  data-testid="ops-clients-ready"
                  title={
                    readyClients.clients.length > 0
                      ? `Synced clients (last ${readyClients.window_sec}s): ${readyClients.clients.join(", ")}`
                      : `No synced /client portals polling in the last ${readyClients.window_sec}s`
                  }
                  className="px-2.5 py-0.5 rounded-md bg-[#FAF7F2] border border-[#E5DFD3] text-[#57534E]"
                >
                  Clients Ready:{" "}
                  <strong className="text-[#1C1917]">{readyClients.count}</strong>
                  {readyClients.clients.length > 0
                    ? ` (${readyClients.clients.join(", ")})`
                    : ""}
                </span>
              </div>
            </div>

            {testStatus.state === "armed" && (
              <span className="text-xs font-mono text-[#B45309] flex items-center gap-1.5 tabular-nums">
                <Clock className="w-3.5 h-3.5" /> Arming in{" "}
                <strong>{countdown}s</strong>
              </span>
            )}
            {testStatus.state === "running" && (
              <span className="text-xs font-mono text-[#15803D] flex items-center gap-1.5 tabular-nums">
                <Clock className="w-3.5 h-3.5" /> Running:{" "}
                <strong>{countdown}s remaining</strong>
              </span>
            )}
            {testStatus.state === "draining" && (
              <span className="text-xs font-mono text-[#0F5C6E] flex items-center gap-1.5">
                <RefreshCw className="w-3.5 h-3.5 animate-spin" /> Draining
                in-flight tasks...
              </span>
            )}
            {testStatus.state === "cooldown" && (
              <span className="text-xs font-mono text-[#B45309] flex items-center gap-1.5 tabular-nums">
                <Clock className="w-3.5 h-3.5" /> Cooldown:{" "}
                <strong>
                  {countdown ?? 0}s
                </strong>
                {testStatus.cooldown_reason ? ` — ${testStatus.cooldown_reason}` : ""}
              </span>
            )}
          </div>

          {testStatus.test_mode === "paired" && testStatus.state !== "idle" && (
            <div
              data-testid="ops-paired-progress"
              className="p-3 rounded-xl bg-[#E8F3F5] border border-[#B8DCE3] text-[#0B4857] text-xs font-mono flex flex-wrap items-center justify-between gap-2 tabular-nums"
            >
              <div className="flex flex-wrap items-center gap-3">
                {testStatus.pair_index != null && testStatus.phase_index != null ? (
                  <>
                    <span>
                      Pair{" "}
                      <strong>
                        {testStatus.pair_index + 1} / {testStatus.total_pairs ?? repeats}
                      </strong>
                    </span>
                    <span>
                      Phase{" "}
                      <strong>
                        {testStatus.phase_index + 1} / 2 ({testStatus.mode ?? testStatus.state})
                      </strong>
                    </span>
                  </>
                ) : (
                  <span>
                    Status: <strong>{testStatus.state}</strong>
                  </span>
                )}
                {testStatus.phase_order ? (
                  <span>
                    Order: <strong>{testStatus.phase_order}</strong>
                  </span>
                ) : null}
              </div>
              <span>
                Pair ID: <strong>{testStatus.pair_id}</strong>
              </span>
            </div>
          )}

          {(() => {
            const estClients =
              testMode === "paired" && pairedLoadSource === "simulator"
                ? 3
                : Math.max(1, readyClients.count);
            const estTotalRps = lambdaPerClient * estClients;
            if (!Number.isFinite(estTotalRps) || estTotalRps <= 8.0) return null;
            return (
              <div className="p-2.5 rounded-xl bg-[#FEF3C7] border border-[#FDE68A] text-[#92400E] text-xs flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0 text-[#B45309]" />
                <span>
                  <strong>High Rate Warning:</strong> {lambdaPerClient} req/s/client
                  across {estClients} client{estClients === 1 ? "" : "s"} (
                  {estTotalRps.toFixed(1)} req/s total) may saturate small workers.
                </span>
              </div>
            );
          })()}

          {/* Compact Parameter Inputs & Start/Stop */}
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-3 items-end">
            {testMode === "single" ? (
              <div className="col-span-2 sm:col-span-1 lg:col-span-2">
                <label
                  htmlFor="ops-scheduler"
                  className="text-[11px] font-medium text-[#57534E] block mb-1"
                >
                  Scheduler
                </label>
                <select
                  id="ops-scheduler"
                  value={mode}
                  disabled={isLocked}
                  onChange={(e) => setMode(e.target.value)}
                  className={`w-full min-h-[38px] bg-[#FAF7F2] border rounded-lg px-2.5 py-1.5 text-xs font-mono text-[#1C1917] focus:outline-none transition-colors ${
                    isLocked
                      ? "border-[#E5DFD3] opacity-60 cursor-not-allowed"
                      : "border-[#D6CFC2] focus:border-[#0F5C6E]"
                  }`}
                >
                  <option value="milp">ortools_milp</option>
                  <option value="round_robin">round_robin</option>
                </select>
              </div>
            ) : (
              <>
                <div>
                  <label
                    htmlFor="ops-pair-order"
                    className="text-[11px] font-medium text-[#57534E] block mb-1"
                  >
                    Phase Order
                  </label>
                  <select
                    id="ops-pair-order"
                    value={pairOrder}
                    disabled={isLocked}
                    onChange={(e) =>
                      setPairOrder(
                        e.target.value as "milp_first" | "rr_first" | "alternate"
                      )
                    }
                    className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
                  >
                    <option value="alternate">alternate</option>
                    <option value="milp_first">milp_first</option>
                    <option value="rr_first">rr_first</option>
                  </select>
                </div>
                <div>
                  <label
                    htmlFor="ops-pair-repeats"
                    className="text-[11px] font-medium text-[#57534E] block mb-1"
                  >
                    Repeats (N)
                  </label>
                  <input
                    id="ops-pair-repeats"
                    type="number"
                    min="1"
                    max="10"
                    step="1"
                    disabled={isLocked}
                    value={repeats}
                    onChange={(e) => setRepeats(Number(e.target.value))}
                    className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
                  />
                </div>
              </>
            )}

            <div>
              <label
                htmlFor="ops-duration"
                className="text-[11px] font-medium text-[#57534E] block mb-1"
              >
                Duration (s)
              </label>
              <input
                id="ops-duration"
                type="number"
                min="5"
                max="120"
                disabled={isLocked}
                value={durationSec}
                onChange={(e) => setDurationSec(Number(e.target.value))}
                className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
              />
            </div>

            <div>
              <label
                htmlFor="ops-rate-lambda"
                className="text-[11px] font-medium text-[#57534E] block mb-1"
              >
                Rate λ (req/s/client)
              </label>
              <input
                id="ops-rate-lambda"
                type="number"
                step="0.5"
                min="0.5"
                max="50"
                disabled={isLocked}
                value={lambdaPerClient}
                onChange={(e) => setLambdaPerClient(Number(e.target.value))}
                className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
              />
            </div>

            <div>
              <label
                htmlFor="ops-heavy-ratio"
                className="text-[11px] font-medium text-[#57534E] block mb-1"
              >
                Heavy ratio
              </label>
              <input
                id="ops-heavy-ratio"
                type="number"
                step="0.05"
                min="0"
                max="1"
                disabled={isLocked}
                value={heavyRatio}
                onChange={(e) => setHeavyRatio(Number(e.target.value))}
                className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
              />
            </div>

            <div>
              <label
                htmlFor="ops-seed"
                className="text-[11px] font-medium text-[#57534E] block mb-1"
              >
                Seed
              </label>
              <input
                id="ops-seed"
                type="number"
                min="1"
                max="999999"
                disabled={isLocked}
                value={seed}
                onChange={(e) => setSeed(Number(e.target.value))}
                className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
              />
            </div>

            <div>
              <label
                htmlFor="ops-arming-delay"
                className="text-[11px] font-medium text-[#57534E] block mb-1"
              >
                Arming Delay (s)
              </label>
              <input
                id="ops-arming-delay"
                type="number"
                min="3"
                max="30"
                step="1"
                disabled={isLocked}
                value={armingDelaySec}
                onChange={(e) => setArmingDelaySec(Number(e.target.value))}
                className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
              />
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleStartTest}
                disabled={isLocked || actionLoading}
                className="flex-1 min-h-[38px] py-1.5 px-3 rounded-lg text-xs font-medium bg-[#0F5C6E] hover:bg-[#0B4857] disabled:bg-[#E5DFD3] disabled:text-[#78716C] text-white flex items-center justify-center gap-1.5 transition-colors"
              >
                <Play className="w-3 h-3 fill-white" />
                <span>Start</span>
              </button>
              <button
                type="button"
                onClick={handleStopTest}
                disabled={!isLocked || actionLoading}
                className="flex-1 min-h-[38px] py-1.5 px-3 rounded-lg text-xs font-medium bg-[#B91C1C] hover:bg-[#991B1B] disabled:bg-[#E5DFD3] disabled:text-[#78716C] text-white flex items-center justify-center gap-1.5 transition-colors"
              >
                <Square className="w-3 h-3 fill-white" />
                <span>Stop</span>
              </button>
            </div>
          </div>

          {testMode === "paired" && (
            <div className="space-y-3 pt-2 border-t border-[#EFEAE0]">
              <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 items-end">
                <div>
                  <label
                    htmlFor="ops-pair-load-source"
                    className="text-[11px] font-medium text-[#57534E] block mb-1"
                  >
                    Load Source
                  </label>
                  <select
                    id="ops-pair-load-source"
                    value={pairedLoadSource}
                    disabled={isLocked}
                    onChange={(e) => {
                      pairedSourceManualRef.current = true;
                      setPairedLoadSource(e.target.value as "external" | "simulator");
                    }}
                    className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
                  >
                    <option value="external">External Clients (/client)</option>
                    <option value="simulator">Built-in Simulator</option>
                  </select>
                </div>
                <div>
                  <label
                    htmlFor="ops-pair-cooldown"
                    className="text-[11px] font-medium text-[#57534E] block mb-1"
                  >
                    Cooldown (s)
                  </label>
                  <input
                    id="ops-pair-cooldown"
                    type="number"
                    min="0"
                    max="300"
                    step="5"
                    disabled={isLocked}
                    value={cooldownSec}
                    onChange={(e) => setCooldownSec(Number(e.target.value))}
                    className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
                  />
                </div>
                <div>
                  <label
                    htmlFor="ops-pair-idle-cpu"
                    className="text-[11px] font-medium text-[#57534E] block mb-1"
                  >
                    Idle CPU Threshold (%)
                  </label>
                  <input
                    id="ops-pair-idle-cpu"
                    type="number"
                    min="0"
                    max="100"
                    step="1"
                    disabled={isLocked}
                    value={idleCpuThreshold}
                    onChange={(e) => setIdleCpuThreshold(Number(e.target.value))}
                    className="w-full min-h-[38px] bg-[#FAF7F2] border border-[#D6CFC2] rounded-lg px-2.5 py-1.5 text-xs font-mono tabular-nums text-[#1C1917] focus:outline-none focus:border-[#0F5C6E] disabled:opacity-60"
                  />
                </div>
                <div className="col-span-2 flex items-center">
                  {(() => {
                    const n = Math.max(1, Math.min(10, Math.trunc(Number(repeats) || 1)));
                    const totalPhases = n * 2;
                    const cdGaps = Math.max(0, totalPhases - 1);
                    const estSec = Math.round(
                      totalPhases *
                        ((Number(armingDelaySec) || 5) + (Number(durationSec) || 30) + 2) +
                        cdGaps * Math.max(0, Number(cooldownSec) || 0)
                    );
                    const mins = Math.floor(estSec / 60);
                    const secs = estSec % 60;
                    return (
                      <div
                        data-testid="ops-expected-total-time"
                        className="w-full px-3 py-2 rounded-lg bg-[#FAF7F2] border border-[#E5DFD3] text-xs font-mono text-[#44403C] tabular-nums"
                      >
                        Expected total:{" "}
                        <strong className="text-[#0F5C6E]">
                          ~{mins}m {secs}s
                        </strong>{" "}
                        ({totalPhases} phases + {cdGaps} cooldowns;{" "}
                        {pairedLoadSource === "external"
                          ? "external /client frozen random Poisson"
                          : "built-in fair random Poisson"}
                        )
                      </div>
                    );
                  })()}
                </div>
              </div>

              <div
                data-testid="ops-paired-workload-note"
                className="p-2.5 rounded-xl bg-[#F3FAFB] border border-[#B8DCE3] text-[#0B4857] text-xs leading-relaxed"
              >
                {pairedLoadSource === "external" ? (
                  <>
                    <strong>External Clients paired mode:</strong>{" "}
                    <code>MILP vs RR</code> generates a seeded fair random Poisson
                    schedule per connected <code>/client</code> tab (
                    <strong>{readyClients.count} ready</strong>) and replays the
                    exact same random arrivals and heavy/light split across both
                    MILP and RR phases (
                    <strong>
                      {Math.max(
                        1,
                        Math.round(
                          (Number(durationSec) || 30) * (Number(lambdaPerClient) || 3)
                        )
                      )}{" "}
                      tasks/client/phase
                    </strong>
                    ).
                  </>
                ) : (
                  <>
                    <strong>Server-side fixed workload (fair random Poisson):</strong>{" "}
                    <code>MILP vs RR</code> runs across 3 built-in virtual clients (
                    <code>sim-1</code>..<code>sim-3</code>) using seeded random
                    Poisson bursts with identical task count (
                    <strong>
                      {Math.max(
                        1,
                        Math.round(
                          (Number(durationSec) || 30) * (Number(lambdaPerClient) || 3)
                        )
                      ) * 3}{" "}
                      tasks/phase
                    </strong>
                    ) replayed identically for MILP and RR — switch{" "}
                    <strong>Load Source</strong> to{" "}
                    <code>External Clients (/client)</code> to drive paired runs
                    from separate devices/tabs.
                  </>
                )}
              </div>
            </div>
          )}

          {/* Admin-only CSV Exports & Log Reset */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-3 border-t border-[#EFEAE0]">
            <span className="text-xs font-mono text-[#57534E]">
              Active Test:{" "}
              <strong className="text-[#0F5C6E]">
                {testStatus.test_id || "none"}
              </strong>
            </span>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                title="Download all MILP and RR single-run history"
                onClick={() => handleDownload("summary")}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#E8F3F5] text-[#0F5C6E] border border-[#D6CFC2] hover:border-[#B8DCE3] flex items-center gap-1.5 transition-colors"
              >
                <Download className="w-3.5 h-3.5" />
                <span>test_summary.csv</span>
              </button>
              <button
                type="button"
                title="Download all MILP vs RR paired-run history"
                onClick={() => handleDownload("log")}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#E8F3F5] text-[#0F5C6E] border border-[#D6CFC2] hover:border-[#B8DCE3] flex items-center gap-1.5 transition-colors"
              >
                <Download className="w-3.5 h-3.5" />
                <span>test_log.csv</span>
              </button>
              <button
                type="button"
                disabled={isLocked}
                onClick={handleResetStats}
                className="min-h-[34px] px-3 py-1 rounded-lg text-xs font-mono bg-[#FAF7F2] hover:bg-[#FEE2E2] text-[#B91C1C] border border-[#D6CFC2] hover:border-[#FECACA] flex items-center gap-1.5 transition-colors disabled:opacity-40"
              >
                <Trash2 className="w-3.5 h-3.5" />
                <span>Reset</span>
              </button>
            </div>
          </div>
        </section>

        {/* Live Cluster Panel */}
        <section
          aria-label="Live Cluster Panel"
          className="bg-white border border-[#E5DFD3] rounded-2xl p-5 shadow-xs space-y-5"
        >
          <div className="flex items-center justify-between border-b border-[#EFEAE0] pb-3">
            <h2 className="text-xs font-semibold uppercase tracking-wider text-[#1C1917] flex items-center gap-2">
              <Server className="w-4 h-4 text-[#0F5C6E]" />
              Live Cluster Panel
            </h2>
            <span className="text-xs font-mono text-[#78716C]">
              Live WebSocket + 1.0s dispatch stats
            </span>
          </div>

          {snapshot === null ? (
            <div className="p-3 rounded-xl bg-[#F3EFE6] border border-[#E5DFD3] text-[#57534E] text-xs flex items-center gap-2">
              <RefreshCw className="w-4 h-4 text-[#0F5C6E] shrink-0 animate-spin" />
              <span>
                {wsError || "Connecting to live cluster telemetry..."}
              </span>
            </div>
          ) : snapshot.workers.length === 0 ? (
            <div className="p-3 rounded-xl bg-[#FEF3C7] border border-[#FDE68A] text-[#92400E] text-xs flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-[#B45309] shrink-0" />
              <span>
                <strong>Worker Nodes Offline:</strong> Backend worker processes
                are not currently running. Tasks dispatched during tests will
                fail until workers are started.
              </span>
            </div>
          ) : wsError ? (
            <div className="p-3 rounded-xl bg-[#FEF3C7] border border-[#FDE68A] text-[#92400E] text-xs flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-[#B45309] shrink-0" />
              <span>{wsError}</span>
            </div>
          ) : null}

          {/* Three Worker Cards Side by Side */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            {WORKER_NAMES.map((wName) => {
              const tel = getWorkerTelemetry(wName);
              const cpuColor = getBarColor(tel.cpu);
              const ramColor = getBarColor(tel.ram);

              return (
                <div
                  key={wName}
                  className="bg-[#FAF7F2] border border-[#E5DFD3] rounded-xl p-4 space-y-3"
                >
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-mono font-semibold text-[#1C1917]">
                      {wName}
                    </span>

                    <div className="flex items-center gap-1.5">
                      {snapshot === null ? (
                        <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-[#F3EFE6] text-[#57534E] border border-[#E5DFD3] font-medium">
                          Connecting
                        </span>
                      ) : !tel.isOnline ? (
                        <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-[#FEE2E2] text-[#B91C1C] border border-[#FECACA] font-semibold">
                          OFFLINE
                        </span>
                      ) : (
                        <>
                          {tel.isOverloaded && (
                            <span className="px-2 py-0.5 rounded-full text-[10px] font-mono font-bold uppercase bg-[#FEE2E2] text-[#B91C1C] border border-[#FECACA] flex items-center gap-1">
                              <AlertTriangle className="w-3 h-3" /> OVERLOADED
                            </span>
                          )}
                          <span className="px-2 py-0.5 rounded-full text-[11px] font-mono bg-white border border-[#E5DFD3] text-[#44403C] tabular-nums">
                            {tel.inFlight} in-flight
                          </span>
                        </>
                      )}
                    </div>
                  </div>

                  {/* CPU % Bar */}
                  <div className="space-y-1">
                    <div className="flex justify-between text-xs font-mono tabular-nums">
                      <span className="text-[#57534E]">CPU</span>
                      <span className="text-[#1C1917] font-semibold">
                        {tel.isOnline ? `${tel.cpu.toFixed(1)}%` : "—"}
                      </span>
                    </div>
                    <div className="w-full bg-[#E5DFD3] rounded-full h-2 overflow-hidden">
                      <div
                        className={`h-2 rounded-full transition-[width] duration-300 ${tel.isOnline ? cpuColor : "bg-[#D6CFC2]"}`}
                        style={{
                          width: tel.isOnline
                            ? `${Math.min(100, Math.max(2, tel.cpu))}%`
                            : "0%",
                        }}
                      />
                    </div>
                  </div>

                  {/* Memory (RAM) % Bar */}
                  <div className="space-y-1">
                    <div className="flex justify-between text-xs font-mono tabular-nums">
                      <span className="text-[#57534E]">Memory (RAM)</span>
                      <span className="text-[#1C1917] font-semibold">
                        {tel.isOnline ? `${tel.ram.toFixed(1)}%` : "—"}
                      </span>
                    </div>
                    <div className="w-full bg-[#E5DFD3] rounded-full h-2 overflow-hidden">
                      <div
                        className={`h-2 rounded-full transition-[width] duration-300 ${tel.isOnline ? ramColor : "bg-[#D6CFC2]"}`}
                        style={{
                          width: tel.isOnline
                            ? `${Math.min(100, Math.max(2, tel.ram))}%`
                            : "0%",
                        }}
                      />
                    </div>
                  </div>

                  <div className="flex items-center justify-between pt-2 border-t border-[#E5DFD3] text-[11px] font-mono text-[#57534E] tabular-nums">
                    <span>
                      Queue Length:{" "}
                      <strong
                        className={
                          tel.isOnline && tel.queueLength > 0
                            ? "text-[#B45309]"
                            : "text-[#1C1917]"
                        }
                      >
                        {tel.isOnline
                          ? tel.queueCapacity != null
                            ? `${tel.queueLength}/${tel.queueCapacity}`
                            : tel.queueLength
                          : "—"}
                      </strong>
                    </span>
                    <span>
                      {snapshot === null
                        ? "Connecting..."
                        : tel.isOnline
                          ? tel.concurrencyLimit != null
                            ? `Limit: ${tel.concurrencyLimit} simultaneous`
                            : "Limit: auto"
                          : "Offline"}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Task Distribution Graphs */}
          <div className="pt-2 border-t border-[#EFEAE0]">
            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <div className="lg:col-span-2 bg-[#FAF7F2] border border-[#E5DFD3] rounded-xl p-4 h-64 flex flex-col">
                <div className="flex items-center justify-between mb-2">
                  <h3 className="text-xs font-semibold text-[#1C1917]">
                    Task Dispatch Rate (Last 60s)
                  </h3>
                  <span className="text-[11px] font-mono text-[#78716C]">
                    tasks dispatched / second
                  </span>
                </div>
                <div className="flex-1 relative">
                  <Line
                    data={lineChartData}
                    options={{
                      responsive: true,
                      maintainAspectRatio: false,
                      animation: { duration: 0 },
                      plugins: {
                        legend: {
                          position: "top",
                          labels: {
                            color: "#44403C",
                            font: { size: 11, family: "monospace" },
                            boxWidth: 12,
                          },
                        },
                      },
                      scales: {
                        y: {
                          beginAtZero: true,
                          suggestedMax: Math.max(2, maxDispatchedPerSec + 1),
                          ticks: {
                            color: "#57534E",
                            precision: 0,
                            font: { size: 10 },
                            stepSize: 1,
                          },
                          grid: { color: "rgba(120, 113, 108, 0.16)" },
                        },
                        x: {
                          ticks: {
                            color: "#78716C",
                            font: { size: 9 },
                            maxTicksLimit: 12,
                          },
                          grid: { display: false },
                        },
                      },
                    }}
                  />
                </div>
              </div>

              <div className="bg-[#FAF7F2] border border-[#E5DFD3] rounded-xl p-4 h-64 flex flex-col">
                <div className="flex items-center justify-between mb-2">
                  <h3 className="text-xs font-semibold text-[#1C1917]">
                    Current Test Totals
                  </h3>
                  <span className="text-xs font-mono text-[#0F5C6E] font-semibold tabular-nums">
                    {liveStats?.total_dispatched ?? 0} total
                  </span>
                </div>
                <div className="flex-1 relative">
                  <Bar
                    data={totalsBarData}
                    options={{
                      responsive: true,
                      maintainAspectRatio: false,
                      animation: { duration: 200 },
                      plugins: {
                        legend: { display: false },
                      },
                      scales: {
                        y: {
                          beginAtZero: true,
                          suggestedMax: Math.max(2, maxTotalDispatched + 1),
                          ticks: {
                            color: "#57534E",
                            precision: 0,
                            font: { size: 10 },
                          },
                          grid: { color: "rgba(120, 113, 108, 0.16)" },
                        },
                        x: {
                          ticks: {
                            color: "#44403C",
                            font: { size: 10, family: "monospace" },
                          },
                          grid: { display: false },
                        },
                      },
                    }}
                  />
                </div>
              </div>
            </div>
          </div>
        </section>

        <SummaryComparisonPanel
          summaryRows={displayedSummaryRows}
          summaryError={summaryError}
          onRefresh={() => void loadSummaries()}
          onDownload={(file) => void handleDownload(file)}
          showDownloads={false}
          pairedResults={displayedPairedResults}
          singleTableOnly={true}
          opsMode={testMode}
        />
      </main>
    </div>
  );
};

export default OpsCenterPage;
