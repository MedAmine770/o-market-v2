# Design: O-Market v2

Status: **The MVP is built. This document describes the full design, and §14 lists what
the MVP built and what it deferred. Where they differ, §14 is what runs today.** Guiding
priorities: maturity and simplicity.

O-Market is a website where people rent out idle computers or rent compute to run jobs,
without touching Docker, Prometheus or Grafana beyond one install command. The engine
underneath is [orchestration-platform](https://github.com/MedAmine770/orchestration-platform)
(pinned at `d7f0693` for this review). This repo holds the product around it: website,
backend, ledger and host agent.

## 1. Goals and non-goals

**Goals (v1)**

- Accounts, with one person able to be both renter and host.
- Credits, not money. Every movement is atomic and audited, no balance can go negative,
  and no credits can appear from nothing.
- Job submission (image + command, or a Python script), live status and logs, cancel,
  and download of output and logs.
- Per-host tokens, so one host can be revoked without affecting the others.
- Jobs run with no network, CPU, memory, process and time limits, and output caps.
- `docker compose up` runs the whole stack. A demo fits in under 2 minutes.

**Non-goals (future work)**

- Real payments and payouts (for example Stripe Connect).
- Native installers for macOS and Windows.
- VM-level isolation (gVisor, Firecracker). See §8: containers alone are **not** strong
  isolation for strangers' code.
- Multi-region deployment and coordinator high availability.
- GPU and MPS jobs (§8.4).
- Host-set prices, reputation, or verifying results.

## 2. What we learned from reading the two projects

### 2.1 Reuse from the orchestrator, unchanged

| Capability | Why it matters here |
|---|---|
| Capability-aware placement, `QUEUED` vs `UNSCHEDULABLE` | The site can say "no host is online" instead of hanging |
| Attempt fencing, checked against the sender's node (`Jobs::fence`) | A host can't complete another host's job, provided its node id is bound to its token (O2) |
| Write-ahead SQLite and crash recovery | A coordinator restart does not lose paid-for jobs |
| Idempotent submit | Makes "backend crashed mid-submit" safe to retry |
| Worker reconnect and result replay | Home connections drop often |
| Injectable `Runtime` in the agent (`agent.run(config, runtime=...)`) | The marketplace runtime can live in this repo instead of in the engine |
| `/metrics` and the Grafana dashboard | Becomes the operator's internal dashboard as is |

### 2.2 Gaps that matter once hosts are strangers

Each of these was checked in the code or by running it (§2.5).

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| G1 | REST and the worker WebSocket share one port, and REST has no auth | `net/server.cpp`, DESIGN §3 | Hosts must reach `/v1/workers`, but exposing that port also exposes job submission and cancel |
| G2 | One shared `CLUSTER_TOKEN`, and the worker picks its own `node_id` | `worker_session.cpp`, `server.cpp` | No revocation. Any host could claim another's id and evict it (close 4000) |
| G3 | The Docker runtime sets no limits and leaves the default network on | `runtimes.py` `containers.run(image, command, detach=True, ...)` | Job safety does not exist yet |
| G4 | Job output is discarded except `tail=5` lines in the worker's log | `runtimes.py` | No output or log delivery exists. Frames are capped at 64 KiB, so they can't go over the WebSocket |
| G5 | With no profile, an agent in the worker image falls back to the `process` runtime | The image has no `docker` CLI, and `_runtimes()` checks `shutil.which("docker")` | **Dangerous.** A one-line install with no profile would run a stranger's command directly inside a container holding the Docker socket, which is root on the host |
| G6 | No way to pause a node | No drain concept in `registry` or `api` | "Pause sharing" can't be built. Rejecting doesn't work, because a reject bans that node from that job forever |
| G7 | `run_ms` is parsed and then dropped, and REST exposes no timestamps | `protocol.cpp`, `api.cpp` `job_json` | Nothing to bill from |
| G8 | Real GPUs don't work end to end | Detection needs `torch`, which isn't in the image. The runtime never passes `--gpus` | CUDA is simulated today, and MPS requires the `process` runtime. So v1 is CPU only (D10) |
| G9 | `Runtime.run` receives the job id but not the attempt | `agent.py` `_run_job` | Output uploads can't be fenced without it |

### 2.3 The published numbers need their conditions attached

The summary "dispatch p99 under 5 ms, reassignment about 100 ms" is true only in part:

- **Dispatch p99 is 4.28 ms idle but 14.6 ms under the burst** (n=100).
- **The 108 ms reassignment is for a crash, and most of it is the `docker kill` command
  itself.** A hung worker takes 4–5 s to detect.
- Everything is on one host over loopback, so no network latency is included.

Any resume line or README here should keep those conditions.

### 2.4 Lessons from the MVP

Read for the product idea and lessons only. No code is copied. These were confirmed by
reading the code, not by running it.

| MVP behaviour | Where | v2 response |
|---|---|---|
| `worker_id UUID` column, but the worker defaults to `"worker-local-1"`, so a claim would fail | `migrate.js`, `worker.py`, `claimNextJob` | Typed ids, and the host identity comes from the token, never from the request body |
| Debit and credit are two separate statements, and `GREATEST(0, credits + $1)` clamps the debit while the credit pays in full: **credits from nothing** | `store.js` `adjustCredits`, `workerRoutes.js` | One transaction, double entry, database constraints (§6) |
| Result handling reads, checks, then writes, so two results can race | `completeJob` | The coordinator's one terminal transition, plus a unique settlement key |
| AST blocklist as a sandbox | `worker.py` | Containers, with their limits stated plainly (§8) |
| One shared `WORKER_SECRET`, with `workerId` and `machineId` taken from the body | `workerRoutes.js` | Per-host tokens stored as hashes |
| Flat cost of `ceil(pricePerHour)` however long the job ran | `workerRoutes.js` | Metered billing with a hold up front (§6.3) |
| JWT with no revocation | `middleware/auth.js` | Server-side sessions (D4) |

**Worth keeping:** the product shape (renter and host views, machine list, earnings page)
and a per-user cap on active jobs.

### 2.5 Container tests behind this design

Run once with throwaway containers on Docker Desktop 29.6.1 on an M4 Pro. These informed
the design and are not published results. They become repo tests in milestones 4 and 6.

| Test | Result | Design consequence |
|---|---|---|
| `--network none`: copy input in, run, copy `/output` out after the container stopped | Works, exit 0, file retrieved | No bind mounts needed, which avoids the sibling-container host-path problem |
| Same, with `--read-only` root filesystem | Copy-in refused: "rootfs is marked read-only" | Can't combine a read-only root with copy-in |
| `--network none`, `wget` | "Network unreachable" | Works as expected |
| `--memory 64m`, allocate 512 MB | Exit 137 | Report as out of memory |
| `--pids-limit 16`, fork 40 | "can't fork" | Works as expected |
| `--ulimit fsize=1048576`, write 5 MB | Stopped at exactly 1 MiB | Caps one file only: five 1 MB files still used 6 MB |
| **`--storage-opt size=10m`, write 50 MB** | **Accepted with no error, then wrote 51 MB** | **Not a usable disk limit here** (§8.2) |
| `--tmpfs /output:size=10m`, write 50 MB | Stopped at 10 MB | Enforces the cap, but tmpfs doesn't outlive the container, so it can't hold output for copy-out |

## 3. Architecture

```mermaid
flowchart LR
    renter([Renter browser]) --> proxy
    host_user([Host browser]) --> proxy

    subgraph HOST[A host's machine]
        agent[O-Market agent<br/>orch-worker + marketplace runtime]
        dockerd[[Docker engine]]
        job[Job container<br/>no network, limits]
        agent --> dockerd --> job
    end

    subgraph PUB[Reachable from outside]
        proxy[Caddy<br/>website + routing]
    end

    subgraph PRIV[Private network]
        api[Backend API]
        pg[(Postgres<br/>users, ledger, jobs)]
        blobs[(Output volume)]
        coord[Coordinator]
        prom[Prometheus] --> graf[Grafana]
    end

    proxy -->|/api, /agent| api
    proxy -->|/v1/workers only| coord
    api --> pg
    api --> blobs
    api -->|REST on admin port| coord
    prom -->|/metrics on admin port| coord

    agent -->|WebSocket: control plane| proxy
    agent -->|HTTPS: logs, output, input| proxy
```

**Control plane and data plane are separate.** Scheduling messages stay on the
coordinator's WebSocket. Logs and output go from the agent to the backend over HTTP, so
the C++ coordinator never handles user data and keeps its 64 KiB frame cap.

**Who owns what:**

- The **coordinator** owns execution: where a job runs and which attempt counts.
- The **backend** owns everything about people and money: users, credits, job ownership,
  permissions and output.
- The backend's job state is a mirror of the coordinator's, so it can always be rebuilt
  by asking again (§5.2).

**What "private" means here.** A host outside the network has to reach something. Under
D7's recommendation, that is a proxy route to `/v1/workers` and nothing else. REST and
`/metrics` move to a port that is never published. So the WebSocket endpoint of the
coordinator *is* reachable, on purpose, with per-host auth. This is the one place the
design departs from "never exposed", and D7 records why.

## 4. Components

| Component | Job | Where the code lives |
|---|---|---|
| `web/` | React app, built and served as static files by Caddy, which is compiled here with current Go and libraries | This repo |
| `backend/` | Accounts, ledger, job ownership, agent endpoints, coordinator client, reconciler | This repo |
| `agent/` | Thin package: `MarketplaceDockerRuntime` plus a CLI around `orch_worker.agent.run` | This repo; depends on a pinned `orch-worker` |
| coordinator, `orch-worker` | The engine | orchestration-platform |
| Postgres, Prometheus, Grafana | Storage, internal dashboard | Stock images; Postgres and Grafana with Alpine's later security updates (`deploy/`) |

Generic scheduling features go in the engine. Anything that knows about credits, uploads
or marketplace policy stays here.

### 4.1 Changes the orchestrator needs

Each is its own small commit with tests, in that repo, keeping its CI green. Its
standalone demo with a shared token must keep working. Its README and any resume claims
must stay accurate after each change, and any change that could affect its benchmark
numbers means re-running the bench and updating the README from the new results.

| # | Change | Fixes | Size |
|---|---|---|---|
| O1 | Optional `--admin-port`: REST and `/metrics` on one listener, the worker WebSocket on another | G1 | Small |
| O2 | Per-node tokens: admin API to set and delete a token's SHA-256 per node, persisted in SQLite. `hello` must match that node's token. Deleting closes the live session with 1008, and its jobs requeue | G2 | Medium, the largest |
| O3 | `POST /v1/nodes/{id}/drain`: no new placements, running jobs finish, persisted. A draining node doesn't count as eligible | G6 | Small to medium |
| O4 | REST exposes per-attempt `started_at_ms` and `ended_at_ms` from the coordinator's own clock. Optional client-supplied `job_id` on submit, so both systems share one id | G7 | Small |
| O5 | Pass `attempt` to `Runtime.run`. Make the agent refuse to start rather than fall back to `process` unless that is explicitly requested | G9, G5 | Small |

O1 and O5 landed in milestone 2. O2 and O3 land in milestone 3, and O4 in milestone 4.

Per-job limits deliberately do **not** go through the coordinator. The agent fetches them
from the backend, and enforces its own hard ceilings either way. That leaves the wire
protocol and `JobSpec` unchanged.

## 5. Job lifecycle across both systems

### 5.1 Happy path

```mermaid
sequenceDiagram
    actor R as Renter
    participant B as Backend + Postgres
    participant C as Coordinator
    participant A as Host agent

    R->>B: POST /api/jobs
    Note over B: One transaction:<br/>insert job (pending_submit) + hold credits
    B-->>R: 201
    B->>C: POST /v1/jobs (job_id = ours)
    C->>A: assign (job, attempt n)
    A->>C: ack
    A->>B: GET manifest (host token, job, n)
    Note over B: Checks with the coordinator:<br/>is this host on attempt n?
    A->>C: started
    loop every 2 s while running
        A->>B: POST logs (offset)
    end
    A->>B: PUT output and final logs, sealed for (job, n)
    A->>C: finished
    B->>C: reconciler: GET /v1/jobs/{id}
    Note over B: One transaction:<br/>mark terminal + settle credits
    R->>B: GET output (owner only)
```

The upload happens **before** `finished`, so a job that reports done already has its
output stored.

### 5.2 Reconciler and crash safety

A single loop in the backend handles every job that isn't terminal:

- `pending_submit`: POST to the coordinator. Retrying is safe because the job id is the
  idempotency key.
- Anything active: `GET /v1/jobs/{id}` and copy the state.
- Terminal: settle in one transaction, using a unique key, so it happens exactly once.
- **The coordinator returns 404 for a job it had accepted** (its disk was lost): after a
  grace period, mark `lost` and refund.
- **Waiting too long** (`queued` or `unschedulable` past a limit, default 15 min):
  cancel and refund.
- **One job fails** for a reason of its own: it is retried after 1 s, then 2 s, and so on
  up to 5 min, while every other job carries on. An unreachable coordinator isn't the
  job's fault and doesn't count.
- **Credits never stay in escrow for good.** After an hour of failures in a row, or 24 h
  after submission whatever the reason, the job is marked `lost` and refunded in full,
  using only our own database. The settlement key is the same one, so credits still move
  once. A host that did the work then goes unpaid, which is preferred to guessing.
- **Nothing is accepted after settlement**: logs, output and seals take the job's row lock
  and are refused once it is settled.

| Crash point | What happens on restart |
|---|---|
| Before the job commits | The renter sees an error. No job and no hold exist |
| After commit, before the coordinator has it | The reconciler submits it |
| After the coordinator has it, before we recorded that | Resubmitting returns the same job |
| After the job ended, before settlement | The reconciler settles it |
| During settlement | The transaction rolls back, and the reconciler tries again |

This is a small saga with the reconciler as its recovery. A dropped event can't cause
lasting damage because no events are relied on: each pass asks for current state.

### 5.3 States and who pays

The accepted attempt is the one the coordinator recorded as final. Output belonging to
any other attempt is never served or paid for.

| Coordinator outcome | Renter sees | Renter pays | Host earns |
|---|---|---|---|
| `SUCCEEDED`, output sealed | Succeeded | Metered | Same amount |
| `FAILED`, exit ≠ 0 or time limit, logs sealed | Failed | Metered (the compute was used) | Same amount |
| `FAILED`, no result by the run deadline (`max_runtime_s` + 120 s), sealed or not | Failed: "didn't finish in time" | Nothing | Nothing |
| `FAILED`, image not found or never started | Failed | Nothing | Nothing |
| Any end state with **no sealed logs from that attempt** | Failed: "no output received" | Nothing | Nothing |
| `CANCELLED` before `started` | Cancelled | Nothing | Nothing |
| `CANCELLED` while running | Cancelled | Metered to the cancel | Same amount |
| `LOST` (retries exhausted) | Lost | Nothing | Nothing |

**Metered** means rate × seconds between `started` and the end, as measured by the
coordinator, rounded up, at least 1 credit, never more than the hold.

**Rule: no sealed logs, no payout.** A host that reports success without delivering
anything earns nothing. A host whose attempt died earlier and was retried elsewhere also
earns nothing for that attempt. That is harsh on the host, and accepted for v1. The one
exception is `CANCELLED` while running: the agent stops without uploading, so that row is
paid from the coordinator's timing alone.

## 6. Credit ledger

### 6.1 Schema

```sql
accounts(id, kind, user_id, balance BIGINT,
         CHECK (kind = 'mint' OR balance >= 0))     -- user | escrow | mint
ledger_txns(id, kind, job_id, idempotency_key UNIQUE NOT NULL, created_at)
ledger_entries(txn_id, account_id, amount BIGINT CHECK (amount <> 0))
```

Credits are whole numbers. There are no floats anywhere.

### 6.2 Rules, enforced by the database and not only by the code

| Rule | Enforced by |
|---|---|
| Every transaction sums to zero | Deferred constraint trigger, checked at commit |
| No user balance goes negative | `CHECK`, so a code bug fails instead of overdrawing |
| History can't be edited | Trigger rejects `UPDATE` and `DELETE` on entries and transactions |
| Each movement happens once | `UNIQUE (idempotency_key)`, for example `job:<id>:settle` |
| Balances match history | One posting function updates both. A checker verifies `balance = SUM(entries)` |
| Credits only enter through `mint` | Only `mint` may go negative, so the total across all accounts is always 0 |

### 6.3 Movements

| Event | Entries |
|---|---|
| Signup grant | `mint` → user |
| Job submitted | renter → `escrow`, rate × `max_runtime_s` (rejected if the balance is too low) |
| Job settled | `escrow` → host (the cost), `escrow` → renter (the rest), in one transaction |

**Rate card:** small CPU job 1 credit/s (1 CPU, 1 GiB), large CPU job 4 credits/s (4 CPUs,
8 GiB). The signup grant is 10,000 credits. Hosts earn the full amount, with no platform
fee in v1.

Invariants that tests assert, including under concurrent submissions: the sum of all
balances is 0, and `escrow` equals the sum of holds on open jobs.

Renting your own machine moves credits from an account back to itself, so it gains
nothing and needs no special case. Colluding accounts could farm signup grants: harmless
with play credits, and listed as a limit.

## 7. Host experience

1. The host signs up and clicks **Add machine**. The token is shown once and only its
   hash is stored.
2. The host copies one command, which asks for the token. The token is never part of a
   command, so it isn't in the shell's history, `ps` or `docker inspect`:

   ```sh
   docker run --rm -it -v omarket-host:/run/omarket \
     ghcr.io/medamine770/omarket-agent:<version> --save-token /run/omarket/token &&
   docker run -d --name omarket-host \
     -v /var/run/docker.sock:/var/run/docker.sock -v omarket-host:/run/omarket:ro \
     ghcr.io/medamine770/omarket-agent:<version> \
     --token-file /run/omarket/token --server <url>
   ```

3. The agent connects out, so no ports need opening. The site shows the machine online.
4. **Pause** drains: running jobs finish, no new ones arrive. **Revoke** deletes the
   token, closes the connection at once, and requeues its jobs.

The install page says plainly what the socket mount means (§8.1).

**Open detail for milestone 3:** the engine uses `restart: "no"` because Docker can't
filter restarts by exit code, so an agent wouldn't return after a reboot. Reverting to
`unless-stopped` needs the agent to idle, not exit, after a revocation.

## 8. Security model and its limits

### 8.1 Who is protected from whom

| Threat | Protection | What remains |
|---|---|---|
| Renter's job attacks the host | Agent-enforced policy: no network, all capabilities dropped, `no-new-privileges`, non-root, CPU, memory, process and time limits, no host mounts, never privileged | **A kernel or container-runtime exploit escapes. Containers are not strong isolation for strangers' code, and hosts must be told so** |
| Host reads or alters a renter's job | **None.** A host is root on its own machine | **Hosts can read job code and data, and can forge output. Renters must not submit secrets, and results aren't verified** |
| Host lies about its CPUs or memory | Rates are fixed per job size, and cgroup limits apply either way | An overloaded or slow host is still paid for its run time |
| Host inflates its earnings | Metered by the coordinator, capped by the hold | Sending `started` early, up to the hold |
| Renter reads another renter's job | Ownership check on every query. A non-owner gets 404, not 403 | |
| Host touches another host's job | Token → node binding (O2), `Jobs::fence`, manifest check | |
| Internet reaches the coordinator | Only `/v1/workers` is routed, and it needs a token first | The C++ pre-auth surface: frame parsing up to 64 KiB and the hello timeout. No per-IP connection limit yet |
| Stolen host token | Revoke, per host | Plain `ws://` and `http://` locally, so TLS is required for any real deployment |
| Browser session attacks | HttpOnly `SameSite=Lax` cookies, same origin, login rate limit, Argon2id. A Content-Security-Policy that runs only the site's own script files, and no framing | |
| Malicious logs or output | Logs rendered as text. Downloads sent as attachments with `nosniff`. Archives never unpacked on the server | |

**The agent itself is root-equivalent on the host.** It needs the Docker socket to start
containers. Limits are set in the agent's own code, so even a compromised backend can't
ask it to turn the network on.

### 8.2 Resource limits

| Resource | Limit | Enforced by | Honest status |
|---|---|---|---|
| Network | None | `--network none` | Tested (§2.5) |
| CPU, memory, processes | By size tier | cgroups | Tested for memory and processes |
| Time | `max_runtime_s` | Agent | Exists in the engine |
| Logs | 10 MiB | Agent cap, Docker `max-size` | Docker's cap tested |
| Output | 100 MiB | Agent stops reading the archive at the cap, backend checks again | To build |
| **Disk during the run** | Best effort only | `fsize` per file, plus a watchdog that kills over the limit | **Can't be strictly enforced on this setup (§2.5).** A job can fill the disk between checks. The watchdog is untested |
| Request bodies | 128 KiB on `/api`; for agents 1 MiB of logs, 101 MiB of output, 16 KiB otherwise | Caddy, before the backend reads them | Tested at the limits |

Image pulls are also a disk and bandwidth cost to the host (D9).

Our own services are limited too (`compose.yaml`): each has a memory and process limit, no
capabilities, a read-only filesystem and no way to gain privileges, and only the agents
run as root. A service that crashes is started again; a demo host isn't, because its exit
codes mean that retrying is pointless. The backend hashes at most four passwords at a time,
since each hash takes 64 MiB.

### 8.3 Not defended in v1

Container escapes; hosts reading job contents; forged results; side channels between
jobs on one host; Docker image supply-chain attacks; volumetric denial of service.

### 8.4 Why no GPU or MPS in v1

**CUDA:** the project has no NVIDIA machine to test on, and v1 ships no untested code
paths. Real support needs detection without `torch` and `--gpus` in the runtime (G8).
This is future work, and the engine's simulated CUDA node isn't used here.

**MPS:** Docker on macOS can't expose MPS, so MPS needs the `process` runtime, and that
means a stranger's code running directly on the host. The marketplace never uses it. Mac
hosts contribute CPU only.

## 9. Testing

| Level | What |
|---|---|
| Ledger | Property-style random operations, and concurrent submissions against real Postgres, never mocks |
| API | Permissions matrix: every endpoint as owner, non-owner, logged out, and revoked host |
| Reconciler | Crash at each point in §5.2, plus the settlement table in §5.3 |
| Agent | Runtime against real Docker: network off, limits, caps, copy-in and copy-out |
| End to end | Compose stack: submit, run, download, kill a worker mid-job, revoke a host |
| Browser | A few Playwright flows, which also generate the demo GIF |

**Mutation checks** only on: the ledger, job ownership and permissions, and token
revocation.

## 10. Observability

Customers never see Prometheus or Grafana, and neither is routed through the proxy. The
engine's dashboard carries over. The backend adds a few metrics: held credits, settlement
count by outcome, reconciler lag, and upload failures. The ledger checker runs as a
scheduled check and exposes its result.

## 11. Known limits to state in the README

- Containers are not strong isolation (§8.1), and hosts can read and forge (§8.1).
- Disk use isn't strictly capped (§8.2).
- One backend, one coordinator, one Postgres, one volume: no high availability.
- CPU jobs only (D10).
- Measured on one machine (§2.3). A LAN run from a second machine is added if one is available, and the README says which.
- The coordinator keeps every job in memory and has no retention yet, which is fine at
  demo scale and not beyond it.
- Up to about 1 s of status lag, because the reconciler polls.
- Credits have no monetary value.

## 12. Decision log

| ID | Decision | Why |
|---|---|---|
| D1 | Backend: Python, FastAPI, plain SQL with psycopg 3 | Matches the agent and tests, and keeps the ledger SQL visible. Go would be a fourth language to defend |
| D2 | Frontend: React, Vite, TypeScript, built to static files | Familiar from the MVP. Next.js adds a server that isn't needed |
| D3 | PostgreSQL | Row locks and deferred constraints enforce the ledger rules in the database |
| D4 | Server-side sessions in an HttpOnly cookie, Argon2id | Instantly revocable, and scripts can't read the cookie. JWTs are hard to revoke |
| D5 | Output and logs on a disk volume behind a small interface, metadata in Postgres | Simple, and streams large files. MinIO is one more service; `bytea` bloats the database |
| D6 | Backend ↔ orchestrator: REST with a polling reconciler | Recovers from a crash on either side with no new engine feature, for about 1 s of status lag |
| D7 | Coordinator holds per-node token hashes; the proxy exposes only `/v1/workers` | REST stays private, and a backend restart doesn't disturb running jobs, unlike a WebSocket gateway in the backend. Accepted cost: the C++ WebSocket endpoint is reachable, token required. A VPN would break the one-line install |
| D8 | Fixed rate card, metered per second, hold then settle (§6.3) | Fair to both sides and simple. Host-set prices need matching logic that's out of scope |
| D9 | Operator allowlist of images | Limits disk and bandwidth abuse on hosts. Renters can't use any image they like |
| D10 | **CPU only in v1**, GPU is future work | No NVIDIA machine to test on, and no untested code paths ship |
| D11 | Published GHCR images pinned by digest | Fast first `compose up`, and the host one-liner needs a published image anyway. Adds a release workflow to the orchestrator |
| D12 | Local only for v1, plus a LAN test from a second machine if available | A public site means real strangers' code and needs TLS |
| D13 | Job safety limits move from milestone 6 to milestone 4 | No version ever runs a job without them |
| D14 | **Basic MVP first:** O2–O4 deferred, one flat price (§14) | Get a working product in front of people, then harden it |
| D15 | Bill from the backend's own clock until O4 exists | A host can't inflate it by reporting a false duration, and it needs no engine change. It is less exact (§14) |
| D16 | Worker backoff capped below the recovery window (O6) | Reconnecting workers reclaim their jobs instead of having them rerun |

## 13. Milestones

The MVP (§14) replaced milestones 3 to 5 below. They remain as the route to the full design.

Adjusted from the original plan. Engine changes land where they're first needed, and job
safety moves earlier, so no version ever runs a job without limits.

| # | Milestone | Done when |
|---|---|---|
| 1 | Review and design | This document is accepted with its decisions |
| 2 | Repo and stack | O1 and O5 done, plus the engine's image release workflow (D11). Compose runs the coordinator, workers, proxy, Postgres, backend skeleton, Prometheus and Grafana. CI green. A smoke test proves REST isn't reachable from outside |
| 3 | Accounts, hosts, ledger | O2 and O3 done. Auth, host tokens, pause, revoke, ledger, all tested. Mutation checks on the ledger and revocation |
| 4 | Jobs end to end | O4 done. Marketplace runtime with limits. Submit → run → settle → download. Reconciler crash tests. Mutation checks on ownership |
| 5 | Website | Renter and host pages, live status and logs, clean UI, browser tests |
| 6 | Polish and ship | Disk watchdog, abuse limits, demo script and GIF, LAN test if a second machine is available, README with real results and limitations |

## 14. The MVP: what is built and what is deferred

### Built

Accounts and sessions; the full ledger (§6); Python and image jobs with live status, logs,
cancel and download; renter and host pages; the reconciler (§5.2); and an agent that runs
every job with no network, 1 CPU, 1 GiB of memory, 256 processes and a time limit, as a
non-root user with no capabilities.

### Where it differs from the design

| Design | MVP | Consequence |
|---|---|---|
| Per-host tokens on the coordinator (O2) | Hosts have their own tokens for the backend, which hands each agent **one shared cluster token** | **A host's token can be used to join as any node id, so it could evict another host.** It can't be paid for that host's jobs without running them, and the backend checks host tokens on every upload. Fine for a local demo, not for strangers |
| Pause and revoke (O2, O3) | Neither exists. Hosts stop sharing with `docker rm -f omarket-host` | Deleting a host's access can't be done from the site |
| Billing from coordinator timestamps (O4) | From when the backend first sees `running` until it sees the end | Up to about 1 s over, rounded up, so short jobs cost a little more than they ran. An outage of the backend bills the renter for that time, up to the hold |
| Rate card with sizes (D8) | One flat price, 1 credit per second, one job size | |
| Input files through a manifest | The script travels in the job's command, limit 48 KiB | Scripts only, no input files |
| Logs to 10 MiB, streamed by offset | Capped at 1 MiB, and the page reloads them each second | |

### Not built yet

A login rate limit; a retention policy for output and logs; removal of a container left by a
crashed agent; the disk watchdog (§8.2), so a job can still fill a host's disk during its
time limit; a published agent image. The install command names a local image, and `--server`
assumes Docker Desktop, so **it works on the machine running the stack but not yet from a
second machine**, which the LAN test needs.

