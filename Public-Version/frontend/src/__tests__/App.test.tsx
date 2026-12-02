import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { Header } from "../components/Header";
import { SummaryComparisonPanel } from "../components/SummaryComparisonPanel";
import type { TestSummaryRow } from "../lib/api";
import { ClientLoadPage, sampleExponentialGapMs } from "../pages/ClientLoadPage";
import { DashboardPage } from "../pages/DashboardPage";
import { OpsCenterPage } from "../pages/OpsCenterPage";
import { buildHeavyHashRequest, buildLightCgpaRequest } from "../lib/taskPayloads";
import type { ClusterSnapshot, WorkerSnapshotItem } from "../lib/types";

const MOCK_WORKER: WorkerSnapshotItem = {
  worker_id: "worker-1",
  ip_address: "10.128.0.11",
  port: 8001,
  cpu_percent: 42.5,
  memory_percent: 50.0,
  memory_used_mb: 2048,
  memory_total_mb: 4096,
  active_tasks: 2,
  status: "HEALTHY",
  load_avg_1m: 0.85,
  in_flight_cpu_pct: 10,
  in_flight_mem_mb: 256,
  queue_length: 0,
};

const MOCK_SNAPSHOT: ClusterSnapshot = {
  type: "CLUSTER_SNAPSHOT",
  timestamp: "2026-11-11T12:00:00Z",
  workers: [
    MOCK_WORKER,
    { ...MOCK_WORKER, worker_id: "worker-2", cpu_percent: 88.5, status: "CRITICAL", queue_length: 4 },
    { ...MOCK_WORKER, worker_id: "worker-3", cpu_percent: 65.0, status: "MODERATE" },
  ],
  recent_assignments: [
    {
      task_id: "tsk-abc123",
      client_id: "laptop-alpha",
      task_type: "CPU_INTENSIVE",
      cpu_demand_pct: 35,
      mem_demand_mb: 256,
      assigned_worker_id: "worker-1",
      scheduler: "ortools_milp",
      solver_latency_ms: 4.12,
      queue_wait_ms: 19.5,
      execution_ms: 85.0,
      status: "COMPLETED",
      degraded: false,
      timestamp: "2026-11-11T12:00:00Z",
    },
  ],
  clients: [
    {
      client_id: "laptop-alpha",
      req_per_sec: 4.2,
      queued: 1,
      total_sent: 42,
      avg_queue_wait_ms: 18.4,
      served_by: { "worker-1": 25, "worker-2": 17 },
    },
  ],
  queue_depth: 3,
  active_scheduler: "ortools_milp",
  lambda_total: 12.5,
  avg_solver_latency_ms: 4.12,
  degraded_mode: false,
  degraded_warning: null,
};

// Mock react-chartjs-2 for fast unit tests in jsdom
vi.mock("react-chartjs-2", () => ({
  Line: () => <div data-testid="mock-line-chart" />,
  Bar: () => <div data-testid="mock-bar-chart" />,
}));

vi.mock("../lib/api", () => ({
  ApiError: class ApiError extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.name = "ApiError";
      this.status = status;
    }
  },
  fetchSnapshotFallback: vi.fn(async () => MOCK_SNAPSHOT),
  fetchBenchmarkRuns: vi.fn(async () => []),
  fetchStatsSummary: vi.fn(async () => []),
  fetchTestStatus: vi.fn(async () => ({ state: "idle", sent: 0, ok: 0, failed: 0 })),
  fetchRegisteredClients: vi.fn(async () => ({ count: 0, clients: [], window_sec: 10.0 })),
  fetchLiveDispatchStats: vi.fn(async () => ({
    window_seconds: 60,
    timestamps: [],
    labels: ["-1s", "now"],
    series: { "worker-1": [1, 2], "worker-2": [0, 1], "worker-3": [1, 1] },
    current_test_totals: { "worker-1": 3, "worker-2": 1, "worker-3": 2 },
    total_dispatched: 6,
  })),
  startAdminTest: vi.fn(async () => ({ state: "armed", test_id: "test-1234", sent: 0, ok: 0, failed: 0 })),
  startPairedAdminTest: vi.fn(async () => ({
    state: "armed",
    test_mode: "paired",
    pair_id: "pair-mock",
    pair_index: 0,
    total_pairs: 3,
    phase_index: 0,
    total_phases: 6,
    phase_order: "milp_first",
    test_id: "test-p1",
    mode: "milp",
    sent: 0,
    ok: 0,
    failed: 0,
  })),
  fetchPairedResults: vi.fn(async () => ({
    pair_id: null,
    aborted: false,
    status: "no_paired_runs",
    verdict: null,
    valid_pair_count: 0,
    invalid_pair_count: 0,
    min_valid_pairs: 3,
    milp_field_wins: 0,
    rr_field_wins: 0,
    field_ties: 0,
    fields: {},
    pairs: [],
    correlation_note:
      "cpu_stddev_mean and cpu_imbalance_mean are strongly related, so the 7 fields are not 7 independent signals.",
    latency_note: "MILP optimizes load balance, not latency.",
  })),
  fetchTestPlan: vi.fn(async () => ({ paired: false })),
  stopAdminTest: vi.fn(async () => ({ state: "idle", sent: 0, ok: 0, failed: 0 })),
  downloadStatsFile: vi.fn(async () => {}),
  resetStats: vi.fn(async () => ({ status: "reset", detail: "cleared" })),
  submitContractTask: vi.fn(async () => ({
    result: { cgpa: 8.85, total_credits: 11, course_count: 3, scale: 10 },
    assigned_worker: "worker-1",
    queue_ms: 0.5,
    exec_ms: 1.2,
    total_ms: 2.1,
  })),
  runNewBenchmark: vi.fn(async () => ({})),
  loginAdmin: vi.fn(async (token: string) => {
    if (token !== "valid-admin-token") {
      throw new Error("Invalid admin bearer token");
    }
    return { authenticated: true, role: "admin" };
  }),
  verifyAdminSession: vi.fn(async (token: string) => {
    if (token !== "valid-admin-token") {
      throw new Error("Invalid admin bearer token");
    }
    return { authenticated: true, role: "admin" };
  }),
}));

