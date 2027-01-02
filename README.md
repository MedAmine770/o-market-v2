# O-Market

A website where people rent out their idle computer, or rent compute to run their jobs,
without touching Docker or monitoring tools beyond one install command. It is built on my
own engine, [orchestration-platform](https://github.com/MedAmine770/orchestration-platform).

> **Status: a working MVP.** Sign up, run a job in the browser, watch it run, get its output,
> and see the credits move. It isn't ready for real strangers:
> [what's missing](docs/DESIGN.md#14-the-mvp-what-is-built-and-what-is-deferred).

The design, its security limits and the decision log are in [docs/DESIGN.md](docs/DESIGN.md).

## Run it

Needs Docker with Compose v2. The engine's images are pulled, pinned by digest.

```sh
docker compose up --build
```

| What | Where | For |
|---|---|---|
| Website | <http://localhost:8000> | Everyone |
| Grafana | <http://localhost:3000> | The operator only |
| Prometheus | <http://localhost:9090> | The operator only |

All are published on `127.0.0.1`. Change the ports with `WEB_PORT`, `GRAFANA_PORT` and
`PROMETHEUS_PORT`. `docker compose down -v` removes everything, including generated secrets.

## How the engine stays private

Hosts need to reach the coordinator, so its worker WebSocket is reachable through the
proxy, and it requires a token. Everything else is private: the coordinator's REST API
and metrics are on a separate port that isn't published or routed, and the demo hosts sit
on a network where the proxy is the only thing they can reach.

## How it works

Renters submit a job, which holds its maximum cost in escrow. The backend passes it to the
coordinator, which places it on a host. The host's agent runs it in a locked-down container
and sends logs and output back to the backend. When the job ends, one database transaction
records the result, pays the host and returns the unused credits. Jobs cost 1 credit a second.

The ledger is double entry and its rules are enforced by Postgres: every transaction sums to
zero, no balance can go negative, and history can't be edited.

## Test it

```sh
scripts/smoke.sh     # the whole stack; deletes its volumes before and afterwards

# Backend, and breaking its critical logic on purpose. Both need a real Postgres:
# see backend/tests/conftest.py for TEST_DATABASE_URL.
(cd backend && python -m venv .venv && .venv/bin/pip install -e ".[test]" && .venv/bin/pytest)
scripts/mutation_check.py

# API_DOCS=1 makes a backend you run yourself serve /api/docs.

# Agent, against real Docker
(cd agent && pip install "orch-worker @ git+https://github.com/MedAmine770/orchestration-platform@v0.2.0#subdirectory=worker" -e ".[test]" && pytest)

# Browser, against a running stack
(cd e2e && npm ci && npx playwright install chromium && RUN_HOST_INSTALL=1 npx playwright test)
```

## Limits

Not ready for real users or strangers' code:

- **Containers are not strong isolation.** A kernel or container runtime exploit escapes.
- **A host can read and forge jobs.** It's root on its own machine, and results aren't verified.
- **All hosts share one worker token underneath,** so a host could impersonate another.
- **A job can fill a host's disk** during its time limit. Docker accepted a per-container disk
  quota on the test machine and then ignored it.
- Traffic is unencrypted, there's one of everything, and credits have no value.

The full list is in [DESIGN.md §8](docs/DESIGN.md) and
[§14](docs/DESIGN.md#14-the-mvp-what-is-built-and-what-is-deferred).
