import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Play,
  Radio,
  Square,
  WifiOff,
} from "lucide-react";
import {
  ApiError,
  fetchTestPlan,
  fetchTestStatus,
  submitContractTask,
  type TestPlanScheduleItem,
  type TestStatusResponse,
} from "../lib/api";
import {
  buildHeavyHashRequest,
  buildLightCgpaRequest,
  DEFAULT_CGPA_COURSES,
  DEFAULT_HASH_INPUT,
  DEFAULT_HASH_ITERATIONS,
} from "../lib/taskPayloads";

const STORAGE_CLIENT_ID_KEY = "cloudbalance_client_id";
const MIN_RATE = 0.5;
const MAX_RATE = 10;
const STATUS_POLL_MS = 1500;
const MAX_CATCHUP_BURST = 3;

export function sampleExponentialGapMs(
  ratePerSec: number,
  rand: () => number = Math.random
): number {
  const safeU = Math.min(1 - 1e-12, Math.max(0, rand()));
  return (-Math.log(Math.max(1e-12, 1 - safeU)) / ratePerSec) * 1000;
}

function hashClientId(clientId: string): number {
  let hash = 2166136261;
  for (let i = 0; i < clientId.length; i += 1) {
    hash ^= clientId.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

function createSeededRng(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function resolveClientId(search: string): string {
  const params = new URLSearchParams(search);
  const queryId = params.get("id")?.trim();
  if (queryId) {
    return queryId.slice(0, 64);
  }
  try {
    const stored = window.localStorage.getItem(STORAGE_CLIENT_ID_KEY)?.trim();
    if (stored) {
      return stored.slice(0, 64);
    }
    const generated = `client-${Math.random().toString(16).slice(2, 6).padEnd(4, "0")}`;
    window.localStorage.setItem(STORAGE_CLIENT_ID_KEY, generated);
    return generated;
  } catch {
    return `client-${Math.random().toString(16).slice(2, 6).padEnd(4, "0")}`;
  }
}

interface ActiveRunConfig {
  mode: "manual" | "sync";
  rate: number;
  fixedType: "light" | "heavy";
  heavyRatio: number;
  rand: () => number;
  testId: string | null;
  startWallMs?: number;
  frozenSchedule?: TestPlanScheduleItem[] | null;
  scheduleIndex?: number;
}

export const ClientLoadPage: React.FC = () => {
  const clientId = useMemo(
    () =>
      typeof window !== "undefined"
        ? resolveClientId(window.location.search)
        : "client-0000",
    []
  );

  const [syncWithAdmin, setSyncWithAdmin] = useState<boolean>(true);
  const [rateInput, setRateInput] = useState<string>("3");
  const [taskType, setTaskType] = useState<"light" | "heavy">("light");
  const [running, setRunning] = useState<boolean>(false);
  const [armedWait, setArmedWait] = useState<boolean>(false);

  const [sent, setSent] = useState<number>(0);
  const [ok, setOk] = useState<number>(0);
  const [failed, setFailed] = useState<number>(0);
  const [latencySumMs, setLatencySumMs] = useState<number>(0);
  const [lastWorker, setLastWorker] = useState<string | null>(null);
  const [elapsedMs, setElapsedMs] = useState<number>(0);

  const [validationError, setValidationError] = useState<string | null>(null);
  const [drainNotice, setDrainNotice] = useState<string | null>(null);
  const [lastError, setLastError] = useState<string | null>(null);
  const [testStatus, setTestStatus] = useState<TestStatusResponse | null>(null);
  const [controllerUnreachable, setControllerUnreachable] = useState<boolean>(false);

  const syncWithAdminRef = useRef<boolean>(true);
  const runningRef = useRef<boolean>(false);
  const armedWaitRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const timerRef = useRef<number | null>(null);
  const armTimerRef = useRef<number | null>(null);
  const deadlineTimerRef = useRef<number | null>(null);
  const tickIntervalRef = useRef<number | null>(null);
  const startTimeRef = useRef<number>(0);
  const nextDueWallMsRef = useRef<number>(0);
  const deadlineWallMsRef = useRef<number>(Number.POSITIVE_INFINITY);
  const armedTargetWallMsRef = useRef<number | null>(null);
  const armedStatusRef = useRef<TestStatusResponse | null>(null);
  const frozenPlanCacheRef = useRef<{ testId: string; schedule: TestPlanScheduleItem[] } | null>(null);
  const runEpochRef = useRef<number>(0);
  const pollSeqRef = useRef<number>(0);
  const clockOffsetMsRef = useRef<number>(0);
  const activeSyncTestIdRef = useRef<string | null>(null);
  const handledSyncTestIdRef = useRef<string | null>(null);
  const activeRunConfigRef = useRef<ActiveRunConfig | null>(null);

  const parsedRate = Number(rateInput);
  const isRateValid =
    Number.isFinite(parsedRate) && parsedRate >= MIN_RATE && parsedRate <= MAX_RATE;

  const clearTimers = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (armTimerRef.current !== null) {
      window.clearTimeout(armTimerRef.current);
      armTimerRef.current = null;
    }
    if (deadlineTimerRef.current !== null) {
      window.clearTimeout(deadlineTimerRef.current);
      deadlineTimerRef.current = null;
    }
    if (tickIntervalRef.current !== null) {
      window.clearInterval(tickIntervalRef.current);
      tickIntervalRef.current = null;
    }
  }, []);

  const stopLoop = useCallback(
    (notice?: string) => {
      const stopTid =
        activeSyncTestIdRef.current ??
        (armedStatusRef.current
          ? (armedStatusRef.current.test_id ?? "synced-test")
          : null);
      if (stopTid) {
        handledSyncTestIdRef.current = stopTid;
      }
      runningRef.current = false;
      armedWaitRef.current = false;
      activeSyncTestIdRef.current = null;
      activeRunConfigRef.current = null;
      armedTargetWallMsRef.current = null;
      armedStatusRef.current = null;
      deadlineWallMsRef.current = Number.POSITIVE_INFINITY;
      runEpochRef.current += 1;
      clearTimers();
      if (startTimeRef.current > 0) {
        setElapsedMs(Math.max(0, Date.now() - startTimeRef.current));
      }
      setArmedWait(false);
      setRunning(false);
      if (notice !== undefined) {
        setDrainNotice(notice);
      }
    },
    [clearTimers]
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      runningRef.current = false;
      armedWaitRef.current = false;
      runEpochRef.current += 1;
      clearTimers();
    };
  }, [clearTimers]);

  const dispatchSingleTask = useCallback(
    async (rate: number, selectedType: "light" | "heavy", epoch: number) => {
      const sentAtSec = (Date.now() + clockOffsetMsRef.current) / 1000;
      const baseMeta = {
        sent_at: sentAtSec,
        ...(Number.isFinite(rate) && rate >= MIN_RATE && rate <= MAX_RATE
          ? { client_rate: rate }
          : {}),
      };
      const requestBody =
        selectedType === "heavy"
          ? buildHeavyHashRequest(
              clientId,
              DEFAULT_HASH_INPUT,
              DEFAULT_HASH_ITERATIONS,
              { ...baseMeta, client_task_type: "heavy" }
            )
          : buildLightCgpaRequest(clientId, DEFAULT_CGPA_COURSES, {
              ...baseMeta,
              client_task_type: "light",
            });

      setSent((prev) => prev + 1);
      try {
        const res = await submitContractTask(requestBody);
        if (runEpochRef.current !== epoch) return;
        setOk((prev) => prev + 1);
        setLatencySumMs((prev) => prev + res.total_ms);
        setLastWorker(res.assigned_worker);
        setLastError(null);
      } catch (err) {
        if (runEpochRef.current !== epoch) return;
        setFailed((prev) => prev + 1);
        if (err instanceof ApiError && err.status === 409) {
          stopLoop("Test finishing, try again in a few seconds.");
        } else {
          setLastError(
            err instanceof Error ? err.message : "Task request failed"
          );
        }
      }
    },
    [clientId, stopLoop]
  );

  const scheduleNextTick = useCallback(
    (epoch: number) => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      const runStep = (catchUpTriggered: boolean) => {
        if (!runningRef.current || runEpochRef.current !== epoch) return;
        const cfg = activeRunConfigRef.current;
        if (!cfg) return;

        const now = Date.now();
        if (cfg.frozenSchedule && cfg.frozenSchedule.length > 0) {
          const anchorMs = cfg.startWallMs ?? startTimeRef.current;
          const frozenGraceDeadline = deadlineWallMsRef.current + 250;
          if (now >= frozenGraceDeadline) {
            stopLoop("Test duration reached — client stopped.");
            return;
          }
          let idx = cfg.scheduleIndex ?? 0;
          while (
            runningRef.current &&
            runEpochRef.current === epoch &&
            idx < cfg.frozenSchedule.length
          ) {
            const item = cfg.frozenSchedule[idx];
            const dueMs = anchorMs + item.offset_ms;
            if (dueMs > now) {
              break;
            }
            if (dueMs >= frozenGraceDeadline) {
              stopLoop("Test duration reached — client stopped.");
              return;
            }
            idx += 1;
            cfg.scheduleIndex = idx;
            void dispatchSingleTask(cfg.rate, item.task_type, epoch);
          }

          if (!runningRef.current || runEpochRef.current !== epoch) return;
          if (idx >= cfg.frozenSchedule.length) {
            return;
          }
          const nextDue = anchorMs + cfg.frozenSchedule[idx].offset_ms;
          nextDueWallMsRef.current = nextDue;
          if (nextDue >= frozenGraceDeadline) {
            return;
          }
          const delayMs = Math.max(0, nextDue - Date.now());
          timerRef.current = window.setTimeout(() => runStep(false), delayMs);
          return;
        }

        if (now >= deadlineWallMsRef.current) {
          stopLoop("Test duration reached — client stopped.");
          return;
        }

        let burst = 0;
        const maxBurst = catchUpTriggered ? MAX_CATCHUP_BURST : 1;
        while (
          runningRef.current &&
          runEpochRef.current === epoch &&
          nextDueWallMsRef.current <= now &&
          burst < maxBurst
        ) {
          if (nextDueWallMsRef.current >= deadlineWallMsRef.current) {
            stopLoop("Test duration reached — client stopped.");
            return;
          }
          const roll = cfg.rand();
          const chosenType: "light" | "heavy" =
            cfg.mode === "sync"
              ? roll < cfg.heavyRatio
                ? "heavy"
                : "light"
              : cfg.fixedType;
          void dispatchSingleTask(cfg.rate, chosenType, epoch);
          nextDueWallMsRef.current += sampleExponentialGapMs(cfg.rate, cfg.rand);
          burst += 1;
        }

        // If browser sleep left nextDue behind now even after burst cap, fast-forward cleanly.
        let guard = 0;
        while (nextDueWallMsRef.current <= now && guard < 10000) {
          if (cfg.mode === "sync") {
            cfg.rand();
          }
          nextDueWallMsRef.current += sampleExponentialGapMs(cfg.rate, cfg.rand);
          guard += 1;
        }

        if (!runningRef.current || runEpochRef.current !== epoch) return;
        if (nextDueWallMsRef.current >= deadlineWallMsRef.current) {
          return;
        }

        const delayMs = Math.max(0, nextDueWallMsRef.current - Date.now());
        timerRef.current = window.setTimeout(() => runStep(false), delayMs);
      };

      if (nextDueWallMsRef.current >= deadlineWallMsRef.current) return;
      const initialDelay = Math.max(0, nextDueWallMsRef.current - Date.now());
      timerRef.current = window.setTimeout(() => runStep(false), initialDelay);
    },
    [dispatchSingleTask, stopLoop]
  );

  const beginRun = useCallback(
    (
      config: ActiveRunConfig,
      startWallMs: number,
      deadlineWallMs: number
    ) => {
      if (runningRef.current) return;
      const now = Date.now();
      if (now >= deadlineWallMs) {
        if (config.testId) {
          handledSyncTestIdRef.current = config.testId;
        }
        return;
      }

      clearTimers();
      setValidationError(null);
      setDrainNotice(null);
      setLastError(null);
      setSent(0);
      setOk(0);
      setFailed(0);
      setLatencySumMs(0);
      setLastWorker(null);
      setElapsedMs(0);

      const epoch = runEpochRef.current + 1;
      runEpochRef.current = epoch;
      runningRef.current = true;
      armedWaitRef.current = false;
      activeSyncTestIdRef.current = config.mode === "sync" ? config.testId : null;
      activeRunConfigRef.current = config;
      armedTargetWallMsRef.current = null;
      armedStatusRef.current = null;
      startTimeRef.current = now;
      deadlineWallMsRef.current = deadlineWallMs;

      if (config.frozenSchedule && config.frozenSchedule.length > 0) {
        const anchorMs = config.startWallMs ?? startWallMs;
        let idx = 0;
        while (
          idx < config.frozenSchedule.length &&
          anchorMs + config.frozenSchedule[idx].offset_ms < now - 1500
        ) {
          idx += 1;
        }
        config.scheduleIndex = idx;
        nextDueWallMsRef.current =
          idx < config.frozenSchedule.length
            ? anchorMs + config.frozenSchedule[idx].offset_ms
            : deadlineWallMs;
      } else {
        // Place first arrival on deterministic deadline-anchored timeline.
        let cursorMs = startWallMs + sampleExponentialGapMs(config.rate, config.rand);
        let catchupGuard = 0;
        while (cursorMs < now && catchupGuard < 50000) {
          if (config.mode === "sync") {
            config.rand();
          }
          cursorMs += sampleExponentialGapMs(config.rate, config.rand);
          catchupGuard += 1;
        }
        nextDueWallMsRef.current = cursorMs;
      }

      setArmedWait(false);
      setRunning(true);

      const effectiveDeadlineMs =
        config.frozenSchedule && config.frozenSchedule.length > 0
          ? deadlineWallMs + 250
          : deadlineWallMs;

      tickIntervalRef.current = window.setInterval(() => {
        if (!runningRef.current || runEpochRef.current !== epoch) return;
        const curNow = Date.now();
        setElapsedMs(Math.max(0, curNow - startTimeRef.current));
        if (curNow >= effectiveDeadlineMs) {
          stopLoop("Test duration reached — client stopped.");
        }
      }, 250);

      if (Number.isFinite(effectiveDeadlineMs)) {
        const remainingMs = Math.max(0, effectiveDeadlineMs - now);
        deadlineTimerRef.current = window.setTimeout(() => {
          if (runningRef.current && runEpochRef.current === epoch) {
            stopLoop("Test duration reached — client stopped.");
          }
        }, remainingMs);
      }

      scheduleNextTick(epoch);
    },
    [clearTimers, scheduleNextTick, stopLoop]
  );

  const startSyncedFromStatus = useCallback(
    (
      status: TestStatusResponse,
      frozenSchedule: TestPlanScheduleItem[] | null = null
    ) => {
      const tid = status.test_id ?? "synced-test";
      if (handledSyncTestIdRef.current === tid) return;
      if (runningRef.current && activeSyncTestIdRef.current === tid) return;

      const lambda = Number(status.lambda_per_client ?? 3);
      const safeRate = Number.isFinite(lambda) && lambda > 0 ? lambda : 3;
      const rawHeavy = Number(status.heavy_ratio ?? 0.3);
      const safeHeavy = Number.isFinite(rawHeavy)
        ? Math.min(1, Math.max(0, rawHeavy))
        : 0.3;
      const durationS = Number(status.duration_s ?? 30);
      const safeDurationMs =
        Number.isFinite(durationS) && durationS > 0 ? durationS * 1000 : 30000;
      const baseSeed = Number(status.seed ?? 42);
      const safeSeed = Number.isFinite(baseSeed) ? Math.trunc(baseSeed) : 42;
      const rng = createSeededRng((safeSeed + hashClientId(clientId)) >>> 0);

      const startWallMs =
        typeof status.start_at === "number" && Number.isFinite(status.start_at)
          ? status.start_at * 1000 - clockOffsetMsRef.current
          : Date.now();
      const deadlineWallMs = startWallMs + safeDurationMs;

      const cachedSched =
        frozenSchedule ??
        (frozenPlanCacheRef.current?.testId === tid
          ? frozenPlanCacheRef.current.schedule
          : null);

      beginRun(
        {
          mode: "sync",
          rate: safeRate,
          fixedType: "light",
          heavyRatio: safeHeavy,
          rand: rng,
          testId: tid,
          startWallMs,
          frozenSchedule: cachedSched,
          scheduleIndex: 0,
        },
        startWallMs,
        deadlineWallMs
      );
    },
    [beginRun, clientId]
  );

  const reconcileSyncState = useCallback(
    (
      res: TestStatusResponse,
      frozenSchedule: TestPlanScheduleItem[] | null = null
    ) => {
      if (!syncWithAdminRef.current) return;

      const state = res.state;
      const tid = res.test_id ?? "synced-test";

      if (res.load_source === "simulator" && state !== "idle") {
        const msg =
          "Paired mode (MILP vs RR) uses the controller's server-side fixed workload — this client is paused automatically.";
        if (runningRef.current || armedWaitRef.current) {
          stopLoop(msg);
        } else {
          setDrainNotice(msg);
        }
        return;
      }

      if (state === "cooldown") {
        if (runningRef.current || armedWaitRef.current) {
          stopLoop("Cooldown between phases — waiting for next phase...");
        } else {
          setDrainNotice("Cooldown between phases — waiting for next phase...");
        }
        return;
      }

      if (state !== "armed" && state !== "running") {
        if (runningRef.current || armedWaitRef.current) {
          const msg =
            state === "draining"
              ? "Test finishing, try again in a few seconds."
              : "Admin test ended — client stopped.";
          stopLoop(msg);
        } else if (state === "idle") {
          setDrainNotice((prev) =>
            prev &&
            (prev.includes("server-side fixed workload") ||
              prev.includes("Cooldown between phases"))
              ? null
              : prev
          );
        }
        return;
      }

      if (handledSyncTestIdRef.current === tid) {
        return;
      }

      if (runningRef.current) {
        if (activeSyncTestIdRef.current !== tid) {
          stopLoop();
        } else {
          return;
        }
      }

      const startWallMs =
        typeof res.start_at === "number" && Number.isFinite(res.start_at)
          ? res.start_at * 1000 - clockOffsetMsRef.current
          : Date.now();
      const durationMs =
        typeof res.duration_s === "number" && res.duration_s > 0
          ? res.duration_s * 1000
          : 30000;
      const deadlineWallMs = startWallMs + durationMs;
      const now = Date.now();

      if (now >= deadlineWallMs) {
        handledSyncTestIdRef.current = tid;
        if (armedWaitRef.current) {
          stopLoop("Test duration already elapsed.");
        }
        return;
      }

      if (state === "armed" && startWallMs > now) {
        if (
          armedWaitRef.current &&
          armedStatusRef.current?.test_id === res.test_id &&
          armedTargetWallMsRef.current !== null &&
          Math.abs(armedTargetWallMsRef.current - startWallMs) < 250
        ) {
          return;
        }
        if (armTimerRef.current !== null) {
          window.clearTimeout(armTimerRef.current);
          armTimerRef.current = null;
        }
        armedWaitRef.current = true;
        armedTargetWallMsRef.current = startWallMs;
        armedStatusRef.current = res;
        setArmedWait(true);
        setDrainNotice(null);

        const waitMs = Math.max(0, startWallMs - now);
        armTimerRef.current = window.setTimeout(() => {
          armTimerRef.current = null;
          if (!mountedRef.current || !syncWithAdminRef.current || !armedStatusRef.current) {
            return;
          }
          startSyncedFromStatus(armedStatusRef.current, frozenSchedule);
        }, waitMs);
        return;
      }

      // Either state === "running" (join/catch-up) or start_at already reached during armed poll
      startSyncedFromStatus(res, frozenSchedule);
    },
    [startSyncedFromStatus, stopLoop]
  );

  const pollNow = useCallback(async (): Promise<void> => {
    const seq = ++pollSeqRef.current;
    try {
      const res = await fetchTestStatus(clientId, syncWithAdminRef.current);
      if (!mountedRef.current || seq !== pollSeqRef.current) return;
      setControllerUnreachable(false);
      if (typeof res.server_time === "number" && Number.isFinite(res.server_time)) {
        clockOffsetMsRef.current = res.server_time * 1000 - Date.now();
      }
      setTestStatus(res);

      let frozenSchedule: TestPlanScheduleItem[] | null = null;
      if (
        syncWithAdminRef.current &&
        res.load_source !== "simulator" &&
        res.pair_id &&
        res.test_id &&
        (res.state === "armed" || res.state === "running")
      ) {
        if (frozenPlanCacheRef.current?.testId === res.test_id) {
          frozenSchedule = frozenPlanCacheRef.current.schedule;
        } else {
          try {
            const plan = await fetchTestPlan(clientId);
            if (!mountedRef.current || seq !== pollSeqRef.current) return;
            if (plan.paired && Array.isArray(plan.schedule) && plan.schedule.length > 0) {
              frozenSchedule = plan.schedule;
              frozenPlanCacheRef.current = {
                testId: res.test_id,
                schedule: plan.schedule,
              };
            }
          } catch {
            // fall back cleanly to deterministic seeded RNG if /test/plan unavailable
          }
        }
      }

      if (!mountedRef.current || seq !== pollSeqRef.current) return;
      reconcileSyncState(res, frozenSchedule);
    } catch {
      if (mountedRef.current && seq === pollSeqRef.current) {
        setControllerUnreachable(true);
      }
    }
  }, [clientId, reconcileSyncState]);

  useEffect(() => {
    let active = true;
    const runPoll = async () => {
      if (!active) return;
      await pollNow();
    };
    void runPoll();
    const id = window.setInterval(() => {
      void runPoll();
    }, STATUS_POLL_MS);

    const handleVisibilityChange = () => {
      if (typeof document !== "undefined" && document.visibilityState !== "visible") {
        return;
      }
      const now = Date.now();
      if (
        armedWaitRef.current &&
        syncWithAdminRef.current &&
        armedTargetWallMsRef.current !== null &&
        armedStatusRef.current !== null &&
        now >= armedTargetWallMsRef.current
      ) {
        if (armTimerRef.current !== null) {
          window.clearTimeout(armTimerRef.current);
          armTimerRef.current = null;
        }
        startSyncedFromStatus(armedStatusRef.current);
      } else if (runningRef.current) {
        setElapsedMs(Math.max(0, now - startTimeRef.current));
        if (now >= deadlineWallMsRef.current) {
          stopLoop("Test duration reached — client stopped.");
        } else if (now >= nextDueWallMsRef.current) {
          // Catch up missed overdue slot immediately on tab visibility restore
          const epoch = runEpochRef.current;
          if (timerRef.current !== null) {
            window.clearTimeout(timerRef.current);
            timerRef.current = null;
          }
          const cfg = activeRunConfigRef.current;
          if (cfg) {
            if (cfg.frozenSchedule && cfg.frozenSchedule.length > 0) {
              scheduleNextTick(epoch);
              void pollNow();
              return;
            }
            let burst = 0;
            while (
              runningRef.current &&
              runEpochRef.current === epoch &&
              nextDueWallMsRef.current <= now &&
              nextDueWallMsRef.current < deadlineWallMsRef.current &&
              burst < MAX_CATCHUP_BURST
            ) {
              const roll = cfg.rand();
              const chosenType: "light" | "heavy" =
                cfg.mode === "sync"
                  ? roll < cfg.heavyRatio
                    ? "heavy"
                    : "light"
                  : cfg.fixedType;
              void dispatchSingleTask(cfg.rate, chosenType, epoch);
              nextDueWallMsRef.current += sampleExponentialGapMs(cfg.rate, cfg.rand);
              burst += 1;
            }
            let guard = 0;
            while (nextDueWallMsRef.current <= now && guard < 10000) {
              if (cfg.mode === "sync") cfg.rand();
              nextDueWallMsRef.current += sampleExponentialGapMs(cfg.rate, cfg.rand);
              guard += 1;
            }
            scheduleNextTick(epoch);
          }
        }
      }
      void pollNow();
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }
    return () => {
      active = false;
      window.clearInterval(id);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibilityChange);
      }
    };
  }, [dispatchSingleTask, pollNow, scheduleNextTick, startSyncedFromStatus, stopLoop]);

  const handleToggleSync = () => {
    const next = !syncWithAdmin;
    syncWithAdminRef.current = next;
    setSyncWithAdmin(next);
    setValidationError(null);
    if (!next) {
      if (runningRef.current || armedWaitRef.current) {
        stopLoop("Switched to Manual mode.");
      }
      void pollNow();
      return;
    }
    if (runningRef.current) {
      stopLoop("Switched to Sync with admin test mode.");
    }
    handledSyncTestIdRef.current = null;
    void pollNow();
  };

  const handleStartManual = () => {
    if (syncWithAdminRef.current || runningRef.current) return;
    if (!isRateValid) {
      setValidationError(
        `Tasks per second must be between ${MIN_RATE} and ${MAX_RATE}.`
      );
      return;
    }
    const now = Date.now();
    beginRun(
      {
        mode: "manual",
        rate: parsedRate,
        fixedType: taskType,
        heavyRatio: taskType === "heavy" ? 1 : 0,
        rand: Math.random,
        testId: null,
      },
      now,
      Number.POSITIVE_INFINITY
    );
  };

  const syncedHasParams =
    testStatus !== null &&
    testStatus.load_source !== "simulator" &&
    (testStatus.state === "armed" || testStatus.state === "running");
  const rawSyncedLambda =
    syncWithAdmin && syncedHasParams && testStatus?.lambda_per_client != null
      ? Number(testStatus.lambda_per_client)
      : Number.NaN;
  const hasValidSyncedLambda =
    Number.isFinite(rawSyncedLambda) && rawSyncedLambda > 0;
  const effectiveDisplayRate = hasValidSyncedLambda ? rawSyncedLambda : parsedRate;
  const displayedRateInputValue = hasValidSyncedLambda
    ? String(testStatus!.lambda_per_client)
    : rateInput;
  const rawSyncedHeavy =
    syncWithAdmin && syncedHasParams && testStatus?.heavy_ratio != null
      ? Number(testStatus.heavy_ratio)
      : Number.NaN;
  const syncedHeavyRatio = Number.isFinite(rawSyncedHeavy)
    ? Math.min(1, Math.max(0, rawSyncedHeavy))
    : null;
  const isSyncedMixed =
    syncedHeavyRatio !== null && syncedHeavyRatio > 0.001 && syncedHeavyRatio < 0.999;
  const displayedTaskTypeValue =
    syncedHeavyRatio === null
      ? taskType
      : syncedHeavyRatio >= 0.999
        ? "heavy"
        : syncedHeavyRatio <= 0.001
          ? "light"
          : "mixed";
  const elapsedSec = elapsedMs / 1000;
  const achievedRate = elapsedSec > 0 ? sent / elapsedSec : 0;
  const avgLatencyMs = ok > 0 ? latencySumMs / ok : 0;

  return (
    <div className="min-h-screen bg-[#FAF7F2] text-[#1C1917] flex flex-col font-sans">
      <header className="border-b border-[#E5DFD3] bg-white/95 backdrop-blur sticky top-0 z-30">
        <div className="max-w-4xl mx-auto px-4 sm:px-6 py-3.5 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="h-9 w-9 rounded-lg bg-[#E8F3F5] border border-[#B8DCE3] flex items-center justify-center text-[#0F5C6E]">
              <Cpu className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="font-semibold text-base tracking-tight text-[#1C1917]">
                  Cloud<span className="text-[#0F5C6E]">Balance</span>
                </span>
                <span className="text-[11px] font-medium px-2 py-0.5 rounded-md bg-[#F3EFE6] text-[#57534E] border border-[#E5DFD3]">
                  Client Load Generator
                </span>
              </div>
              <p className="text-xs text-[#78716C]">
                Public Browser Poisson Traffic Client
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 text-xs font-mono">
            <span className="px-2.5 py-1 rounded-md bg-[#F3EFE6] border border-[#E5DFD3] text-[#57534E]">
              ID: <strong className="text-[#1C1917]">{clientId}</strong>
            </span>
          </div>
        </div>
      </header>

      <main className="flex-1 max-w-4xl w-full mx-auto px-4 sm:px-6 py-8 space-y-6">
        {/* Foreground Warning Banner */}
        <div className="bg-[#FEF3C7] border border-[#FDE68A] text-[#92400E] rounded-xl px-4 py-3 text-sm flex items-center gap-2.5">
          <AlertTriangle className="w-4 h-4 shrink-0 text-[#B45309]" />
          <span>
            <strong>Keep this tab in the foreground</strong> while generating load —
            browsers throttle background timers.
          </span>
        </div>

        {/* Controller Unreachable Indicator */}
        {controllerUnreachable ? (
          <div
            role="alert"
            data-testid="client-controller-unreachable"
            className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#B91C1C] flex items-center gap-2.5"
          >
            <WifiOff className="w-4 h-4 shrink-0" />
            <span>
              <strong>Controller unreachable</strong> — unable to poll{" "}
              <code className="font-mono">/test/status</code>. Retrying automatically...
            </span>
          </div>
        ) : null}

        {/* Benchmark / Test Status Banner */}
        <section className="bg-white border border-[#E5DFD3] rounded-2xl p-4 shadow-sm flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 text-sm">
            <Activity className="w-4 h-4 text-[#0F5C6E]" />
            <span className="font-medium text-[#1C1917]">Cluster Test Status:</span>
            <span
              data-testid="client-test-state"
              className="px-2.5 py-0.5 rounded-md text-xs font-mono uppercase bg-[#F3EFE6] border border-[#E5DFD3] text-[#1C1917]"
            >
              {testStatus?.state ?? "unknown"}
            </span>
            <span className="text-xs text-[#57534E] font-mono">
              mode:{" "}
              <strong className="text-[#0F5C6E]" data-testid="client-test-mode">
                {testStatus?.mode ?? "—"}
              </strong>
            </span>
            {testStatus?.pair_id &&
            testStatus.pair_index != null &&
            testStatus.phase_index != null ? (
              <span
                data-testid="client-pair-badge"
                className="px-2 py-0.5 rounded-md text-xs font-mono bg-[#E8F3F5] border border-[#B8DCE3] text-[#0F5C6E]"
              >
                Pair {testStatus.pair_index + 1}/{testStatus.total_pairs ?? 1} · Phase{" "}
                {testStatus.phase_index + 1}/2
              </span>
            ) : null}
          </div>
          {testStatus?.test_id ? (
            <span className="text-xs font-mono text-[#78716C]">
              test_id: {testStatus.test_id}
            </span>
          ) : null}
        </section>

        {/* Controls Card */}
        <section className="bg-white border border-[#E5DFD3] rounded-2xl p-6 shadow-sm space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#EFEAE0] pb-4">
            <div>
              <h1 className="text-lg font-semibold text-[#1C1917]">
                Poisson Traffic Controls
              </h1>
              <p className="text-xs text-[#78716C]">
                {syncWithAdmin
                  ? "Sync mode: auto-starts at start_at using /test/status rate, heavy_ratio, duration, and seed."
                  : "Manual mode: exponential inter-arrival gaps around your selected mean request rate."}
              </p>
            </div>
            <div className="flex items-center gap-3">
              <button
                type="button"
                role="switch"
                aria-checked={syncWithAdmin}
                aria-label="Sync with admin test"
                data-testid="client-sync-toggle"
                onClick={handleToggleSync}
                className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-xl text-xs font-medium border transition-colors ${
                  syncWithAdmin
                    ? "bg-[#E8F3F5] border-[#0F5C6E] text-[#0F5C6E]"
                    : "bg-[#FAF7F2] border-[#D6CFC2] text-[#57534E] hover:bg-[#F3EFE6]"
                }`}
              >
                <Radio className="w-3.5 h-3.5" />
                <span>Sync with admin test: {syncWithAdmin ? "ON" : "OFF"}</span>
              </button>
              <span
                data-testid="client-stream-badge"
                className={`px-2.5 py-1 rounded-full text-xs font-medium border ${
                  running
                    ? "bg-[#DCFCE7] border-[#BBF7D0] text-[#15803D]"
                    : armedWait
                      ? "bg-[#FEF3C7] border-[#FDE68A] text-[#B45309]"
                      : "bg-[#F3EFE6] border-[#E5DFD3] text-[#57534E]"
                }`}
              >
                {running ? "Streaming" : armedWait ? "Armed" : "Stopped"}
              </span>
            </div>
          </div>

          {syncWithAdmin ? (
            <div
              data-testid="client-sync-params"
              className="rounded-xl border border-[#B8DCE3] bg-[#F3FAFB] p-3.5 text-xs font-mono text-[#0F5C6E] flex flex-wrap items-center justify-between gap-2"
            >
              <span>
                {testStatus?.load_source === "simulator" && testStatus.state !== "idle"
                  ? `Server-side simulator active (${testStatus.mode ?? testStatus.state}) — this browser client is paused.`
                  : syncedHasParams
                    ? `Synced test params: λ=${hasValidSyncedLambda ? rawSyncedLambda.toFixed(1) : "—"} req/s · heavy_ratio=${syncedHeavyRatio !== null ? syncedHeavyRatio.toFixed(2) : "—"} · duration=${Number.isFinite(Number(testStatus?.duration_s)) ? Number(testStatus?.duration_s) : "—"}s · seed=${testStatus?.seed ?? "—"}`
                    : testStatus?.state === "cooldown"
                      ? `Cooldown between paired phases (${Math.ceil(Number(testStatus.cooldown_remaining_s ?? 0))}s remaining)${testStatus.cooldown_reason ? ` — ${testStatus.cooldown_reason}` : ""}`
                      : "Waiting for admin test start (auto-arms & starts at start_at; catches up if opened mid-test)."}
              </span>
            </div>
          ) : null}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label
                htmlFor="client-rate-input"
                className="block text-xs font-medium uppercase tracking-wider text-[#57534E] mb-1.5"
              >
                {syncWithAdmin && syncedHasParams
                  ? "Tasks per second (synced from admin)"
                  : "Tasks per second (0.5 – 10)"}
              </label>
              <input
                id="client-rate-input"
                type="number"
                min={MIN_RATE}
                max={syncWithAdmin && syncedHasParams ? 100 : MAX_RATE}
                step={0.5}
                value={displayedRateInputValue}
                disabled={syncWithAdmin || running}
                onChange={(e) => {
                  setRateInput(e.target.value);
                  setValidationError(null);
                }}
                className="w-full rounded-xl border border-[#D6CFC2] bg-[#FAF7F2] px-3.5 py-2.5 text-sm font-mono text-[#1C1917] focus:outline-none focus:ring-2 focus:ring-[#0F5C6E] disabled:opacity-60 disabled:cursor-not-allowed"
              />
            </div>

            <div>
              <label
                htmlFor="client-task-type-select"
                className="block text-xs font-medium uppercase tracking-wider text-[#57534E] mb-1.5"
              >
                {syncWithAdmin && syncedHasParams ? "Task type (synced from admin)" : "Task type"}
              </label>
              <select
                id="client-task-type-select"
                value={displayedTaskTypeValue}
                disabled={syncWithAdmin || running}
                onChange={(e) =>
                  setTaskType(e.target.value === "heavy" ? "heavy" : "light")
                }
                className="w-full rounded-xl border border-[#D6CFC2] bg-[#FAF7F2] px-3.5 py-2.5 text-sm text-[#1C1917] focus:outline-none focus:ring-2 focus:ring-[#0F5C6E] disabled:opacity-60 disabled:cursor-not-allowed"
              >
                {isSyncedMixed && syncedHeavyRatio !== null ? (
                  <option value="mixed">
                    mixed ({Math.round(syncedHeavyRatio * 100)}% heavy /{" "}
                    {100 - Math.round(syncedHeavyRatio * 100)}% light)
                  </option>
                ) : null}
                <option value="light">light (CGPA calculation)</option>
                <option value="heavy">heavy (SHA-256 hash)</option>
              </select>
            </div>
          </div>

          {validationError ? (
            <div className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-2.5 text-sm text-[#B91C1C] flex items-center gap-2">
              <AlertCircle className="w-4 h-4 shrink-0" />
              <span>{validationError}</span>
            </div>
          ) : null}

          <div className="flex flex-wrap items-center gap-3 pt-1">
            <button
              type="button"
              onClick={handleStartManual}
              disabled={syncWithAdmin || running}
              className="inline-flex items-center gap-2 rounded-xl bg-[#0F5C6E] px-5 py-2.5 text-sm font-medium text-white shadow-sm hover:bg-[#0B4A59] disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              <Play className="w-4 h-4" />
              Start Poisson
            </button>
            <button
              type="button"
              onClick={() => stopLoop("Stopped manually.")}
              disabled={!running && !armedWait}
              className="inline-flex items-center gap-2 rounded-xl bg-[#B91C1C] px-5 py-2.5 text-sm font-medium text-white shadow-sm hover:bg-[#991B1B] disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              <Square className="w-4 h-4" />
              Stop
            </button>
          </div>
        </section>

        {/* Draining / Error Notices */}
        {drainNotice ? (
          <div
            role="status"
            className="rounded-xl border border-[#FDE68A] bg-[#FEF3C7] px-4 py-3 text-sm text-[#92400E] flex items-center gap-2"
          >
            <AlertCircle className="w-4 h-4 shrink-0 text-[#B45309]" />
            <span>{drainNotice}</span>
          </div>
        ) : null}

        {lastError ? (
          <div
            role="alert"
            className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#B91C1C] flex items-center gap-2"
          >
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{lastError}</span>
          </div>
        ) : null}

        {/* Live Telemetry Counters */}
        <section className="bg-white border border-[#E5DFD3] rounded-2xl p-6 shadow-sm space-y-4">
          <div className="flex items-center justify-between border-b border-[#EFEAE0] pb-3">
            <h2 className="text-sm font-semibold text-[#1C1917] flex items-center gap-2">
              <CheckCircle2 className="w-4 h-4 text-[#0F5C6E]" />
              Live Client Metrics
            </h2>
            <span className="text-xs font-mono text-[#78716C]">
              {syncWithAdmin
                ? testStatus === null
                  ? "Sync mode: awaiting /test/status"
                  : testStatus.load_source === "simulator" && testStatus.state !== "idle"
                    ? "Sync mode: paused (server-side simulator active)"
                    : testStatus.state === "cooldown"
                      ? "Sync mode: paused (cooldown)"
                      : syncedHasParams
                        ? `Synced: ${Number.isFinite(effectiveDisplayRate) ? effectiveDisplayRate.toFixed(1) : "—"} req/s · heavy_ratio=${syncedHeavyRatio !== null ? syncedHeavyRatio.toFixed(2) : "—"}`
                        : "Sync mode: idle — waiting for admin start"
                : `Declared: ${isRateValid ? parsedRate.toFixed(1) : "—"} req/s · Type: ${taskType}`}
            </span>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3 font-mono tabular-nums">
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">Sent</div>
              <div className="text-lg font-semibold text-[#1C1917]" data-testid="client-sent">
                {sent}
              </div>
            </div>
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">OK</div>
              <div className="text-lg font-semibold text-[#15803D]" data-testid="client-ok">
                {ok}
              </div>
            </div>
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">Failed</div>
              <div className="text-lg font-semibold text-[#B91C1C]" data-testid="client-failed">
                {failed}
              </div>
            </div>
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">Achieved Rate</div>
              <div
                className="text-lg font-semibold text-[#0F5C6E]"
                data-testid="client-achieved-rate"
              >
                {achievedRate.toFixed(2)} rps
              </div>
            </div>
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">Avg Latency</div>
              <div className="text-lg font-semibold text-[#1C1917]" data-testid="client-avg-ms">
                {ok > 0 ? `${avgLatencyMs.toFixed(1)} ms` : "—"}
              </div>
            </div>
            <div className="rounded-xl bg-[#FAF7F2] border border-[#E5DFD3] p-3">
              <div className="text-[11px] uppercase text-[#78716C]">Last Worker</div>
              <div
                className="text-sm font-semibold text-[#1C1917] truncate pt-1"
                data-testid="client-last-worker"
              >
                {lastWorker ?? "—"}
              </div>
            </div>
          </div>
        </section>
      </main>
    </div>
  );
};
