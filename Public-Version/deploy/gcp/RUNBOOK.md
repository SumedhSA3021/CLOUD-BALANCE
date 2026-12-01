# CloudBalance GCP Operations Runbook

> Step-by-step operational procedures for deploying `cb-deploy-v4.zip`, verifying services and telemetry, running unbiased ABBA benchmarks, downloading evidence CSVs/JSONs, and cleaning up temporary GCP networking resources.

---

## 1. Environment & Topology Reference

| Item | Value / Path |
|------|--------------|
| **GCP Project** | `project-c9b99b92-0b26-44df-a3b` |
| **GCP Zone** | `asia-south1-a` |
| **Instances** | `cb-controller`, `cb-worker-1`, `cb-worker-2`, `cb-worker-3` |
| **App Directory** | `~/cloudbalance` |
| **Env Files** | `/etc/cloudbalance/controller.env`, `/etc/cloudbalance/worker.env` |
| **Persistent Data Dir** | `/var/lib/cloudbalance/data/` (`test_summary.csv`, `test_log.csv`) |
| **Controller Systemd Unit** | `cloudbalance-controller.service` |
| **Worker Systemd Units** | `cloudbalance-worker-executor.service`, `cloudbalance-worker-agent.service` |
| **Reverse Proxy** | `nginx` (proxies `/`, `/client`, `/tasks`, `/test/`, `/admin/`, `/api/v1/`, `/ws` to `127.0.0.1:8000`) |

> [!CAUTION]
> Never store or echo raw `ADMIN_TOKEN` or `WORKER_SECRET` values in shell history, CI logs, or documentation. Read tokens directly from `/etc/cloudbalance/*.env` or untracked environment exports.

---

## 2. Pre-Deploy Parity Check & Backup Existing VM Data

Run locally before building/uploading any release bundle:

```bash
python scripts/check_tree_parity.py
python scripts/build_deploy_zip.py cb-deploy-v4.zip
```

Before extracting `cb-deploy-v4.zip` on `cb-controller`, back up existing CSVs and runtime env/code on all 4 VMs (preserving historical `test_summary.csv` and `test_log.csv`):

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"

# 1) Pull existing GCP CSV evidence locally before any deploy or reset
mkdir -p ./gcp-backup-csv
for f in test_summary.csv test_log.csv; do
  gcloud compute scp --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" \
    "cb-controller:/var/lib/cloudbalance/data/$f" "./gcp-backup-csv/$f"
done

# 2) Snapshot ~/cloudbalance and /var/lib/cloudbalance/data on controller & workers
for vm in cb-controller cb-worker-1 cb-worker-2 cb-worker-3; do
  gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" "$vm" --command='
    set -euo pipefail
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    mkdir -p ~/backups/"$ts"
    if [ -d ~/cloudbalance ]; then
      tar -czf ~/backups/"$ts"/app.tar.gz -C ~ cloudbalance
    fi
    if [ -d /var/lib/cloudbalance/data ]; then
      sudo tar -czf ~/backups/"$ts"/data.tar.gz -C /var/lib/cloudbalance data
    fi
    ls -lh ~/backups/"$ts"
  '
