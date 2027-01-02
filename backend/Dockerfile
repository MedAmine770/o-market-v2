# syntax=docker/dockerfile:1
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY omarket ./omarket
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip install --no-cache-dir --no-deps --no-build-isolation . \
    && pip uninstall --yes setuptools && useradd --system --uid 10001 omarket \
    && mkdir -p /var/lib/omarket/blobs && chown -R omarket /var/lib/omarket

USER omarket
EXPOSE 8000
HEALTHCHECK --interval=2s --timeout=2s --retries=15 \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/healthz', timeout=1)"
ENTRYPOINT ["uvicorn", "omarket.app:app", "--host", "0.0.0.0", "--port", "8000"]
