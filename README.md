# O-Market

A website where people rent out their idle computer, or rent compute to run their jobs,
without touching Docker or monitoring tools beyond one install command. It is built on my
own engine, [orchestration-platform](https://github.com/MedAmine770/orchestration-platform).

> **Status: milestone 2 of 6.** The stack runs and its private surfaces are tested, but
> there is no product yet: no accounts, credits or job submission. The hosts in this
> stack are connected but are never given jobs, because no job may run before the safety
> limits exist (milestone 4).

The design, its security limits and the decision log are in [docs/DESIGN.md](docs/DESIGN.md).

## Run it

Needs Docker with Compose v2. Until the engine's images are published, build them first
from a checkout of orchestration-platform:

```sh
(cd path/to/orchestration-platform && CLUSTER_TOKEN=build docker compose build coordinator worker-cpu)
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

## Test it

```sh
scripts/smoke.sh     # whole stack; stops and deletes its volumes afterwards

cd backend           # needs a real Postgres, see tests/conftest.py
pip install -e ".[test]" && pytest
```

The smoke test checks all of this from the outside: REST and metrics are refused through
the proxy, the attempts created no job, no private service publishes a port, a host
reaches only the proxy, and a wrong worker token is rejected.

## Security

Not ready for real users or strangers' code. See [DESIGN.md §8](docs/DESIGN.md).
Traffic is unencrypted, and all demo hosts currently share one token until milestone 3.