describe("CloudBalance Frontend Components & Pages", () => {
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    vi.clearAllMocks();
    window.history.pushState({}, "", "/");
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("renders Header with live telemetry pills and active scheduler", () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <Header
          snapshot={MOCK_SNAPSHOT}
          connectionState="CONNECTED"
          isStale={false}
        />
      </MemoryRouter>
    );
    expect(screen.getByTestId("connection-pill")).toHaveTextContent("CONNECTED");
    expect(screen.getByTestId("active-scheduler-pill")).toHaveTextContent(
      "OR-Tools MILP"
    );
    expect(screen.getByText(/12.5 req\/s/i)).toBeInTheDocument();
  });

  it("redirects root (/) directly to /client with Task Portal completely removed", async () => {
    window.history.pushState({}, "", "/");
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText(/Client Load Generator/i)).toBeInTheDocument();
    });
    expect(window.location.pathname).toBe("/client");
    expect(screen.queryByText(/Task Portal/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /\/ops/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/test_summary\.csv/i)).not.toBeInTheDocument();
  });

  it("renders ClientLoadPage publicly at /client without redirecting or exposing admin controls", async () => {
    window.history.pushState({}, "", "/client");
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText(/Client Load Generator/i)).toBeInTheDocument();
    });
    expect(window.location.pathname).toBe("/client");
    expect(screen.getByText(/Poisson Traffic Controls/i)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Ops Center/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/test_summary\.csv/i)).not.toBeInTheDocument();
  });

  it("isolates /client from admin routes, token inputs, and CSV buttons with exact rate and task-type inputs", async () => {
    const { container } = render(
      <MemoryRouter
        initialEntries={["/client"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("client-test-state")).toHaveTextContent("idle");
    });

    for (const link of screen.queryAllByRole("link")) {
      expect(link.getAttribute("href") ?? "").not.toMatch(/\/(ops|benchmark|admin)/i);
    }
    expect(screen.queryByLabelText(/Admin Token/i)).not.toBeInTheDocument();
    expect(container.querySelector('input[type="password"]')).toBeNull();
    expect(screen.queryByRole("button", { name: /csv|download|reset/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/test_summary\.csv/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/test_log\.csv/i)).not.toBeInTheDocument();

    const controls = container.querySelectorAll("input, select, textarea");
    expect(controls).toHaveLength(2);
    expect(screen.getByLabelText(/Tasks per second/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Task type/i)).toBeInTheDocument();
    expect(screen.getByText(/Keep this tab in the foreground/i)).toBeInTheDocument();
  });

  it("locks /ops and /benchmark behind Admin login gate without hardcoded tokens", async () => {
    window.history.pushState({}, "", "/ops");
    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText(/Admin Token/i)).toBeInTheDocument();
    });
    const tokenInput = screen.getByLabelText(/Admin Token/i) as HTMLInputElement;
    expect(tokenInput.value).toBe("");
    expect(screen.queryByText(/Task Portal/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Task Portal/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Test Controls/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/test_summary\.csv/i)).not.toBeInTheDocument();
    expect(screen.queryByText("worker-1")).not.toBeInTheDocument();

    // Invalid token stays locked and surfaces an error
    fireEvent.change(tokenInput, { target: { value: "wrong-token" } });
    fireEvent.click(screen.getByRole("button", { name: /Sign In/i }));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/Invalid admin bearer token/i);
    });
    expect(screen.queryByText(/Test Controls/i)).not.toBeInTheDocument();

    // Valid token unlocks /ops including CSV downloads & cluster panels
    fireEvent.change(tokenInput, { target: { value: "valid-admin-token" } });
    fireEvent.click(screen.getByRole("button", { name: /Sign In/i }));
    await waitFor(() => {
      expect(screen.getByText(/Test Controls/i)).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /test_summary\.csv/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /test_log\.csv/i })).toBeInTheDocument();

    // Sign Out locks back immediately
    fireEvent.click(screen.getByRole("button", { name: /Sign Out/i }));
    await waitFor(() => {
      expect(screen.getByLabelText(/Admin Token/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Test Controls/i)).not.toBeInTheDocument();
  });

  it("locks /benchmark behind Admin login gate and unlocks Benchmark Lab after login", async () => {
    window.history.pushState({}, "", "/benchmark");
    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText(/Admin Token/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Benchmark Results & Comparison/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/test_summary\.csv/i)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Admin Token/i), {
      target: { value: "valid-admin-token" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Sign In/i }));

    await waitFor(() => {
      expect(screen.getByText(/Benchmark Results & Comparison/i)).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /test_summary\.csv/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /test_log\.csv/i })).toBeInTheDocument();
  });

  it("renders Benchmark Lab (/benchmark) without least_connections or hot-swap control panel", async () => {
    const { fetchSnapshotFallback } = await import("../lib/api");
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/benchmark"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <DashboardPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText(/2-Scheduler Deterministic Poisson Replay Benchmark/i)).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(fetchSnapshotFallback).toHaveBeenCalledWith("valid-admin-token");
    });
    expect(screen.getByText(/Benchmark Results & Comparison/i)).toBeInTheDocument();
    expect(screen.getByText(/No completed tests yet/i)).toBeInTheDocument();
    expect(screen.queryByText(/Least Connections/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Cluster Runtime Control Panel/i)).not.toBeInTheDocument();
  });

  it("renders Ops Center (/ops) with live telemetry, hides historical CSV runs, and shows strictly one table for current session runs only", async () => {
    const { fetchSnapshotFallback, fetchStatsSummary, fetchTestStatus } = await import("../lib/api");
    vi.mocked(fetchStatsSummary).mockResolvedValue([
      {
        test_id: "test-old-prev",
        mode: "round_robin",
        seed: "42",
        duration_s: "30",
        lambda_per_client: "3",
        heavy_ratio: "0.3",
        requests: "100",
        failed: "2",
        avg_ms: "150.0",
        p50_ms: "140.0",
        p95_ms: "250.0",
        max_ms: "300.0",
        max_queue_ms: "25.0",
        throughput_rps: "3.33",
        worker1_busy_ms: "6000.0",
        worker2_busy_ms: "3000.0",
        worker3_busy_ms: "3000.0",
        busy_time_stddev: "1414.21",
        clients_seen: "3",
      },
      {
        test_id: "test-live",
        mode: "milp",
        seed: "42",
        duration_s: "30",
        lambda_per_client: "3",
        heavy_ratio: "0.3",
        requests: "100",
        failed: "0",
        avg_ms: "120.0",
        p50_ms: "110.0",
        p95_ms: "200.0",
        max_ms: "250.0",
        max_queue_ms: "10.0",
        throughput_rps: "3.33",
        worker1_busy_ms: "4000.0",
        worker2_busy_ms: "4100.0",
        worker3_busy_ms: "3900.0",
        busy_time_stddev: "81.65",
        clients_seen: "3",
      },
    ]);
    vi.mocked(fetchTestStatus).mockResolvedValue({ state: "running", test_id: "test-live", mode: "milp", sent: 5, ok: 5, failed: 0 });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    const { container } = render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText("worker-1")).toBeInTheDocument();
    });
    expect(screen.getByText("worker-2")).toBeInTheDocument();
    expect(screen.getByText("worker-3")).toBeInTheDocument();
    expect(screen.getByText(/OVERLOADED/i)).toBeInTheDocument();
    expect(screen.queryByText(/Load Source:/i)).not.toBeInTheDocument();
    expect(screen.getByTestId("mock-line-chart")).toBeInTheDocument();
    expect(screen.getByTestId("mock-bar-chart")).toBeInTheDocument();
    expect(screen.getByRole("combobox")).toBeDisabled();
    await waitFor(() => {
      expect(screen.getByTestId("ops-session-results-table")).toBeInTheDocument();
    });
    expect(fetchSnapshotFallback).toHaveBeenCalledWith("valid-admin-token");
    // Strictly ONE table on /ops, containing ONLY current session run (test-live), never old previous CSV run (test-old-prev)
    expect(container.querySelectorAll("table")).toHaveLength(1);
    expect(screen.getByTestId("ops-session-results-table")).toHaveTextContent(/test-live/i);
    expect(screen.queryByText(/test-old-prev/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId("toggle-run-history")).not.toBeInTheDocument();
    vi.mocked(fetchStatsSummary).mockResolvedValue([]);
    vi.mocked(fetchTestStatus).mockResolvedValue({ state: "idle", sent: 0, ok: 0, failed: 0 });
  });

  it("ClientLoadPage (a, b) schedules exponential Poisson arrivals around target rate, locks inputs while running, and halts cleanly on Stop", async () => {
    const { submitContractTask } = await import("../lib/api");

    // Verify exponential inter-arrival sample mean and std-dev both match 1000/rate
    // (a constant gap has std-dev 0 and fails even when mean == 1000/rate)
    let seed = 1337;
    const nextRand = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    const samples = Array.from({ length: 1000 }, () => sampleExponentialGapMs(3, nextRand));
    const sampleMeanMs = samples.reduce((acc, val) => acc + val, 0) / samples.length;
    const sampleVarianceMs =
      samples.reduce((acc, val) => acc + (val - sampleMeanMs) ** 2, 0) / samples.length;
    const sampleStdMs = Math.sqrt(sampleVarianceMs);
    expect(Math.abs(sampleMeanMs - 1000 / 3)).toBeLessThan(25);
    expect(Math.abs(sampleStdMs - 1000 / 3)).toBeLessThan(35);

    // Deterministic seeded PRNG for fake-timer simulation
    let timerSeed = 42;
    vi.spyOn(Math, "random").mockImplementation(() => {
      timerSeed = (timerSeed * 1664525 + 1013904223) >>> 0;
      return timerSeed / 4294967296;
    });

    const originalSubmitImpl = vi.mocked(submitContractTask).getMockImplementation();
    const dispatchTimes: number[] = [];
    vi.mocked(submitContractTask).mockImplementation(async () => {
      dispatchTimes.push(Date.now());
      return {
        result: { final_hash: "abc", iterations: 150000 },
        assigned_worker: "worker-1",
        queue_ms: 0.5,
        exec_ms: 1.2,
        total_ms: 2.1,
      };
    });

    try {
      vi.useFakeTimers();
      window.history.pushState({}, "", "/client?id=tab-poisson-1");
      render(
        <MemoryRouter
          initialEntries={["/client?id=tab-poisson-1"]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <ClientLoadPage />
        </MemoryRouter>
      );

      const rateInput = screen.getByLabelText(/Tasks per second/i) as HTMLInputElement;
      const typeSelect = screen.getByLabelText(/Task type/i) as HTMLSelectElement;
      const startBtn = screen.getByRole("button", { name: /Start Poisson/i });
      const stopBtn = screen.getByRole("button", { name: /^Stop$/i });
      const syncSwitch = screen.getByRole("switch", { name: /Sync with admin test/i });

      expect(syncSwitch).toHaveAttribute("aria-checked", "true");
      expect(rateInput).toBeDisabled();
      expect(typeSelect).toBeDisabled();
      expect(startBtn).toBeDisabled();

      // Switch to Manual mode to verify manual Poisson controls
      fireEvent.click(syncSwitch);
      expect(syncSwitch).toHaveAttribute("aria-checked", "false");
      expect(rateInput.value).toBe("3");
      expect(typeSelect).not.toBeDisabled();
      expect(stopBtn).toBeDisabled();

      fireEvent.change(typeSelect, { target: { value: "heavy" } });
      fireEvent.click(startBtn);

      // Inputs and Start locked immediately while running
      expect(rateInput).toBeDisabled();
      expect(typeSelect).toBeDisabled();
      expect(startBtn).toBeDisabled();
      expect(stopBtn).not.toBeDisabled();

      // Advance 10s at 3 req/s -> ~30 tasks
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });

      const dispatchedCalls = vi.mocked(submitContractTask).mock.calls;
      expect(dispatchedCalls.length).toBeGreaterThanOrEqual(22);
      expect(dispatchedCalls.length).toBeLessThanOrEqual(38);
      const deltas = dispatchTimes.slice(1).map((t, idx) => t - dispatchTimes[idx]);
      expect(Math.max(...deltas) - Math.min(...deltas)).toBeGreaterThan(100);
      expect(dispatchedCalls[0][0]).toMatchObject({
        client_id: "tab-poisson-1",
        task_type: "heavy",
        size: 150000,
        client_rate: 3,
        client_task_type: "heavy",
        payload: {
          data: "cloudbalance-heavy-workload-2026",
          iterations: 150000,
        },
      });

      // Stop unlocks inputs and halts further dispatches
      fireEvent.click(stopBtn);
      expect(rateInput).not.toBeDisabled();
      expect(typeSelect).not.toBeDisabled();
      const countAtStop = vi.mocked(submitContractTask).mock.calls.length;

      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(vi.mocked(submitContractTask).mock.calls.length).toBe(countAtStop);
    } finally {
      if (originalSubmitImpl) {
        vi.mocked(submitContractTask).mockImplementation(originalSubmitImpl);
      }
    }
  });

  it("ClientLoadPage (c) shows 409 draining notice and auto-stops Poisson loop on 409", async () => {
    const { ApiError, submitContractTask } = await import("../lib/api");
    vi.spyOn(Math, "random").mockReturnValue(0.5); // exp(-ln(0.5)/3)*1000 ~= 231ms
    vi.useFakeTimers();

    vi.mocked(submitContractTask).mockRejectedValueOnce(new ApiError("Test is draining", 409));

    window.history.pushState({}, "", "/client?id=tab-409");
    render(
      <MemoryRouter
        initialEntries={["/client?id=tab-409"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    fireEvent.click(screen.getByRole("switch", { name: /Sync with admin test/i }));
    fireEvent.click(screen.getByRole("button", { name: /Start Poisson/i }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(260);
    });
    expect(screen.getByText(/Test finishing, try again in a few seconds/i)).toBeInTheDocument();
    expect(screen.getByTestId("client-failed")).toHaveTextContent("1");
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");
    expect(vi.mocked(submitContractTask)).toHaveBeenCalledTimes(1);

    // Loop must stay stopped after 409 and NOT dispatch any subsequent requests
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(vi.mocked(submitContractTask)).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("client-ok")).toHaveTextContent("0");

    // Confirm shared payload builders match PublicTasksPage exact light/heavy shapes
    expect(buildLightCgpaRequest("public-web-client")).toEqual({
      client_id: "public-web-client",
      task_type: "light",
      payload: {
        courses: [
          { name: "Cloud Computing & Distributed Systems", credits: 4, grade: 9.0 },
          { name: "Algorithm Analysis & Optimization", credits: 4, grade: 8.5 },
          { name: "Database Engineering & Storage", credits: 3, grade: 9.0 },
        ],
      },
    });
    expect(buildHeavyHashRequest("public-web-client")).toEqual({
      client_id: "public-web-client",
      task_type: "heavy",
      size: 150000,
      payload: {
        data: "cloudbalance-heavy-workload-2026",
        iterations: 150000,
      },
    });
  });

  it("sends load_source 'external' when clicking Start on Ops Center (/ops)", async () => {
    const { fetchSnapshotFallback, fetchStatsSummary, fetchTestStatus, startAdminTest } = await import("../lib/api");
    vi.mocked(startAdminTest).mockClear();
    vi.mocked(fetchStatsSummary).mockResolvedValue([]);
    vi.mocked(fetchTestStatus).mockResolvedValue({ state: "idle", sent: 0, ok: 0, failed: 0 });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText("worker-1")).toBeInTheDocument();
    });
    expect(fetchSnapshotFallback).toHaveBeenCalledWith("valid-admin-token");
    const startBtn = screen.getByRole("button", { name: /^Start$/i });
    await act(async () => {
      fireEvent.click(startBtn);
    });
    await waitFor(() => {
      expect(startAdminTest).toHaveBeenCalledTimes(1);
    });
    expect(vi.mocked(startAdminTest)).toHaveBeenCalledWith(
      "valid-admin-token",
      expect.objectContaining({ load_source: "external" })
    );
  });

  it("removes Client Portal link/tab from admin header on /ops while keeping Ops Center and Benchmark Lab links", async () => {
    const { fetchSnapshotFallback } = await import("../lib/api");
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    const { container } = render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(fetchSnapshotFallback).toHaveBeenCalledWith("valid-admin-token");
    });

    expect(screen.getByRole("link", { name: /Ops Center/i })).toHaveAttribute("href", "/ops");
    expect(screen.getByRole("link", { name: /Benchmark Lab/i })).toHaveAttribute("href", "/benchmark");
    expect(screen.queryByRole("link", { name: /Client Portal/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Client Portal/i })).not.toBeInTheDocument();
    expect(container.querySelector('a[href="/client"], button[href="/client"]')).toBeNull();
    expect(container.querySelector('a[href="/"]')).toBeNull();
  });

  it("renders Equal (0) on tied failures, N/A (baseline 0) on zero RR baseline, and neutral 0.0% tie label", () => {
    const baseRow: TestSummaryRow = {
      test_id: "t-rr",
      mode: "round_robin",
      seed: "42",
      duration_s: "30",
      lambda_per_client: "4",
      heavy_ratio: "0.3",
      requests: "100",
      failed: "0",
      avg_ms: "100.0",
      p50_ms: "90.0",
      p95_ms: "180.0",
      max_ms: "220.0",
      max_queue_ms: "12.0",
      throughput_rps: "3.33",
      worker1_busy_ms: "1000",
      worker2_busy_ms: "1000",
      worker3_busy_ms: "1000",
      busy_time_stddev: "0.0",
      clients_seen: "3",
      ok_count: "100",
      rejected_503_count: "0",
      other_failed_count: "0",
      rejection_rate_pct: "0",
      goodput_rps: "3.33",
    };

    const { rerender } = render(
      <SummaryComparisonPanel
        summaryRows={[
          baseRow,
          { ...baseRow, test_id: "t-milp", mode: "milp", busy_time_stddev: "25.0" },
        ]}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={() => {}}
      />
    );

    expect(screen.getByText(/Avg Latency \(avg_ms, ok only\)/i)).toBeInTheDocument();
    expect(screen.getByText(/503 Rejections \(rejected_503_count\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Goodput \(goodput_rps, ok\/s\)/i)).toBeInTheDocument();
    expect(screen.queryByText(/-0 fewer failures/i)).not.toBeInTheDocument();
    expect(screen.getAllByText(/^Equal \(0\)$/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText(/^0\.0% \(Equal\)$/).length).toBeGreaterThanOrEqual(3);
    expect(screen.getByText(/^N\/A \(baseline 0\)$/)).toBeInTheDocument();
    expect(screen.queryByText(/\(Faster\)/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\(Fairer Distribution\)/i)).not.toBeInTheDocument();

    rerender(
      <SummaryComparisonPanel
        summaryRows={[
          { ...baseRow, avg_ms: "0.0", p95_ms: "0.0", goodput_rps: "0" },
          {
            ...baseRow,
            test_id: "t-milp-2",
            mode: "milp",
            avg_ms: "25.0",
            p95_ms: "40.0",
            goodput_rps: "1.5",
          },
        ]}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={() => {}}
      />
    );
    expect(screen.getAllByText(/^N\/A \(baseline 0\)$/).length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText(/Infinity/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
  });

  it("ClientLoadPage Sync mode auto-arms, starts at start_at using /test/status params, ignores manual inputs, and stops at deadline", async () => {
    const { fetchTestStatus, submitContractTask } = await import("../lib/api");
    vi.useFakeTimers();
    const baseMs = 1795890000000;
    vi.setSystemTime(baseMs);

    const syncedStartSec = baseMs / 1000 + 2;
    vi.mocked(fetchTestStatus).mockImplementation(async () => ({
      state: "armed",
      test_id: "sync-test-1",
      mode: "milp",
      start_at: syncedStartSec + 60, // server clock +60s ahead of browser clock
      duration_s: 4,
      seed: 99,
      lambda_per_client: 5,
      heavy_ratio: 1,
      server_time: Date.now() / 1000 + 60,
      sent: 0,
      ok: 0,
      failed: 0,
    }));
    vi.mocked(submitContractTask).mockResolvedValue({
      result: { final_hash: "abc", iterations: 150000 },
      assigned_worker: "worker-2",
      queue_ms: 0.4,
      exec_ms: 1.0,
      total_ms: 1.8,
    });

    window.history.pushState({}, "", "/client?id=sync-c1");
    render(
      <MemoryRouter
        initialEntries={["/client?id=sync-c1"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Armed");
    expect(vi.mocked(fetchTestStatus)).toHaveBeenCalledWith("sync-c1", true);
    expect(vi.mocked(submitContractTask)).toHaveBeenCalledTimes(0);

    // Advance past 2s start_at -> auto-starts and dispatches heavy tasks at lambda=5/s (ignoring default light@3/s)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Streaming");
    const callsMid = vi.mocked(submitContractTask).mock.calls;
    expect(callsMid.length).toBeGreaterThanOrEqual(1);
    expect(callsMid[0][0]).toMatchObject({
      client_id: "sync-c1",
      task_type: "heavy",
      client_rate: 5,
      client_task_type: "heavy",
    });

    // Advance past duration_s=4s deadline -> auto-stops
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4500);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");
    const countAfterDeadline = vi.mocked(submitContractTask).mock.calls.length;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(vi.mocked(submitContractTask).mock.calls.length).toBe(countAfterDeadline);
  });

  it("ClientLoadPage Sync mode catches up during RUNNING, stops when state leaves running, shows unreachable alert, and handles visibilitychange", async () => {
    const { fetchTestStatus, submitContractTask } = await import("../lib/api");
    vi.useFakeTimers();
    const baseMs = 1795891000000;
    vi.setSystemTime(baseMs);

    vi.mocked(fetchTestStatus).mockRejectedValueOnce(new Error("ECONNREFUSED"));
    vi.mocked(submitContractTask).mockResolvedValue({
      result: { cgpa: 9.0 },
      assigned_worker: "worker-1",
      queue_ms: 0.2,
      exec_ms: 0.9,
      total_ms: 1.4,
    });

    window.history.pushState({}, "", "/client?id=sync-c2");
    render(
      <MemoryRouter
        initialEntries={["/client?id=sync-c2"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(screen.getByTestId("client-controller-unreachable")).toHaveTextContent(
      /Controller unreachable/i
    );

    // Controller recovers mid-RUNNING (already 2s elapsed of 10s test)
    vi.mocked(fetchTestStatus).mockResolvedValue({
      state: "running",
      test_id: "sync-test-2",
      mode: "round_robin",
      start_at: baseMs / 1000 - 2,
      duration_s: 10,
      seed: 7,
      lambda_per_client: 4,
      heavy_ratio: 0,
      server_time: baseMs / 1000 + 1.5,
      sent: 5,
      ok: 5,
      failed: 0,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(screen.queryByTestId("client-controller-unreachable")).not.toBeInTheDocument();
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Streaming");

    // Simulate background clock jump + visibilitychange catch-up
    const beforeCatchup = vi.mocked(submitContractTask).mock.calls.length;
    await act(async () => {
      vi.setSystemTime(baseMs + 3200);
      document.dispatchEvent(new Event("visibilitychange"));
      await Promise.resolve();
    });
    expect(vi.mocked(submitContractTask).mock.calls.length).toBeGreaterThan(beforeCatchup);

    // Leaving running -> draining triggers immediate auto-stop on poll
    vi.mocked(fetchTestStatus).mockResolvedValue({
      state: "draining",
      test_id: "sync-test-2",
      sent: 10,
      ok: 10,
      failed: 0,
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");
    const countOnDrain = vi.mocked(submitContractTask).mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(vi.mocked(submitContractTask).mock.calls.length).toBe(countOnDrain);
  });

  it("OpsCenterPage supports bounded arming_delay_sec (3..30) and shows ready clients from /admin/test/clients", async () => {
    const { startAdminTest, fetchRegisteredClients } = await import("../lib/api");
    vi.mocked(startAdminTest).mockClear();
    vi.mocked(fetchRegisteredClients).mockResolvedValue({
      count: 2,
      clients: ["client-1", "client-2"],
      window_sec: 10,
    });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("ops-clients-ready")).toHaveTextContent(/Clients Ready:\s*2/i);
    });
    expect(screen.getByTestId("ops-clients-ready")).toHaveTextContent(/client-1, client-2/i);

    const armInput = screen.getByLabelText(/Arming Delay \(s\)/i) as HTMLInputElement;
    expect(armInput.value).toBe("5");
    fireEvent.change(armInput, { target: { value: "10" } });

    const startBtn = screen.getByRole("button", { name: /^Start$/i });
    await act(async () => {
      fireEvent.click(startBtn);
    });
    await waitFor(() => {
      expect(startAdminTest).toHaveBeenCalledTimes(1);
    });
    expect(vi.mocked(startAdminTest)).toHaveBeenCalledWith(
      "valid-admin-token",
      expect.objectContaining({ arming_delay_sec: 10 })
    );
  });

  it("Phase 2: OpsCenterPage switches between 'MILP and RR' and 'MILP vs RR' (paired), shows expected total time, and calls startPairedAdminTest", async () => {
    const api = await import("../lib/api");
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /MILP and RR/i })).toBeInTheDocument();
    });
    const pairedBtn = screen.getByRole("button", { name: /MILP vs RR/i });
    fireEvent.click(pairedBtn);

    // Paired controls appear with defaults: cooldown=20, repeats=3, order=alternate + expected total time + built-in fixed workload badge
    expect((screen.getByLabelText(/Cooldown \(s\)/i) as HTMLInputElement).value).toBe("20");
    expect((screen.getByLabelText(/Repeats \(N\)/i) as HTMLInputElement).value).toBe("3");
    expect((screen.getByLabelText(/Phase Order/i) as HTMLSelectElement).value).toBe("alternate");
    expect(screen.getByTestId("ops-expected-total-time")).toHaveTextContent(/Expected total:/i);
    expect(screen.getByTestId("ops-paired-workload-note")).toHaveTextContent(
      /server-side fixed workload/i
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Start$/i }));
    });
    await waitFor(() => {
      expect(vi.mocked(api.startPairedAdminTest)).toHaveBeenCalledTimes(1);
    });
    expect(vi.mocked(api.startPairedAdminTest)).toHaveBeenCalledWith(
      "valid-admin-token",
      expect.objectContaining({
        cooldown_s: 20,
        order: "alternate",
        repeats: 3,
        load_source: "simulator",
      })
    );
  });

  it("Phase 2: SummaryComparisonPanel displays separate Balance table (MILP | RR | Better | Difference %), validity badges, verdict, and Speed/reliability informational table", () => {
    render(
      <SummaryComparisonPanel
        summaryRows={[
          {
            test_id: "p0-milp",
            mode: "milp",
            seed: "42",
            duration_s: "30",
            lambda_per_client: "3",
            heavy_ratio: "0.5",
            requests: "90",
            failed: "0",
            avg_ms: "140.0",
            p50_ms: "120.0",
            p95_ms: "240.0",
            max_ms: "300.0",
            max_queue_ms: "30.0",
            throughput_rps: "3.0",
            worker1_busy_ms: "1000",
            worker2_busy_ms: "1000",
            worker3_busy_ms: "1000",
            busy_time_stddev: "40.0",
            clients_seen: "2",
            ok_count: "90",
            rejected_503_count: "0",
            rejection_rate_pct: "0",
            goodput_rps: "3.0",
            pair_id: "pair-abc",
            pair_index: "0",
            phase_order: "milp_first",
          },
          {
            test_id: "p0-rr",
            mode: "round_robin",
            seed: "42",
            duration_s: "30",
            lambda_per_client: "3",
            heavy_ratio: "0.5",
            requests: "90",
            failed: "0",
            avg_ms: "110.0",
            p50_ms: "100.0",
            p95_ms: "190.0",
            max_ms: "250.0",
            max_queue_ms: "45.0",
            throughput_rps: "3.0",
            worker1_busy_ms: "1200",
            worker2_busy_ms: "900",
            worker3_busy_ms: "900",
            busy_time_stddev: "141.4",
            clients_seen: "2",
            ok_count: "90",
            rejected_503_count: "0",
            rejection_rate_pct: "0",
            goodput_rps: "3.0",
            pair_id: "pair-abc",
            pair_index: "0",
            phase_order: "milp_first",
          },
        ]}
        pairedResults={{
          pair_id: "pair-abc",
          aborted: false,
          status: "evaluated",
          verdict: "RR better balanced",
          valid_pair_count: 3,
          invalid_pair_count: 1,
          min_valid_pairs: 3,
          milp_field_wins: 2,
          rr_field_wins: 5,
          field_ties: 0,
          correlation_note:
            "cpu_stddev_mean and cpu_imbalance_mean are strongly related, so the 7 fields are not 7 independent signals.",
          latency_note: "MILP optimizes load balance, not latency.",
          fields: {
            cpu_stddev_mean: {
              label: "CPU StdDev Mean (%)",
              milp_mean: 9.0,
              rr_mean: 5.0,
              mean_pct_diff: 80.0,
              winner: "RR",
              milp_pairs_won: 0,
              rr_pairs_won: 3,
              ties: 0,
            },
            cpu_peak_max: {
              label: "CPU Peak Max (%)",
              milp_mean: 50.0,
              rr_mean: 40.0,
              mean_pct_diff: 25.0,
              winner: "RR",
              milp_pairs_won: 0,
              rr_pairs_won: 3,
              ties: 0,
            },
            cpu_imbalance_mean: {
              label: "CPU Imbalance Mean (%)",
              milp_mean: 18.0,
              rr_mean: 10.0,
              mean_pct_diff: 80.0,
              winner: "RR",
              milp_pairs_won: 0,
              rr_pairs_won: 3,
              ties: 0,
            },
            busy_time_cv: {
              label: "Worker Busy Time CV",
              milp_mean: 0.25,
              rr_mean: 0.12,
              mean_pct_diff: 108.33,
              winner: "RR",
              milp_pairs_won: 0,
              rr_pairs_won: 3,
              ties: 0,
            },
            heavy_count_spread: {
              label: "Heavy Task Spread",
              milp_mean: 6.0,
              rr_mean: 2.0,
              mean_pct_diff: 200.0,
              winner: "RR",
              milp_pairs_won: 0,
              rr_pairs_won: 3,
              ties: 0,
            },
            task_count_spread: {
              label: "Task Count Spread",
              milp_mean: 1.0,
              rr_mean: 3.0,
              mean_pct_diff: -66.67,
              winner: "MILP",
              milp_pairs_won: 3,
              rr_pairs_won: 0,
              ties: 0,
            },
            max_queue_ms: {
              label: "Max Queue Wait (ms)",
              milp_mean: 30.0,
              rr_mean: 45.0,
              mean_pct_diff: -33.33,
              winner: "MILP",
              milp_pairs_won: 3,
              rr_pairs_won: 0,
              ties: 0,
            },
          },
          informational: {
            avg_ms: { label: "Avg Latency (ok only, ms)", lower_is_better: true, milp_mean: 155.5, rr_mean: 112.25, pct_diff: 38.53 },
            p50_ms: { label: "P50 Latency (ok only, ms)", lower_is_better: true, milp_mean: 130.0, rr_mean: 98.0, pct_diff: 32.65 },
            p95_ms: { label: "P95 Latency (ok only, ms)", lower_is_better: true, milp_mean: 260.0, rr_mean: 205.0, pct_diff: 26.83 },
            failed: { label: "Failed Requests (count)", lower_is_better: true, milp_mean: 0, rr_mean: 1, pct_diff: -100.0 },
            rejected_503_count: { label: "503 Rejections (count)", lower_is_better: true, milp_mean: 0, rr_mean: 1, pct_diff: -100.0 },
            rejection_rate_pct: { label: "503 Rejection Rate (%)", lower_is_better: true, milp_mean: 0.0, rr_mean: 1.1, pct_diff: -100.0 },
            goodput_rps: { label: "Goodput (ok/s)", lower_is_better: false, milp_mean: 3.1, rr_mean: 2.95, pct_diff: 5.08 },
            throughput_rps: { label: "Throughput (req/s)", lower_is_better: false, milp_mean: 3.1, rr_mean: 3.0, pct_diff: 3.33 },
            busy_time_stddev: { label: "Busy-Time Std-Dev (ms)", lower_is_better: true, milp_mean: 42.0, rr_mean: 135.0, pct_diff: -68.89 },
          },
          pairs: [
            { pair_index: 0, phase_order: "milp_first", valid: true, invalid_reasons: [], verdict: "RR better balanced" },
            { pair_index: 1, phase_order: "rr_first", valid: true, invalid_reasons: [], verdict: "RR better balanced" },
            { pair_index: 2, phase_order: "milp_first", valid: true, invalid_reasons: [], verdict: "RR better balanced" },
            { pair_index: 3, phase_order: "rr_first", valid: false, invalid_reasons: ["aborted"], verdict: null },
          ],
        }}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={() => {}}
      />
    );

    expect(screen.getByText(/Balance \(verdict\)/i)).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Better" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Difference %" })).toBeInTheDocument();
    expect(screen.getByTestId("balance-verdict-badge")).toHaveTextContent(/RR better balanced/i);
    expect(screen.getAllByText(/^VALID$/i).length).toBe(3);
    expect(screen.getAllByText(/^INVALID$/i).length).toBe(1);
    expect(
      screen.getByText(/Speed and reliability \(informational, not part of balance verdict\)/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/155\.50 ms/i)).toBeInTheDocument();
    expect(screen.getByText(/112\.25 ms/i)).toBeInTheDocument();
    expect(screen.getByText(/MILP optimizes load balance, not latency\./i)).toBeInTheDocument();
  });

  it("Phase 2: ClientLoadPage replays server-frozen schedule from /test/plan identically across phases and pauses cleanly during cooldown", async () => {
    const api = await import("../lib/api");
    vi.useFakeTimers();
    const baseMs = 1795900000000;
    vi.setSystemTime(baseMs);

    vi.mocked(api.submitContractTask).mockResolvedValue({
      result: { ok: true },
      assigned_worker: "worker-1",
      queue_ms: 0.5,
      exec_ms: 1.0,
      total_ms: 1.5,
    });
    vi.mocked(api.fetchTestPlan).mockImplementation(async () => ({
      paired: true,
      pair_id: "pair-xyz",
      pair_index: 0,
      phase_index: 0,
      test_id: "t-p1",
      mode: "milp",
      seed: 42,
      start_at: baseMs / 1000 + 1,
      duration_s: 3,
      planned_light: 1,
      planned_heavy: 1,
      schedule: [
        { offset_ms: 100, task_type: "heavy" },
        { offset_ms: 300, task_type: "light" },
      ],
    }));
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "armed",
      test_mode: "paired",
      pair_id: "pair-xyz",
      pair_index: 0,
      total_pairs: 2,
      phase_index: 0,
      total_phases: 4,
      phase_order: "milp_first",
      test_id: "t-p1",
      mode: "milp",
      start_at: baseMs / 1000 + 1,
      duration_s: 3,
      seed: 42,
      lambda_per_client: 3,
      heavy_ratio: 0.5,
      server_time: baseMs / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });

    window.history.pushState({}, "", "/client?id=paired-c1");
    render(
      <MemoryRouter
        initialEntries={["/client?id=paired-c1"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    const phase1Types = vi.mocked(api.submitContractTask).mock.calls.map((c) => c[0].task_type);
    expect(phase1Types).toEqual(["heavy", "light"]);

    // Transition to cooldown -> client pauses without disabling sync
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "cooldown",
      test_mode: "paired",
      pair_id: "pair-xyz",
      pair_index: 0,
      total_pairs: 2,
      phase_index: 0,
      total_phases: 4,
      cooldown_remaining_s: 20,
      server_time: Date.now() / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");
    expect(screen.getByText(/Cooldown between phases/i)).toBeInTheDocument();

    // Phase 2 arms with new test_id and identical frozen schedule
    const p2StartSec = Date.now() / 1000 + 1;
    vi.mocked(api.fetchTestPlan).mockImplementation(async () => ({
      paired: true,
      pair_id: "pair-xyz",
      pair_index: 0,
      phase_index: 1,
      test_id: "t-p2",
      mode: "round_robin",
      seed: 42,
      start_at: p2StartSec,
      duration_s: 3,
      planned_light: 1,
      planned_heavy: 1,
      schedule: [
        { offset_ms: 100, task_type: "heavy" },
        { offset_ms: 300, task_type: "light" },
      ],
    }));
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "armed",
      test_mode: "paired",
      pair_id: "pair-xyz",
      pair_index: 0,
      total_pairs: 2,
      phase_index: 1,
      total_phases: 4,
      phase_order: "milp_first",
      test_id: "t-p2",
      mode: "round_robin",
      start_at: p2StartSec,
      duration_s: 3,
      seed: 42,
      lambda_per_client: 3,
      heavy_ratio: 0.5,
      server_time: Date.now() / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });

    vi.mocked(api.submitContractTask).mockClear();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3200);
    });
    const phase2Types = vi.mocked(api.submitContractTask).mock.calls.map((c) => c[0].task_type);
    expect(phase2Types).toEqual(["heavy", "light"]);
  });

  it("Phase 2B: ClientLoadPage automatically pauses during server-side fixed MILP vs RR (load_source='simulator') and sends zero tasks", async () => {
    const api = await import("../lib/api");
    vi.useFakeTimers();
    const baseMs = 1795900500000;
    vi.setSystemTime(baseMs);

    vi.mocked(api.submitContractTask).mockClear();
    vi.mocked(api.fetchTestPlan).mockClear();
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "running",
      test_mode: "paired",
      load_source: "simulator",
      pair_id: "pair-fixed-1",
      pair_index: 0,
      total_pairs: 3,
      phase_index: 0,
      total_phases: 6,
      phase_order: "milp_first",
      test_id: "t-sim-1",
      mode: "milp",
      start_at: baseMs / 1000,
      duration_s: 30,
      seed: 42,
      lambda_per_client: 3,
      heavy_ratio: 0.5,
      server_time: baseMs / 1000,
      sent: 10,
      ok: 10,
      failed: 0,
    });

    window.history.pushState({}, "", "/client?id=idle-browser");
    render(
      <MemoryRouter
        initialEntries={["/client?id=idle-browser"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });

    expect(vi.mocked(api.fetchTestPlan)).not.toHaveBeenCalled();
    expect(vi.mocked(api.submitContractTask)).not.toHaveBeenCalled();
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");
    expect(screen.getByText(/server-side fixed workload/i)).toBeInTheDocument();
  });

  it("Paired Load Source: OpsCenterPage defaults MILP vs RR to external clients when synced /client tabs are ready and guards 0-client external starts", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.startPairedAdminTest).mockClear();
    vi.mocked(api.fetchRegisteredClients).mockResolvedValue({
      count: 3,
      clients: ["client-1", "client-2", "client-3"],
      window_sec: 10,
    });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("ops-clients-ready")).toHaveTextContent(/Clients Ready:\s*3/i);
    });

    fireEvent.click(screen.getByRole("button", { name: /MILP vs RR/i }));

    // Load Source selector appears and auto-selects 'external' because 3 /client portals are ready
    const loadSourceSelect = screen.getByLabelText(/Load Source/i) as HTMLSelectElement;
    expect(loadSourceSelect.value).toBe("external");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Start$/i }));
    });
    await waitFor(() => {
      expect(vi.mocked(api.startPairedAdminTest)).toHaveBeenCalledTimes(1);
    });
    expect(vi.mocked(api.startPairedAdminTest)).toHaveBeenCalledWith(
      "valid-admin-token",
      expect.objectContaining({
        load_source: "external",
        repeats: 3,
        order: "alternate",
      })
    );
  });

  it("Paired Load Source: OpsCenterPage blocks starting MILP vs RR with External Clients when 0 synced clients are ready", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.startPairedAdminTest).mockClear();
    vi.mocked(api.fetchRegisteredClients).mockResolvedValue({
      count: 0,
      clients: [],
      window_sec: 10,
    });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /MILP vs RR/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /MILP vs RR/i }));

    const loadSourceSelect = screen.getByLabelText(/Load Source/i) as HTMLSelectElement;
    expect(loadSourceSelect.value).toBe("simulator");
    fireEvent.change(loadSourceSelect, { target: { value: "external" } });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Start$/i }));
    });
    expect(vi.mocked(api.startPairedAdminTest)).not.toHaveBeenCalled();
    expect(screen.getByText(/Open at least 1 \/client tab/i)).toBeInTheDocument();
  });

  it("ClientLoadPage Sync mode reflects live admin rate (e.g. 5) without injecting a mixed task-type option", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "armed",
      test_id: "sync-truth-1",
      mode: "milp",
      start_at: Date.now() / 1000 + 30,
      duration_s: 30,
      seed: 42,
      lambda_per_client: 5,
      heavy_ratio: 0.5,
      server_time: Date.now() / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });

    window.history.pushState({}, "", "/client?id=truth-c1");
    render(
      <MemoryRouter
        initialEntries={["/client?id=truth-c1"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      const rateInput = screen.getByLabelText(/Tasks per second/i) as HTMLInputElement;
      expect(rateInput.value).toBe("5");
    });
    const typeSelect = screen.getByLabelText(/Task type/i) as HTMLSelectElement;
    expect(Array.from(typeSelect.options).map((o) => o.value)).toEqual(["light", "heavy"]);
    expect(typeSelect.value).toBe("light");
  });

  it("SummaryComparisonPanel renders strictly 2 CSV buttons without worker_samples or stacking run history", () => {
    const onDownload = vi.fn();
    const rows: TestSummaryRow[] = Array.from({ length: 12 }, (_, idx) => ({
      test_id: `t-hist-${idx + 1}`,
      mode: idx % 2 === 0 ? "milp" : "round_robin",
      seed: "42",
      duration_s: "30",
      lambda_per_client: "3",
      heavy_ratio: "0.5",
      requests: "90",
      failed: "0",
      avg_ms: "120.0",
      p50_ms: "110.0",
      p95_ms: "210.0",
      max_ms: "300.0",
      max_queue_ms: "20.0",
      throughput_rps: "3.0",
      worker1_busy_ms: "1000",
      worker2_busy_ms: "1000",
      worker3_busy_ms: "1000",
      busy_time_stddev: "40.0",
      clients_seen: "3",
    }));

    render(
      <SummaryComparisonPanel
        summaryRows={rows}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={onDownload}
      />
    );

    // Strictly 2 CSV buttons (test_summary.csv and test_log.csv), no worker_samples.csv
    const summaryBtn = screen.getByRole("button", { name: /test_summary\.csv/i });
    const logBtn = screen.getByRole("button", { name: /test_log\.csv/i });
    expect(summaryBtn).toBeInTheDocument();
    expect(logBtn).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /worker_samples\.csv/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/worker_samples\.csv/i)).not.toBeInTheDocument();

    // Stacking Run History toggle and old rows are completely removed
    expect(screen.queryByTestId("toggle-run-history")).not.toBeInTheDocument();
    expect(screen.queryByText(/Show Run History/i)).not.toBeInTheDocument();
    expect(screen.queryByText("t-hist-1")).not.toBeInTheDocument();
    expect(screen.queryByText("t-hist-12")).not.toBeInTheDocument();

    fireEvent.click(summaryBtn);
    fireEvent.click(logBtn);
    expect(onDownload).toHaveBeenNthCalledWith(1, "summary");
    expect(onDownload).toHaveBeenNthCalledWith(2, "log");
  });

  it("OpsCenterPage replaces previous single test on screen (never stacks) and scopes CSV downloads to single/paired", async () => {
    const api = await import("../lib/api");
    const row1: TestSummaryRow = {
      test_id: "single-run-1",
      mode: "milp",
      seed: "42",
      duration_s: "30",
      lambda_per_client: "3",
      heavy_ratio: "0.3",
      requests: "90",
      failed: "0",
      avg_ms: "110.0",
      p50_ms: "100.0",
      p95_ms: "180.0",
      max_ms: "220.0",
      max_queue_ms: "12.0",
      throughput_rps: "3.0",
      worker1_busy_ms: "1000",
      worker2_busy_ms: "1000",
      worker3_busy_ms: "1000",
      busy_time_stddev: "20.0",
      clients_seen: "2",
    };
    const row2: TestSummaryRow = {
      ...row1,
      test_id: "single-run-2",
      mode: "round_robin",
      avg_ms: "145.0",
      busy_time_stddev: "95.0",
    };

    try {
      vi.mocked(api.downloadStatsFile).mockClear();
      vi.mocked(api.fetchTestStatus).mockResolvedValue({ state: "idle", sent: 0, ok: 0, failed: 0 });
      vi.mocked(api.fetchStatsSummary).mockResolvedValue([]);
      sessionStorage.setItem("cb_admin_token", "valid-admin-token");

      render(
        <MemoryRouter
          initialEntries={["/ops"]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <OpsCenterPage />
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByRole("button", { name: /^Start$/i })).not.toBeDisabled();
      });

      // Strictly 2 CSV buttons on /ops; no worker_samples.csv
      const summaryBtn = screen.getByRole("button", { name: /test_summary\.csv/i });
      const logBtn = screen.getByRole("button", { name: /test_log\.csv/i });
      expect(screen.queryByRole("button", { name: /worker_samples\.csv/i })).not.toBeInTheDocument();
      expect(screen.queryByTestId("toggle-run-history")).not.toBeInTheDocument();

      fireEvent.click(summaryBtn);
      fireEvent.click(logBtn);
      await waitFor(() => {
        expect(vi.mocked(api.downloadStatsFile)).toHaveBeenCalledTimes(2);
      });
      expect(vi.mocked(api.downloadStatsFile)).toHaveBeenNthCalledWith(
        1,
        "valid-admin-token",
        "summary",
        false,
        "single"
      );
      expect(vi.mocked(api.downloadStatsFile)).toHaveBeenNthCalledWith(
        2,
        "valid-admin-token",
        "log",
        false,
        "paired"
      );

      // Start & complete 1st single run -> shows single-run-1 (1 row)
      vi.mocked(api.startAdminTest).mockResolvedValueOnce({
        state: "armed",
        test_id: "single-run-1",
        mode: "milp",
        sent: 0,
        ok: 0,
        failed: 0,
      });
      vi.mocked(api.fetchStatsSummary).mockResolvedValue([row1]);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Start$/i }));
      });
      await waitFor(() => {
        expect(screen.getByRole("button", { name: /^Stop$/i })).not.toBeDisabled();
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Stop$/i }));
      });
      await waitFor(() => {
        expect(screen.getByTestId("ops-session-results-table")).toHaveTextContent("single-run-1");
      });
      expect(
        screen.getByTestId("ops-session-results-table").querySelectorAll("tbody tr")
      ).toHaveLength(1);

      // Start & complete 2nd single run -> immediately replaces single-run-1 (strictly 1 row: single-run-2)
      vi.mocked(api.startAdminTest).mockResolvedValueOnce({
        state: "armed",
        test_id: "single-run-2",
        mode: "round_robin",
        sent: 0,
        ok: 0,
        failed: 0,
      });
      vi.mocked(api.fetchStatsSummary).mockResolvedValue([row1, row2]);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Start$/i }));
      });
      // Immediately replaced on Start — previous test disappears
      expect(screen.queryByText("single-run-1")).not.toBeInTheDocument();

      await waitFor(() => {
        expect(screen.getByRole("button", { name: /^Stop$/i })).not.toBeDisabled();
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Stop$/i }));
      });
      await waitFor(() => {
        expect(screen.getByTestId("ops-session-results-table")).toHaveTextContent("single-run-2");
      });
      const rowsInTable = screen
        .getByTestId("ops-session-results-table")
        .querySelectorAll("tbody tr");
      expect(rowsInTable).toHaveLength(1);
      expect(screen.queryByText("single-run-1")).not.toBeInTheDocument();
    } finally {
      vi.mocked(api.fetchStatsSummary).mockResolvedValue([]);
      vi.mocked(api.fetchTestStatus).mockResolvedValue({ state: "idle", sent: 0, ok: 0, failed: 0 });
    }
  });

  it("BenchmarkSection scopes CSV downloads to single/paired and never exposes worker_samples.csv", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.downloadStatsFile).mockClear();
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/benchmark"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <DashboardPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /test_summary\.csv/i })).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /test_log\.csv/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /worker_samples\.csv/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId("toggle-run-history")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /test_summary\.csv/i }));
    fireEvent.click(screen.getByRole("button", { name: /test_log\.csv/i }));
    await waitFor(() => {
      expect(vi.mocked(api.downloadStatsFile)).toHaveBeenCalledTimes(2);
    });
    expect(vi.mocked(api.downloadStatsFile)).toHaveBeenNthCalledWith(
      1,
      "valid-admin-token",
      "summary",
      false,
      "single"
    );
    expect(vi.mocked(api.downloadStatsFile)).toHaveBeenNthCalledWith(
      2,
      "valid-admin-token",
      "log",
      false,
      "paired"
    );
  });

  it("Header shows neutral dash instead of false OR-Tools MILP when snapshot is null", () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <Header snapshot={null} connectionState="DISCONNECTED" isStale={false} />
      </MemoryRouter>
    );
    expect(screen.getByTestId("active-scheduler-pill")).toHaveTextContent("—");
  });

  it("ClientLoadPage stays stopped after clicking Stop while Armed and omits out-of-range client_rate (>10)", async () => {
    const api = await import("../lib/api");
    vi.useFakeTimers();
    const baseMs = 1795901000000;
    vi.setSystemTime(baseMs);
    vi.mocked(api.submitContractTask).mockClear();

    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "armed",
      test_id: "arm-stop-1",
      mode: "milp",
      start_at: baseMs / 1000 + 20,
      duration_s: 30,
      seed: 42,
      lambda_per_client: 15,
      heavy_ratio: 1,
      server_time: baseMs / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });

    window.history.pushState({}, "", "/client?id=arm-stop-c1");
    render(
      <MemoryRouter
        initialEntries={["/client?id=arm-stop-c1"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <ClientLoadPage />
      </MemoryRouter>
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Armed");

    // Clicking Stop while Armed records test_id as handled so next 1.5s poll does NOT re-arm
    fireEvent.click(screen.getByRole("button", { name: /^Stop$/i }));
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3500);
    });
    expect(screen.getByTestId("client-stream-badge")).toHaveTextContent("Stopped");

    // Next test with lambda=15 (>10) dispatches without out-of-bounds client_rate to avoid HTTP 422
    vi.mocked(api.fetchTestStatus).mockResolvedValue({
      state: "running",
      test_id: "high-rate-2",
      mode: "milp",
      start_at: baseMs / 1000 + 3,
      duration_s: 10,
      seed: 42,
      lambda_per_client: 15,
      heavy_ratio: 1,
      server_time: Date.now() / 1000,
      sent: 0,
      ok: 0,
      failed: 0,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(vi.mocked(api.submitContractTask).mock.calls.length).toBeGreaterThanOrEqual(1);
    const sentPayload = vi.mocked(api.submitContractTask).mock.calls[0][0] as unknown as Record<string, unknown>;
    expect(sentPayload.client_rate).toBeUndefined();
  });

  it("SummaryComparisonPanel hides fake 0.00% balance rows when paired run has 0 valid pairs", () => {
    render(
      <SummaryComparisonPanel
        summaryRows={[]}
        pairedResults={{
          pair_id: "pair-aborted",
          aborted: true,
          status: "insufficient_data",
          verdict: null,
          valid_pair_count: 0,
          invalid_pair_count: 1,
          min_valid_pairs: 3,
          milp_field_wins: 0,
          rr_field_wins: 0,
          field_ties: 0,
          fields: {},
          pairs: [{ pair_index: 0, phase_order: "milp_first", valid: false, invalid_reasons: ["aborted"], verdict: null }],
          correlation_note: "note",
          latency_note: "MILP optimizes load balance, not latency.",
        }}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={() => {}}
      />
    );
    expect(
      screen.getByText(/No valid completed pairs available for balance evaluation yet/i)
    ).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Better" })).not.toBeInTheDocument();
  });

  it("OpsCenterPage shows Connecting instead of false Worker Nodes Offline before first telemetry snapshot", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.fetchSnapshotFallback).mockImplementationOnce(() => new Promise(() => {}));
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText(/Connecting to live cluster telemetry/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Worker Nodes Offline/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/^OFFLINE$/)).not.toBeInTheDocument();
  });

  it("OpsCenterPage hides previous CSV runs on idle load and renders strictly 1 unified table in singleTableOnly paired mode", async () => {
    const api = await import("../lib/api");
    vi.mocked(api.fetchStatsSummary).mockResolvedValue([
      {
        test_id: "old-csv-milp",
        mode: "milp",
        seed: "42",
        duration_s: "30",
        lambda_per_client: "3",
        heavy_ratio: "0.5",
        requests: "90",
        failed: "0",
        avg_ms: "100",
        p50_ms: "90",
        p95_ms: "180",
        max_ms: "220",
        max_queue_ms: "10",
        throughput_rps: "3",
        worker1_busy_ms: "1000",
        worker2_busy_ms: "1000",
        worker3_busy_ms: "1000",
        busy_time_stddev: "0",
      },
      {
        test_id: "old-csv-rr",
        mode: "round_robin",
        seed: "42",
        duration_s: "30",
        lambda_per_client: "3",
        heavy_ratio: "0.5",
        requests: "90",
        failed: "0",
        avg_ms: "120",
        p50_ms: "110",
        p95_ms: "200",
        max_ms: "250",
        max_queue_ms: "20",
        throughput_rps: "3",
        worker1_busy_ms: "1200",
        worker2_busy_ms: "900",
        worker3_busy_ms: "900",
        busy_time_stddev: "141",
      },
    ]);
    vi.mocked(api.fetchTestStatus).mockResolvedValue({ state: "idle", sent: 0, ok: 0, failed: 0 });
    sessionStorage.setItem("cb_admin_token", "valid-admin-token");
    const { container, unmount } = render(
      <MemoryRouter
        initialEntries={["/ops"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OpsCenterPage />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText(/No test run in this session yet/i)).toBeInTheDocument();
    });
    expect(container.querySelectorAll("table")).toHaveLength(0);
    expect(screen.queryByText(/old-csv-milp/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/old-csv-rr/i)).not.toBeInTheDocument();
    unmount();

    // Verify paired singleTableOnly mode renders strictly ONE unified table
    const { container: pairedContainer } = render(
      <SummaryComparisonPanel
        singleTableOnly={true}
        opsMode="paired"
        summaryRows={[]}
        pairedResults={{
          pair_id: "pair-spot-1",
          aborted: false,
          status: "evaluated",
          verdict: "MILP better balanced",
          valid_pair_count: 3,
          invalid_pair_count: 0,
          min_valid_pairs: 3,
          milp_field_wins: 5,
          rr_field_wins: 1,
          field_ties: 1,
          fields: {
            cpu_stddev_mean: { label: "CPU StdDev Mean (%)", milp_mean: 2.1, rr_mean: 4.2, mean_pct_diff: -50, winner: "MILP", milp_pairs_won: 3, rr_pairs_won: 0, ties: 0 },
            cpu_peak_max: { label: "CPU Peak Max (%)", milp_mean: 18, rr_mean: 25, mean_pct_diff: -28, winner: "MILP", milp_pairs_won: 3, rr_pairs_won: 0, ties: 0 },
            cpu_imbalance_mean: { label: "CPU Imbalance Mean (%)", milp_mean: 4.5, rr_mean: 9.0, mean_pct_diff: -50, winner: "MILP", milp_pairs_won: 3, rr_pairs_won: 0, ties: 0 },
            busy_time_cv: { label: "Worker Busy Time CV", milp_mean: 0.05, rr_mean: 0.12, mean_pct_diff: -58, winner: "MILP", milp_pairs_won: 3, rr_pairs_won: 0, ties: 0 },
            heavy_count_spread: { label: "Heavy Task Spread", milp_mean: 1, rr_mean: 4, mean_pct_diff: -75, winner: "MILP", milp_pairs_won: 3, rr_pairs_won: 0, ties: 0 },
            task_count_spread: { label: "Task Count Spread", milp_mean: 1, rr_mean: 1, mean_pct_diff: 0, winner: "Tie", milp_pairs_won: 0, rr_pairs_won: 0, ties: 3 },
            max_queue_ms: { label: "Max Queue Wait (ms)", milp_mean: 35, rr_mean: 30, mean_pct_diff: 16.7, winner: "RR", milp_pairs_won: 0, rr_pairs_won: 3, ties: 0 },
          },
          informational: {
            avg_ms: { label: "Avg Latency", lower_is_better: true, milp_mean: 220, rr_mean: 210, pct_diff: 4.8 },
            p50_ms: { label: "P50 Latency", lower_is_better: true, milp_mean: 200, rr_mean: 195, pct_diff: 2.6 },
            p95_ms: { label: "P95 Latency", lower_is_better: true, milp_mean: 410, rr_mean: 450, pct_diff: -8.9 },
            failed: { label: "Failed", lower_is_better: true, milp_mean: 0, rr_mean: 0, pct_diff: 0 },
            rejected_503_count: { label: "503", lower_is_better: true, milp_mean: 0, rr_mean: 0, pct_diff: 0 },
            rejection_rate_pct: { label: "503%", lower_is_better: true, milp_mean: 0, rr_mean: 0, pct_diff: 0 },
            goodput_rps: { label: "Goodput", lower_is_better: false, milp_mean: 6.0, rr_mean: 6.0, pct_diff: 0 },
            throughput_rps: { label: "Throughput", lower_is_better: false, milp_mean: 6.0, rr_mean: 6.0, pct_diff: 0 },
            busy_time_stddev: { label: "Busy StdDev", lower_is_better: true, milp_mean: 50, rr_mean: 120, pct_diff: -58.3 },
          },
          pairs: [
            { pair_index: 0, phase_order: "milp_first", valid: true, invalid_reasons: [], verdict: "MILP better balanced" },
            { pair_index: 1, phase_order: "rr_first", valid: true, invalid_reasons: [], verdict: "MILP better balanced" },
            { pair_index: 2, phase_order: "milp_first", valid: true, invalid_reasons: [], verdict: "MILP better balanced" },
          ],
          correlation_note: "note",
          latency_note: "MILP optimizes load balance, not latency.",
        }}
        summaryError={null}
        onRefresh={() => {}}
        onDownload={() => {}}
      />
    );
    expect(pairedContainer.querySelectorAll("table")).toHaveLength(1);
    expect(screen.getByTestId("ops-session-results-table")).toBeInTheDocument();
    expect(screen.queryByTestId("toggle-run-history")).not.toBeInTheDocument();
    vi.mocked(api.fetchStatsSummary).mockResolvedValue([]);
  });
});
