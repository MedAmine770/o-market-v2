# syntax=docker/dockerfile:1
# The engine's worker image, pinned by digest, plus the marketplace runtime.
FROM ghcr.io/medamine770/orch-worker:v0.2.0@sha256:e96640fb13d6423384297d1f65ddea40938352d119e060360050e47c8ad6645f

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