done
```

---

## 3. Upload & Unpack `cb-deploy-v4.zip`

Upload `cb-deploy-v4.zip` via IAP tunnel to all 4 VMs and extract cleanly into `~/cloudbalance` (without overwriting `/etc/cloudbalance/*.env` or `/var/lib/cloudbalance/data/`):

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"

for vm in cb-controller cb-worker-1 cb-worker-2 cb-worker-3; do
  gcloud compute scp --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" \
    cb-deploy-v4.zip "$vm:~/cb-deploy-v4.zip"

  gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" "$vm" --command='
    set -euo pipefail
    mkdir -p ~/cloudbalance
    rm -rf ~/cloudbalance/frontend/dist ~/cloudbalance/backend ~/cloudbalance/worker ~/cloudbalance/scripts ~/cloudbalance/deploy
    unzip -q -o ~/cb-deploy-v4.zip -d ~/cloudbalance
    rm -f ~/cb-deploy-v4.zip
  '
done
```

If Python dependencies changed, install cleanly inside the VM virtualenv before restarting services:

```bash
# On cb-controller:
~/cloudbalance/venv/bin/pip install -r ~/cloudbalance/backend/requirements.txt

# On cb-worker-1..3:
~/cloudbalance/venv/bin/pip install -r ~/cloudbalance/worker/requirements.txt
```

---

## 4. Service Restarts

Restart workers first so heartbeats resume promptly, then restart controller and reload Nginx:

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"

for vm in cb-worker-1 cb-worker-2 cb-worker-3; do
  gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" "$vm" --command='
    set -euo pipefail
    sudo systemctl restart cloudbalance-worker-executor.service
    sudo systemctl restart cloudbalance-worker-agent.service
    sudo systemctl --no-pager --full status cloudbalance-worker-executor.service cloudbalance-worker-agent.service | head -n 30
  '
done

gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  sudo systemctl restart redis-server
  sudo systemctl restart cloudbalance-controller.service
  sudo nginx -t && sudo systemctl reload nginx
  sudo systemctl --no-pager --full status cloudbalance-controller.service | head -n 20
'
```

---

## 5. Preflight & Live Smoke Verification

Run on `cb-controller` via IAP SSH:

```bash
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  cd ~/cloudbalance
  ~/cloudbalance/venv/bin/python scripts/preflight.py --env-file /etc/cloudbalance/controller.env
  curl -sf http://127.0.0.1:8000/ready
  echo ""
'
```

Confirm telemetry heartbeats carry live `active_task_count`, `queue_length`, `concurrency_limit`, and `queue_capacity`:

```bash
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  redis-cli KEYS "cluster:worker:*" | sort | while read -r k; do
    echo "=== $k ==="
    redis-cli GET "$k"
    echo ""
  done
'
```

Run the live smoke test (`scripts/smoke_test.py`) with controller secrets sourced from `/etc/cloudbalance/controller.env`:

```bash
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  cd ~/cloudbalance
  set -a
  source /etc/cloudbalance/controller.env
  set +a
  export CB_BASE_URL="http://127.0.0.1:8000"
  ~/cloudbalance/venv/bin/python scripts/smoke_test.py
'
```

---

## 6. Fair ABBA Benchmark Matrix Execution

`scripts/benchmark_matrix.py` reads the controller admin token **exclusively** from `ADMIN_TOKEN` or `CB_ADMIN_TOKEN` (never a CLI argument, never printed/logged).

Run from `cb-controller` so traffic uses identical loopback/VPC timing across ABBA blocks (`MILP -> RR -> RR -> MILP`):

```bash
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  cd ~/cloudbalance
  set -a
  source /etc/cloudbalance/controller.env
  set +a
  export ADMIN_TOKEN="${CB_ADMIN_TOKEN:-${ADMIN_TOKEN:-}}"
  export CB_BASE_URL="http://127.0.0.1:8000"
  OUT_DIR="/var/lib/cloudbalance/data/matrix_equal_$(date -u +%Y%m%dT%H%M%SZ)"

  ~/cloudbalance/venv/bin/python scripts/benchmark_matrix.py \
    --scenario equal_workers \
    --repeats 5 \
    --duration 30 \
    --lambda-rate 3.0 \
    --heavy-ratio 0.5 \
    --seed 42 \
    --cooldown 5 \
    --output-dir "$OUT_DIR"
'
```

Additional neutral matrix scenarios supported by `scripts/benchmark_matrix.py`:
- `equal_workers`
- `equal_near_saturation`
- `one_slow_worker`
- `two_vs_three_workers`
- `duration_30s_vs_120s`

For phone/browser sync tests via `/client` and `/ops`:
1. Open `http://<CONTROLLER_EXTERNAL_IP>/client` on each client device before clicking **Start** on `/ops`, verifying **Sync with admin test: ON** and confirming all expected `client_id`s appear under **Clients Ready** on `/ops`.
2. Set **Arming Delay (s)** (`3..30`s, e.g. `10`–`15`s for multi-device demos) so all browsers catch the `armed` window before `start_at`.

### 6.1 Worker Sampling, Summary Columns & Fixed Balance Verdict

- **Per-second worker sampler (`data/worker_samples.csv`)**: While a test is in `RUNNING`, the controller appends `(test_id, ts, worker_id, cpu_pct, mem_used_mb, queue_len, inflight)` every `1.0s` (downloadable via admin-only `GET /admin/stats/download?file=samples`). Because worker telemetry heartbeats update roughly every **1.5s**, real telemetry resolution in `worker_samples.csv` is **~1.5s**. Missing or legacy sample files are handled safely (`cpu_*` metrics default to `0.0`).
- **Appended summary columns (`data/test_summary.csv`)**: 12 columns are appended after `milp_fallback_count` without removing or reordering existing columns: `cpu_stddev_mean`, `cpu_peak_max`, `cpu_imbalance_mean`, `busy_time_cv`, `heavy_count_spread`, `task_count_spread`, `tasks_w1`, `tasks_w2`, `tasks_w3`, `heavy_w1`, `heavy_w2`, `heavy_w3`.
- **Per-pair validity gate (`scripts/benchmark_matrix.py`)**: Use `--tasks-per-client N` so each paired MILP and Round Robin run dispatches the exact same deterministic stream. A pair is **VALID** only when `planned_light`, `planned_heavy`, `sent_light`, `sent_heavy`, and `clients_seen` (> 0) match across both modes; invalid pairs are excluded from the balance verdict with reasons printed.
- **Fixed balance verdict rules**:
  - **7 primary balance fields (lower wins)**: `cpu_stddev_mean`, `cpu_peak_max`, `cpu_imbalance_mean`, `busy_time_cv`, `heavy_count_spread`, `task_count_spread`, `max_queue_ms`.
  - **Tie rule**: relative difference `< 2%` (`|MILP - RR| / max(|MILP|, |RR|) < 0.02`) or both values within `1e-6` is a `Tie`.
  - **Pair & stage verdict**: `'MILP better balanced'` if MILP wins at least `4/7` fields and loses fewer than it wins; `'RR better balanced'` symmetrically; else `'No clear difference'`. Across valid pairs, the runner prints mean + 95% Student-$t$ confidence intervals and per-field pair wins; fewer than `3` valid pairs outputs `'insufficient data'` with no verdict.
  - **Correlation note**: `cpu_stddev_mean` and `cpu_imbalance_mean` are strongly related, so the 7 fields are **not 7 independent signals**.
  - **Informational metrics**: `avg_ms`, `p50_ms`, `p95_ms`, `goodput_rps`, `throughput_rps`, `rejected_503_count`, `rejection_rate_pct`, `failed`, and `other_failed_rate_pct` remain in CSV, API, UI, and a separate printed table (`Speed and reliability (informational, not part of balance verdict)`) with the note: *MILP optimizes load balance, not latency.*

### 6.2 Paired Mode (`MILP vs RR`) via `/ops` and `/client`

- **Test-mode selector (`/ops`)**:
  - **`MILP and RR`** (default): runs a single scheduled test (`POST /admin/test/start`, `load_source="external"`) using real-time external `/client` browsers, writing blank `pair_id`, `pair_index`, `phase_order` columns in `test_summary.csv`.
  - **`MILP vs RR`** (paired): defaults to the controller's server-side fixed uniform workload (`load_source="simulator"`, 3 virtual clients `sim-1..sim-3`, default `30s` duration, `3.0 req/s/client`, `0.5` heavy ratio, `3` repeats (`1..10`), `20s` cooldown, `alternate` phase order (`milp_first`, `rr_first`, or `alternate`), and `10%` idle-CPU threshold) via `POST /admin/test/paired/start` — no `/client` browser tabs are required. `/ops` displays the expected total runtime and per-phase task count before starting, plus live `Pair X / N · Phase Y / 2` progress during execution.
- **Exact pair parity & external `/client` isolation**: At arm time the controller creates one `pair_id`, one base seed, and per-pair seeds (`base_seed + pair_index * 100`). Under `load_source="simulator"`, the built-in virtual clients (`sim-1..sim-3`) dispatch the exact same uniformly spaced task sequence, count, and intensity to both MILP and Round Robin phases of each pair. Open `/client` browser tabs pause automatically while `load_source="simulator"` is active (without disabling Sync), and external `POST /tasks` requests are rejected with HTTP `409` to guarantee exact pair parity. (If an explicit `load_source="external"` paired run is started via API, connected `/client` tabs fetch their deterministic per-pair schedule from `GET /test/plan?client_id=...`.)
- **Inter-phase reset & guarded cooldown**: Between phases, the controller enters `cooldown` (returning HTTP `409` on `POST /tasks` so phases never overlap), resets per-phase state (RR cursor, MILP solver/fallback counters and tie-breaker cursor, in-flight trackers and Redis `inflight:*` keys, live dispatch tracker, `client_stats`, cached worker state), and waits at least `C` seconds **and** until `queue_depth == 0`, `in_flight == 0`, and worker CPU <= idle threshold (bounded by a configurable cooldown timeout).
- **Appended paired CSV columns (`data/test_summary.csv`)**: 3 columns (`pair_id`, `pair_index`, `phase_order`) are appended at the end of `test_summary.csv` (40 columns total; empty string `""` for single-run rows).
- **Paired results & clean abort**: `GET /admin/test/paired/results` aggregates completed pairs using the same validity gate and 7-field balance verdict as `scripts/benchmark_matrix.py`. `POST /admin/test/stop` cleanly aborts an active paired run, marks any partial/incomplete pair invalid, and returns the cluster to `idle`.
- **UI comparison (`/ops` & `/benchmark`)**: `SummaryComparisonPanel` separates **Balance (verdict)** (`Metric | OR-Tools MILP | Round Robin | Better | Difference %`, per-pair `VALID`/`INVALID` badges, verdict badge, correlation note) from **Speed and reliability (informational, not part of balance verdict)**, and includes a `worker_samples.csv` download button.

---

## 7. `WORKER_CONCURRENCY_LIMIT=1` Slow-Worker Toggle & Restore

Before running `--scenario one_slow_worker`, throttle `cb-worker-1` only (never `WORKER_TIME_SCALE`), verify its updated heartbeat, run the matrix, and restore immediately afterward:

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"

# 1) Set WORKER_CONCURRENCY_LIMIT=1 on cb-worker-1 (back up env first)
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-worker-1 --command='
  set -euo pipefail
  sudo cp /etc/cloudbalance/worker.env /etc/cloudbalance/worker.env.bak
  if sudo grep -q "^WORKER_CONCURRENCY_LIMIT=" /etc/cloudbalance/worker.env; then
    sudo sed -i "s/^WORKER_CONCURRENCY_LIMIT=.*/WORKER_CONCURRENCY_LIMIT=1/" /etc/cloudbalance/worker.env
  else
    echo "WORKER_CONCURRENCY_LIMIT=1" | sudo tee -a /etc/cloudbalance/worker.env >/dev/null
  fi
  sudo systemctl restart cloudbalance-worker-executor.service cloudbalance-worker-agent.service
  curl -sf http://127.0.0.1:8001/status
  echo ""
