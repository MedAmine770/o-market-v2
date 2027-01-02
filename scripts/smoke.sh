#!/usr/bin/env bash
# Brings up the whole stack and checks it end to end. Most of all, it checks
# from the outside that the coordinator's REST API can't be reached, and that a
# job runs end to end with its credits moving correctly.
#
#   scripts/smoke.sh     (deletes the stack and its volumes, before and afterwards)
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
wrong_cluster_token_exit_code() {
    local code=0
    compose run --rm --no-deps --entrypoint sh demo-host-1 -c \
        'CLUSTER_TOKEN=wrong-token exec orch-worker --coordinator ws://web:8000/v1/workers \
         --node-id intruder --profile /app/profiles/cpu.json' >/dev/null 2>&1 || code=$?
    echo "$code"
}
wrong_host_token_exit_code() {
    local code=0
    compose run --rm --no-deps -e OMARKET_TOKEN=wrong-token demo-host-1 \
        --server http://web:8000 >/dev/null 2>&1 || code=$?
    echo "$code"
}
equals() { [ "$1" = "$2" ]; }

compose down --volumes --remove-orphans >/dev/null 2>&1  # start from nothing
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

echo "--- what browsers are told, and what the proxy refuses"
headers=$(curl -fsS -D - -o /dev/null "$SITE/" | tr -d '\r')
has_header() { grep -qi "^$1" <<<"$headers"; }
expect "only the site's own scripts may run" has_header "content-security-policy: default-src 'none'; script-src 'self';"
expect "the site can't be framed" has_header "x-frame-options: DENY"
expect "content types aren't guessed" has_header "x-content-type-options: nosniff"
expect "API docs are off" status_is 404 GET "$SITE/api/docs"
expect "the API schema is off" status_is 404 GET "$SITE/api/openapi.json"
status_of_body() {  # status_of_body BYTES PATH: POSTs a JSON string of that size
    { printf '"'; head -c "$(($1 - 2))" /dev/zero | tr '\0' x; printf '"'; } \
        | curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
            --data-binary @- "$SITE$2"
}
expect "a 128 KiB request is read" equals "$(status_of_body 131072 /api/auth/login)" 422
expect "a larger one is refused" equals "$(status_of_body 131073 /api/auth/login)" 413
expect "a 16 KiB agent request is read" equals "$(status_of_body 16384 /agent/jobs/x/attempts/1/seal)" 401
expect "a larger one is refused" equals "$(status_of_body 16385 /agent/jobs/x/attempts/1/seal)" 413

echo "--- each service holds only its own secrets"
secrets_of() {  # secrets_of SERVICE: mode, owner and path of each, as its own user sees them
    compose exec -T "$1" sh -c 'cd /run/omarket && find . -type f | sort | xargs stat -c "%a %u %n"'
}
expect "Postgres has the database password" equals "$(secrets_of postgres)" "400 70 ./database_password"
expect "the coordinator has the worker token" equals "$(secrets_of coordinator)" "400 1000 ./cluster_token"
expect "the backend has what it checks against" equals "$(secrets_of backend)" \
    "$(printf '400 10001 ./%s\n' cluster_token database_password demo-hosts/demo-host-1 demo-hosts/demo-host-2)"
expect "a demo host has its own token" equals "$(secrets_of demo-host-1)" "400 0 ./token"
secret_hashes() { compose exec -T backend sh -c 'cd /run/omarket && find . -type f | sort | xargs sha256sum'; }
before=$(secret_hashes)
compose run --rm --no-deps secrets-init
expect "starting again keeps the same secrets" equals "$(secret_hashes)" "$before"

echo "--- every service is contained, and only the agents run as root"
contained() {  # contained SERVICE UID
    [ "$(compose exec -T "$1" id -u)" = "$2" ] &&
        docker inspect "$(compose ps -q "$1")" | jq -e '.[0].HostConfig
            | (.SecurityOpt | index("no-new-privileges:true")) and .CapDrop == ["ALL"]
              and (.CapAdd // []) == [] and .ReadonlyRootfs and (.Privileged | not)
              and .Memory > 0 and .MemorySwap == .Memory and .PidsLimit > 0' >/dev/null
}
for service in web:65534 backend:10001 postgres:70 coordinator:1000 prometheus:65534 \
               grafana:472 demo-host-1:0 demo-host-2:0; do
    expect "${service%:*} is contained" contained "${service%:*}" "${service#*:}"
done

echo "--- a host can reach the proxy and nothing else"
expect "a host reaches the proxy" host_can_reach web 8000
expect "a host cannot reach the coordinator" host_cannot_reach coordinator 8080
expect "a host cannot reach the admin port" host_cannot_reach coordinator 8081
expect "a host cannot reach the backend" host_cannot_reach backend 8000
expect "a host cannot reach Postgres" host_cannot_reach postgres 5432

echo "--- a worker needs a valid token"
expect "a wrong cluster token through the proxy exits 3" equals "$(wrong_cluster_token_exit_code)" 3
expect "a wrong host token exits 3" equals "$(wrong_host_token_exit_code)" 3

echo "--- a job runs end to end, and the credits move"
jar=$(mktemp); other=$(mktemp)
api() { curl -fsS -b "$jar" -c "$jar" -H 'Content-Type: application/json' "$@"; }
api "$SITE/api/auth/signup" -d '{"email": "smoke@example.com", "password": "smoke-password"}' >/dev/null
expect "a new account has its signup credits" equals "$(api "$SITE/api/me" | jq .balance)" 10000

script='import socket  # a-marker-only-in-the-code
print("hello from the job")
open("result.txt", "w").write("42")
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2)
    print("NETWORK REACHED")
