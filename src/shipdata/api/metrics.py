"""Tiny Prometheus exposition without extra dependencies.

In production you would use the `prometheus_client` library; this hand-rolled version
keeps the image small and shows what Prometheus actually scrapes: plain text lines of
`metric_name{label="value"} number`. The Deployment's annotations / ServiceMonitor tell
Prometheus to GET /metrics on port 8080.
"""

from __future__ import annotations

import threading
from collections import defaultdict

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: dict[tuple[str, str, int], int] = defaultdict(int)
        self.latency_buckets: dict[str, list[int]] = defaultdict(lambda: [0] * len(BUCKETS))
        self.latency_sum: dict[str, float] = defaultdict(float)
        self.latency_count: dict[str, int] = defaultdict(int)

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        with self._lock:
            self.requests[(method, route, status)] += 1
            buckets = self.latency_buckets[route]
            for i, bound in enumerate(BUCKETS):
                if seconds <= bound:
                    buckets[i] += 1
            self.latency_sum[route] += seconds
            self.latency_count[route] += 1

    def render(self) -> str:
        lines = [
            "# HELP shipdata_http_requests_total HTTP requests by method, route and status.",
            "# TYPE shipdata_http_requests_total counter",
        ]
        with self._lock:
            for (method, route, status), n in sorted(self.requests.items()):
                lines.append(
                    f'shipdata_http_requests_total{{method="{method}",route="{route}",status="{status}"}} {n}'
                )
            lines += [
                "# HELP shipdata_http_request_duration_seconds Request latency.",
                "# TYPE shipdata_http_request_duration_seconds histogram",
            ]
            for route in sorted(self.latency_count):
                for bound, n in zip(BUCKETS, self.latency_buckets[route], strict=True):
                    lines.append(
                        f'shipdata_http_request_duration_seconds_bucket{{route="{route}",le="{bound}"}} {n}'
                    )
                count = self.latency_count[route]
                lines.append(
                    f'shipdata_http_request_duration_seconds_bucket{{route="{route}",le="+Inf"}} {count}'
                )
                lines.append(
                    f'shipdata_http_request_duration_seconds_sum{{route="{route}"}} '
                    f"{self.latency_sum[route]:.6f}"
                )
                lines.append(f'shipdata_http_request_duration_seconds_count{{route="{route}"}} {count}')
        return "\n".join(lines) + "\n"