'

# 2) Run one_slow_worker matrix on cb-controller
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  set -euo pipefail
  cd ~/cloudbalance
  set -a
  source /etc/cloudbalance/controller.env
  set +a
  export ADMIN_TOKEN="${CB_ADMIN_TOKEN:-${ADMIN_TOKEN:-}}"
  export CB_BASE_URL="http://127.0.0.1:8000"
  ~/cloudbalance/venv/bin/python scripts/benchmark_matrix.py \
    --scenario one_slow_worker \
    --repeats 5 \
    --yes \
    --output-dir "/var/lib/cloudbalance/data/matrix_slow_$(date -u +%Y%m%dT%H%M%SZ)"
'

# 3) Restore cb-worker-1 original /etc/cloudbalance/worker.env
gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-worker-1 --command='
  set -euo pipefail
  sudo mv /etc/cloudbalance/worker.env.bak /etc/cloudbalance/worker.env
  sudo chmod 600 /etc/cloudbalance/worker.env
  sudo systemctl restart cloudbalance-worker-executor.service cloudbalance-worker-agent.service
  curl -sf http://127.0.0.1:8001/status
  echo ""
'
```

---

## 8. Download Raw Results to Workstation

Always download `/var/lib/cloudbalance/data/test_summary.csv`, `test_log.csv`, and all `matrix_*` JSON/CSV outputs after benchmarks finish:

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"
LOCAL_OUT="./gcp-results/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$LOCAL_OUT"

gcloud compute scp --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" --recurse \
  "cb-controller:/var/lib/cloudbalance/data/*" "$LOCAL_OUT/"

ls -lh "$LOCAL_OUT"
```

