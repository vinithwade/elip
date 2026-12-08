"""Observability: request IDs, structured logs, Prometheus metrics.

Logs are JSON in production and human-readable in development. Every request gets an
`x-request-id`, echoed back and included in the log line so a user report can be traced to
one request.

Metrics are intentionally few: HTTP latency/errors, queue depth, match deliveries, and LLM
spend. Vanity metrics make a dashboard that nobody trusts.
"""

from __future__ import annotations

import hmac
import logging
import time
import uuid
from typing import Any

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from .config import settings

REQUEST_ID_HEADER = "x-request-id"

HTTP_REQUESTS = Counter(
    "vela_http_requests_total",
    "HTTP requests by method, route and status.",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "vela_http_request_duration_seconds",
    "HTTP request latency.",
    ["method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
MATCHES_DELIVERED = Counter(
    "vela_matches_delivered_total", "Candidate-facing matches delivered."
)
INTROS_ACCEPTED = Counter(
    "vela_introductions_accepted_total", "Introductions where contact was released."
)
LLM_SPEND = Counter("vela_llm_spend_usd_total", "Recorded LLM spend in USD.")
QUEUE_READY = Gauge("vela_queue_ready_jobs", "Jobs ready to run across all workers.")
QUEUE_OLDEST = Gauge(
    "vela_queue_oldest_ready_seconds", "Age of the oldest ready job in seconds."
)
QUEUE_FAILED = Gauge("vela_queue_failed_jobs_24h", "Jobs that exhausted retries in 24 hours.")


def configure_logging() -> None:
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        timestamper,
    ]
    if settings.is_dev:
        renderer: Any = structlog.dev.ConsoleRenderer(colors=True)
    else:
        renderer = structlog.processors.JSONRenderer()
    structlog.configure(
        processors=[*shared, structlog.processors.StackInfoRenderer(), renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, settings.log_level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def log() -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(settings.service_name)


def _route_label(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    return path


async def middleware(request: Request, call_next):
    request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
    structlog.contextvars.bind_contextvars(request_id=request_id)
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
    finally:
        elapsed = time.perf_counter() - started
        route = _route_label(request)
        HTTP_REQUESTS.labels(request.method, route, str(status)).inc()
        HTTP_LATENCY.labels(request.method, route).observe(elapsed)
        if status >= 500 or elapsed > 2:
            log().info(
                "request",
                method=request.method,
                path=request.url.path,
                route=route,
                status=status,
                duration_ms=round(elapsed * 1000, 1),
            )
        structlog.contextvars.clear_contextvars()


async def metrics_endpoint(request: Request) -> Response:
    """Prometheus scrape. If METRICS_TOKEN is set, require a bearer token."""
    if settings.metrics_token:
        auth = request.headers.get("authorization") or ""
        if not hmac.compare_digest(auth, f"Bearer {settings.metrics_token}"):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
    try:
        from .queue import stats

        queue_stats = await stats()
        QUEUE_READY.set(float(queue_stats["ready"]))
        QUEUE_OLDEST.set(float(queue_stats["oldest_ready_seconds"]))
        QUEUE_FAILED.set(float(queue_stats["exhausted"]))
    except Exception:  # noqa: BLE001 - metrics must render even when the DB is down
        pass
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