except OSError:
    print("no network")'
job=$(jq -n --arg s "$script" '{kind: "python", script: $s, max_runtime_s: 120}' \
    | api "$SITE/api/jobs" -d @- | jq -r .id)
expect "submitting holds the maximum" equals "$(api "$SITE/api/me" | jq .balance)" 9880
job_is_succeeded() { [ "$(api "$SITE/api/jobs/$job" | jq -r .state)" = succeeded ]; }
check "the job succeeds on a demo host" job_is_succeeded
agent_logs() { compose logs --no-color demo-host-1 demo-host-2; }
logs_have() { [ "$(agent_logs | grep -c "$1")" -gt 0 ]; }  # not -q: it would break the pipe
logs_lack() { ! logs_have "$1"; }
expect "the agents logged that they ran it" logs_have "running python"
expect "but not its code" logs_lack "a-marker-only-in-the-code"

logs=$(api "$SITE/api/jobs/$job/logs")
contains() { case "$1" in *"$2"*) return 0;; *) return 1;; esac; }
expect "its logs reach the renter" contains "$logs" "hello from the job"
expect "it had no network" contains "$logs" "no network"
output_has_the_file() { [ "$(api "$SITE/api/jobs/$job/output" | tar -xO output/result.txt)" = 42 ]; }
expect "its output file downloads" output_has_the_file

cost=$(api "$SITE/api/jobs/$job" | jq .cost)
expect "it cost at least a credit" test "$cost" -ge 1
expect "unused credits came back" equals "$(api "$SITE/api/me" | jq .balance)" "$((10000 - cost))"

big_script='import os
print("x" * (2 << 20))
with open("big.bin", "wb") as f:
    for _ in range(99): f.write(os.urandom(1 << 20))'
job=$(jq -n --arg s "$big_script" '{kind: "python", script: $s, max_runtime_s: 120}' \
    | api "$SITE/api/jobs" -d @- | jq -r .id)
check "a job with the largest logs and output succeeds" job_is_succeeded
expect "its 99 MiB file arrives whole" equals \
    "$(api "$SITE/api/jobs/$job/output" | tar -xO output/big.bin | wc -c | tr -d ' ')" 103809024
expect "its logs are kept up to 1 MiB" equals \
    "$(api "$SITE/api/jobs/$job/logs" | wc -c | tr -d ' ')" 1048576

echo "--- a crashed service comes back by itself"
crash() {  # kills the service's process from outside, as running out of memory would
    docker run --rm --pid=host --network none --user 0 --entrypoint sh omarket-backend:dev \
        -c "kill -9 $(docker inspect -f '{{.State.Pid}}' "$(compose ps -q "$1")")"
}
both_hosts_connected() {  # asks the coordinator: Prometheus could answer from before the crash
    [ "$(admin_get /v1/nodes | jq '[.nodes[] | select(.health == "alive")] | length')" = 2 ]
}
restarted() { [ "$(docker inspect -f '{{.RestartCount}}' "$(compose ps -q "$1")")" -ge 1 ]; }
for service in web backend coordinator postgres; do
    crash "$service"
    SECONDS=0
    check "$service was restarted" restarted "$service"
    check "the site is ready again" ready
    check "both hosts are connected again" both_hosts_connected
    expect "within 30 s ($SECONDS s)" test "$SECONDS" -le 30
done

curl -fsS -c "$other" -H 'Content-Type: application/json' "$SITE/api/auth/signup" \
    -d '{"email": "other@example.com", "password": "smoke-password"}' >/dev/null
expect "another user can't see it" equals \
    "$(curl -s -o /dev/null -w '%{http_code}' -b "$other" "$SITE/api/jobs/$job")" 404
ledger_is_healthy() { compose exec -T backend python -m omarket.audit; }
expect "the ledger passes its audit" ledger_is_healthy
rm -f "$jar" "$other"

echo "smoke test passed"