---

## 9. Boot Auto-Start Verification

Verify that all runtime services start automatically on VM boot (`enabled`):

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
ZONE="asia-south1-a"

gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" cb-controller --command='
  sudo systemctl enable redis-server cloudbalance-controller.service nginx
  systemctl is-enabled redis-server cloudbalance-controller.service nginx
'

for vm in cb-worker-1 cb-worker-2 cb-worker-3; do
  gcloud compute ssh --tunnel-through-iap --project="$PROJECT" --zone="$ZONE" "$vm" --command='
    sudo systemctl enable cloudbalance-worker-executor.service cloudbalance-worker-agent.service
    systemctl is-enabled cloudbalance-worker-executor.service cloudbalance-worker-agent.service
  '
done
```

---

## 10. Post-Experiment Networking & Firewall Cleanup (Cost / Exposure Control)

Once benchmarking and external browser testing are complete, inspect and tear down temporary NAT/router and permissive firewall rules (`cb-nat`, `cb-router`, `cb-allow-8000`, `cb-allow-iap-ssh`), plus stop idle VMs:

```bash
PROJECT="project-c9b99b92-0b26-44df-a3b"
REGION="asia-south1"
ZONE="asia-south1-a"

# 1) Remove temporary Cloud NAT & Router (stops NAT gateway charges)
gcloud compute routers nats delete cb-nat \
  --router=cb-router --region="$REGION" --project="$PROJECT" --quiet

