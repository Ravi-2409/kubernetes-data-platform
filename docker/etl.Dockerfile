# syntax=docker/dockerfile:1.7
# Batch ETL image. Build from the repo root:
#   docker build -f docker/etl.Dockerfile -t shipdata-etl:0.1.0 .
#
# Multi-stage build: stage 1 has pip, compilers caches and build tools; stage 2 copies
# only the finished virtualenv. The final image never contains build tooling.

ARG PYTHON_VERSION=3.12
# In production pin by digest too: python:3.12-slim@sha256:<digest>

############################ stage 1: builder ############################
FROM python:${PYTHON_VERSION}-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /build

# Copy dependency manifests FIRST. This layer (and the slow pip install) is cached
# and only rebuilt when requirements change, not on every source edit.
COPY requirements/base.txt requirements/etl.txt requirements/
RUN pip install -r requirements/etl.txt

# Now the source; changes here only invalidate the layers below.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-deps .

############################ stage 2: runtime ############################
FROM python:${PYTHON_VERSION}-slim AS runtime

LABEL org.opencontainers.image.title="shipdata-etl" \
      org.opencontainers.image.description="Nightly shipments batch ETL" \
      org.opencontainers.image.licenses="MIT"

# Fixed numeric UID/GID so Kubernetes `runAsNonRoot` can verify it without /etc/passwd.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SHIPDATA_RAW_DIR=/data/raw \
    SHIPDATA_WAREHOUSE_PATH=/data/warehouse/shipdata.duckdb

WORKDIR /app
USER 10001:10001

# Exec form: python is PID 1 and receives SIGTERM directly when the pod is stopped.
ENTRYPOINT ["python", "-m", "shipdata.etl.job"]
CMD []
