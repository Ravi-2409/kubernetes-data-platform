# syntax=docker/dockerfile:1.7
# Data API image. Build from the repo root:
#   docker build -f docker/api.Dockerfile -t shipdata-api:0.1.0 .

ARG PYTHON_VERSION=3.12

############################ stage 1: builder ############################
FROM python:${PYTHON_VERSION}-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /build

COPY requirements/base.txt requirements/api.txt requirements/
RUN pip install -r requirements/api.txt

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-deps .

############################ stage 2: runtime ############################
FROM python:${PYTHON_VERSION}-slim AS runtime

LABEL org.opencontainers.image.title="shipdata-api" \
      org.opencontainers.image.description="Read-only data API over the shipments warehouse" \
      org.opencontainers.image.licenses="MIT"

RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SHIPDATA_WAREHOUSE_PATH=/data/warehouse/shipdata.duckdb

WORKDIR /app
USER 10001:10001
EXPOSE 8080

# Docker-level healthcheck is ignored by Kubernetes (it uses probes instead) but is
# handy for `docker compose`. Uses Python because slim images have no curl.
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2); sys.exit(0)"]

# --factory: build the app inside the worker (no import-time side effects).
# One worker per container: scale with replicas (HPA), not with in-pod workers.
ENTRYPOINT ["uvicorn", "--factory", "shipdata.api.main:create_app", \
            "--host", "0.0.0.0", "--port", "8080", "--no-access-log", \
            "--timeout-graceful-shutdown", "20"]
