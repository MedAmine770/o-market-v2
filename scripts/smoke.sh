#!/usr/bin/env bash
# Brings up the whole stack and checks it end to end. Most of all, it checks
# from the outside that the coordinator's REST API can't be reached.
#
#   scripts/smoke.sh     (tears the stack and its volumes down afterwards)
set -euo pipefail
cd "$(dirname "$0")/.."

SITE=http://127.0.0.1:${WEB_PORT:-8000}
PROMETHEUS=http://127.0.0.1:${PROMETHEUS_PORT:-9090}
GRAFANA=http://127.0.0.1:${GRAFANA_PORT:-3000}
compose() { docker compose "$@"; }

cleanup() {
    local status=$?
    if [ "$status" -ne 0 ]; then compose logs --no-color --tail 40 || true; fi
    compose down --volumes --remove-orphans >/dev/null 2>&1 || true
    exit "$status"
}
trap cleanup EXIT

# check DESCRIPTION COMMAND...: retries COMMAND for up to 60 s.
check() {
    local what=$1
    shift
    for _ in $(seq 60); do
        if "$@" >/dev/null 2>&1; then
            echo "ok: $what"
            return 0
        fi
        sleep 1
    done
    echo "FAIL: $what" >&2
    return 1
}

# expect DESCRIPTION COMMAND...: runs COMMAND once.
expect() {
    local what=$1
    shift
    if "$@"; then echo "ok: $what"; else echo "FAIL: $what" >&2; return 1; fi
}

status_is() {  # status_is STATUS METHOD URL
    [ "$(curl -s -o /dev/null -w '%{http_code}' -X "$2" "$3")" = "$1" ]
}
prom_equals() {  # prom_equals QUERY VALUE
    [ "$(curl -fsS --get "$PROMETHEUS/api/v1/query" --data-urlencode "query=$1" \
        | jq -r '.data.result[0].value[1] // empty')" = "$2" ]
}
ready() {
    curl -fsS "$SITE/api/readyz" | jq -e '.checks.database and .checks.coordinator'
}
website_serves_the_app() { curl -fsS "$SITE/" | grep -q '<title>O-Market</title>'; }
dashboard_has_seven_panels() {
    [ "$(curl -fsS "$GRAFANA/api/dashboards/uid/orch" | jq '.dashboard.panels | length')" = 7 ]
}

# Runs Python in a container: `in_service SERVICE CODE`. The code exits 0 if it
# managed to connect, which is the thing the negative checks must not see.
can_connect='
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2).close()
except OSError:
    sys.exit(1)'
host_can_reach() { compose exec -T demo-host-1 python -c "$can_connect" "$1" "$2"; }
host_cannot_reach() { ! host_can_reach "$1" "$2"; }
no_published_ports() {
    [ "$(docker inspect -f '{{json .NetworkSettings.Ports}}' "$(compose ps -q "$1")" \
        | jq '[.[] | select(. != null)] | length')" = 0 ]
}
admin_get() {  # GET on the coordinator's admin port, from the backend
    compose exec -T backend python -c \
        "import urllib.request as u, sys; print(u.urlopen('http://coordinator:8081' + sys.argv[1], timeout=2).read().decode())" "$1"
}
no_jobs_exist() { [ "$(admin_get /v1/jobs | jq '.jobs | length')" = 0 ]; }
worker_port_has_no_rest() {  # the coordinator's 8080 directly, from the proxy's network position
    [ "$(compose exec -T web wget -q -S -O /dev/null http://coordinator:8080/v1/jobs 2>&1 \
        | grep -c ' 404 ')" -ge 1 ]
}
wrong_token_exit_code() {
    local code=0
    compose run --rm --no-deps --entrypoint sh demo-host-1 -c \
        'CLUSTER_TOKEN=wrong-token exec orch-worker --coordinator ws://web:8000/v1/workers \
         --node-id intruder --profile /app/profiles/cpu.json' >/dev/null 2>&1 || code=$?
    echo "$code"
}
equals() { [ "$1" = "$2" ]; }

compose up --build --detach --wait --wait-timeout 300 \
    web backend postgres coordinator demo-host-1 demo-host-2 prometheus grafana

echo "--- the product is up"
check "the website is served" website_serves_the_app
check "the backend reaches Postgres and the coordinator" ready
check "both hosts connected through the proxy" prom_equals 'orch_nodes{health="alive"}' 2

echo "--- the operator's dashboards work"
check "Prometheus scrapes the coordinator's admin port" prom_equals 'up{job="coordinator"}' 1
check "Grafana provisioned the dashboard" dashboard_has_seven_panels

echo "--- the coordinator is private, seen from outside"
expect "POST /v1/jobs through the proxy is refused" status_is 404 POST "$SITE/v1/jobs"
expect "GET /v1/jobs through the proxy is refused" status_is 404 GET "$SITE/v1/jobs"
expect "GET /v1/nodes through the proxy is refused" status_is 404 GET "$SITE/v1/nodes"
expect "GET /metrics through the proxy is refused" status_is 404 GET "$SITE/metrics"
expect "no job was created by those attempts" no_jobs_exist
expect "the coordinator publishes no ports" no_published_ports coordinator
expect "the backend publishes no ports" no_published_ports backend
expect "Postgres publishes no ports" no_published_ports postgres
expect "the worker port itself serves no REST" worker_port_has_no_rest

echo "--- a host can reach the proxy and nothing else"
expect "a host reaches the proxy" host_can_reach web 8000
expect "a host cannot reach the coordinator" host_cannot_reach coordinator 8080
expect "a host cannot reach the admin port" host_cannot_reach coordinator 8081
expect "a host cannot reach the backend" host_cannot_reach backend 8000
expect "a host cannot reach Postgres" host_cannot_reach postgres 5432

echo "--- a worker needs a valid token"
expect "a wrong token through the proxy exits 3" equals "$(wrong_token_exit_code)" 3

echo "smoke test passed"