gcloud compute routers delete cb-router \
  --region="$REGION" --project="$PROJECT" --quiet

# 2) Remove temporary firewall rules
gcloud compute firewall-rules delete cb-allow-8000 cb-allow-iap-ssh \
  --project="$PROJECT" --quiet

# 3) Stop instances when idle (or delete once results are archived)
gcloud compute instances stop cb-controller cb-worker-1 cb-worker-2 cb-worker-3 \
  --zone="$ZONE" --project="$PROJECT"

# 4) Verify remaining resources
gcloud compute routers list --project="$PROJECT"
gcloud compute firewall-rules list --project="$PROJECT" --filter="name~'^cb-'"
gcloud compute instances list --project="$PROJECT"
```

---

## 11. Fresh Provisioning, Security Guardrails & Worker Failover Reference

### Provisioning from Scratch (`infra/gcp/provision.sh`)
For a brand-new GCP environment (`1` Controller VM `e2-standard-2` behind Nginx + `3` private `--no-address` Worker VMs `e2-medium` behind Cloud NAT):
1. Export `GCP_PROJECT_ID`, `SUBNET_CIDR`, `ADMIN_SSH_CIDR` (operator `/32`, never `0.0.0.0/0`), and fresh `>= 32`-char `ADMIN_TOKEN` and `WORKER_SECRET`.
2. Run `bash infra/gcp/provision.sh` (installs Nginx from `deploy/nginx/nginx.conf` and systemd units from `deploy/systemd/`).
3. Verify each worker over VPC internal IPs via `curl -sf http://<WORKER_INTERNAL_IP>:8001/health` (workers expose `/health`, `/status`, and `/metrics`), then run `scripts/preflight.py` and `scripts/smoke_test.py` before sharing `/client`.
4. Tear down freshly provisioned resources with `bash infra/gcp/teardown.sh` immediately after review to stop billing.

### Sharing `/client` Safely & Keeping `/ops` Private
- **Plain-HTTP Token Warning:** Plain HTTP (`:80`) sends `Authorization: Bearer <ADMIN_TOKEN>` and `/ws?token=...` unencrypted. Before signing into `/ops` or `/benchmark` on untrusted networks, terminate TLS (HTTPS / Cloudflare Tunnel) and/or uncomment `# allow <ALLOWED_ADMIN_CIDR>;` / `# deny all;` in `deploy/nginx/nginx.conf` on `/ops`, `/benchmark`, `/admin/`, `/api/v1/control`, `/api/v1/telemetry`, and `/api/v1/benchmark`.
- **Keep public routes open:** `/`, `/client`, `POST /tasks`, `GET /test/status`, `GET /test/plan`, `GET /healthz`.

### Worker-Down Failover & Automatic Re-Admission
- **Controller independence:** `cloudbalance-controller.service` runs with `CB_SEED_DEMO_WORKERS="false"` and no systemd dependency on workers.
- **OR-Tools MILP:** Missing heartbeats expire after `CB_WORKER_TTL_SECONDS` (`10s`) or are evicted immediately on HTTP `ConnectError`/`NetworkError`, routing strictly to live workers.
- **Round Robin:** Only HTTP connection/network errors trigger eviction and a single cyclic failover (`failover=true` in `test_log.csv`). Worker HTTP `503` (bounded queue full) or `504` timeouts do not evict workers.
- **Recovery:** Restarting `cloudbalance-worker-executor` + `cloudbalance-worker-agent` automatically re-admits the worker on its next `1.5s` heartbeat without restarting the Controller.
