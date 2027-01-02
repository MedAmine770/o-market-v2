# syntax=docker/dockerfile:1
# The engine's worker image, pinned by digest, plus the marketplace runtime.
FROM ghcr.io/medamine770/orch-worker:v0.3.0@sha256:44ce8b59dc79828f98a2cf9bf4c444190a9ca667781da100770e2d967ee02cb5

USER root
WORKDIR /agent
COPY pyproject.toml requirements.lock ./
COPY omarket_agent ./omarket_agent
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip install --no-cache-dir --no-deps --no-build-isolation . \
    && pip uninstall --yes setuptools
# Root because it needs the Docker socket, which is root-equivalent on the host
# either way. Jobs themselves run as an unprivileged user (runtime.py).
ENTRYPOINT ["omarket-agent"]
