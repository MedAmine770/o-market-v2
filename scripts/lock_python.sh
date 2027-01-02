#!/usr/bin/env bash
# Regenerates the hash-checked Python lock files after changing a pyproject.toml.
# CI and the images install from these, so a package can't change under a version.
#
#   pip install uv && scripts/lock_python.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# The engine release the agent builds on. Keep it in step with agent/Dockerfile.
ENGINE_COMMIT=aac330fd032b91c19533e529de679377b7d571fc  # v0.3.0
# Used to build our own packages, so it is locked like everything else.
BUILD_TOOL='setuptools==84.1.0'

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
echo "$BUILD_TOOL" > "$tmp/build.in"
echo "orch-worker @ git+https://github.com/MedAmine770/orchestration-platform@$ENGINE_COMMIT#subdirectory=worker" \
    | tee agent/engine.txt > "$tmp/engine.txt"

lock() {  # lock OUTPUT ARGS...
    local output=$1
    shift
    uv pip compile --quiet --universal --generate-hashes --python-version 3.12 --no-annotate \
        --custom-compile-command scripts/lock_python.sh --output-file "$output" "$@" "$tmp/build.in"
}
lock backend/requirements.lock backend/pyproject.toml
lock backend/requirements-test.lock --extra test backend/pyproject.toml
# A Git commit can't carry a hash, so CI installs the engine separately, by commit.
agent=(--overrides "$tmp/engine.txt" --no-emit-package orch-worker agent/pyproject.toml)
lock agent/requirements.lock "${agent[@]}"
lock agent/requirements-test.lock --extra test "${agent[@]}"
lock .github/pip-audit.lock .github/pip-audit.txt  # checks the others in CI
