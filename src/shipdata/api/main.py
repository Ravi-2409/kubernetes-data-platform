"""FastAPI app factory and routes.

Run with the factory flag so nothing is built at import time:
    uvicorn --factory shipdata.api.main:create_app --host 0.0.0.0 --port 8080

Probe endpoints follow Kubernetes semantics (see docs/03-core-objects.md):

* GET /healthz  - liveness + startup probe. "Is this process alive?" It must NOT check
                  dependencies: if the warehouse is missing, restarting the pod will not
                  help, and a dependency-checking liveness probe turns one outage into a
                  restart storm across every replica.
* GET /readyz   - readiness probe. "Should this pod receive traffic?" It checks that the
                  warehouse is queryable. A failing readiness probe only removes the pod
                  from the Service endpoints; it never restarts it.
* GET /metrics  - Prometheus scrape endpoint.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from shipdata import __version__
from shipdata.api.metrics import Metrics
from shipdata.api.models import EtlRun, Health, HubDailyMetrics, Readiness, Shipment
from shipdata.api.repository import Warehouse, WarehouseUnavailable
from shipdata.config import ApiSettings
from shipdata.logging_utils import configure_logging

log = logging.getLogger("shipdata.api")


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    settings = settings or ApiSettings.from_env()
    configure_logging(settings.log_level)
    warehouse = Warehouse(settings.warehouse_path)
    metrics = Metrics()

    app = FastAPI(
        title="Parcelwise shipments data API",
        version=__version__,
        description="Serves cleaned shipments and daily hub KPIs from the nightly ETL.",
    )
    app.state.settings = settings
    app.state.warehouse = warehouse
    app.state.metrics = metrics

    @app.middleware("http")
    async def observe(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            elapsed = time.perf_counter() - start
            # Use the route *template* (/v1/shipments/{shipment_id}) not the raw path,
            # otherwise every ID becomes a new time series (a "cardinality explosion").
            route = getattr(request.scope.get("route"), "path", "unmatched")
            metrics.observe(request.method, route, status, elapsed)
            if route not in ("/healthz", "/readyz", "/metrics"):
                log.info(
                    "request",
                    extra={
                        "method": request.method,
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 2),
                    },
                )

    def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        expected = settings.api_key
        if expected is None:
            return  # auth disabled (local dev)
        # compare_digest avoids leaking the key through response-time differences.
        if x_api_key is None or not secrets.compare_digest(x_api_key, expected):
            raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")

    @app.exception_handler(WarehouseUnavailable)
    async def warehouse_down(_: Request, exc: WarehouseUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": f"warehouse unavailable: {exc}"})

    @app.get("/healthz", response_model=Health, tags=["probes"])
    def healthz() -> Health:
        return Health(status="ok")

    @app.get("/readyz", response_model=Readiness, tags=["probes"])
    def readyz() -> Readiness:
        latest = warehouse.latest_run_date()  # raises WarehouseUnavailable -> 503
        return Readiness(status="ready", warehouse=str(settings.warehouse_path), latest_run_date=latest)

    @app.get("/metrics", response_class=PlainTextResponse, tags=["probes"])
    def prometheus_metrics() -> str:
        return metrics.render()

    auth = [Depends(require_api_key)]

    @app.get("/v1/hubs", response_model=list[str], dependencies=auth)
    def list_hubs() -> list[str]:
        return warehouse.list_hubs()

    @app.get("/v1/hubs/{hub}/metrics", response_model=list[HubDailyMetrics], dependencies=auth)
    def hub_metrics(
        hub: str,
        start: Annotated[date | None, Query(description="first run_date, inclusive")] = None,
        end: Annotated[date | None, Query(description="last run_date, inclusive")] = None,
    ) -> list[HubDailyMetrics]:
        if start and end and start > end:
            raise HTTPException(status_code=422, detail="start must be <= end")
        rows = warehouse.hub_metrics(hub.upper(), start, end)
        if not rows:
            raise HTTPException(status_code=404, detail=f"no metrics for hub {hub!r}")
        return [HubDailyMetrics(**r) for r in rows]

    @app.get("/v1/shipments/{shipment_id}", response_model=Shipment, dependencies=auth)
    def get_shipment(shipment_id: str) -> Shipment:
        row = warehouse.get_shipment(shipment_id)
        if row is None:
            raise HTTPException(status_code=404, detail="shipment not found")
        return Shipment(**row)

    @app.get("/v1/runs/latest", response_model=EtlRun, dependencies=auth)
    def latest_run() -> EtlRun:
        row = warehouse.latest_run()
        if row is None:
            raise HTTPException(status_code=404, detail="no ETL runs yet")
        return EtlRun(**row)

    return app
