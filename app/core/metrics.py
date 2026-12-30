"""Prometheus metrics configuration for the application.

This module sets up and configures Prometheus metrics for monitoring the application.
"""

from prometheus_client import Counter, Histogram, Gauge
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Match
from starlette_prometheus import metrics, PrometheusMiddleware

# Fixed label values for anything a client can choose freely, so that requests
# cannot create an unbounded number of time series.
UNMATCHED_PATH = "/other"
UNKNOWN_METHOD = "OTHER"
KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})

# Request metrics
http_requests_total = Counter("http_requests_total", "Total number of HTTP requests", ["method", "endpoint", "status"])

http_request_duration_seconds = Histogram(
    "http_request_duration_seconds", "HTTP request duration in seconds", ["method", "endpoint"]
)

# Database metrics
db_connections = Gauge("db_connections", "Number of active database connections")

# Custom business metrics
orders_processed = Counter("orders_processed_total", "Total number of orders processed")

llm_inference_duration_seconds = Histogram(
    "llm_inference_duration_seconds",
    "Time spent processing LLM inference",
    ["model"],
    buckets=[0.1, 0.3, 0.5, 1.0, 2.0, 5.0]
)



llm_stream_duration_seconds = Histogram(
    "llm_stream_duration_seconds",
    "Time spent processing LLM stream inference",
    ["model"],
    buckets=[0.1, 0.5, 1.0, 2.0, 5.0, 10.0]
)

# --- LLM latency (per-agent) ---
llm_ttft_seconds = Histogram(
    "llm_ttft_seconds",
    "Time to first token of the LLM stream response",
    ["agent"],
    buckets=[0.1, 0.3, 0.5, 1.0, 2.0, 5.0, 10.0],
)

llm_tpot_seconds = Histogram(
    "llm_tpot_seconds",
    "Estimated time per output token during decode phase",
    ["agent"],
    buckets=[0.01, 0.05, 0.1, 0.2, 0.5, 1.0],
)

llm_e2e_latency_seconds = Histogram(
    "llm_e2e_latency_seconds",
    "End-to-end LLM stream latency from request start to stream completion",
    ["agent"],
    buckets=[0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0],
)

# --- LLM fallback ---
llm_fallback_total = Counter(
    "llm_fallback_total",
    "LLM model fallback events in circular fallback chain",
    ["from_model", "to_model"],
)

llm_all_models_failed_total = Counter(
    "llm_all_models_failed_total",
    "Count of requests where every LLM model in the registry failed",
)

# --- mem0 (long-term memory) ---
mem0_operation_duration_seconds = Histogram(
    "mem0_operation_duration_seconds",
    "Duration of mem0 memory operations (search / add)",
    ["operation"],
    buckets=[0.05, 0.1, 0.3, 0.5, 1.0, 2.0, 5.0],
)

mem0_operation_errors_total = Counter(
    "mem0_operation_errors_total",
    "Count of failed mem0 memory operations",
    ["operation"],
)

# --- Tool calls ---
tool_call_duration_seconds = Histogram(
    "tool_call_duration_seconds",
    "Duration of LangGraph tool invocations",
    ["tool_name", "status"],
    buckets=[0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0],
)

tool_call_total = Counter(
    "tool_call_total",
    "Count of LangGraph tool invocations",
    ["tool_name", "status"],
)

# --- Concurrency ---
active_streams = Gauge(
    "active_streams",
    "Number of in-flight SSE stream responses",
    ["agent"],
)


def get_request_labels(request: Request) -> tuple[str, str]:
    """Return bounded (method, route template) metric labels for a request.

    Follows the router's own precedence: the first full match, otherwise the first
    path-only match (which the router answers with 405), otherwise unmatched.

    Args:
        request: The incoming request

    Returns:
        tuple[str, str]: The method label and the route template label
    """
    method = request.method if request.method in KNOWN_METHODS else UNKNOWN_METHOD
    partial_path = None
    for route in request.app.routes:
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return method, route.path
        if match == Match.PARTIAL and partial_path is None:
            partial_path = route.path
    return method, partial_path or UNMATCHED_PATH


class BoundedPrometheusMiddleware(PrometheusMiddleware):
    """PrometheusMiddleware whose labels cannot grow with client-controlled input."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Record metrics under a bounded method while forwarding the original request.

        Args:
            request: The incoming request
            call_next: The next middleware or route handler

        Returns:
            Response: The response from the application
        """
        method, _ = get_request_labels(request)
        labelled_request = Request({**request.scope, "method": method})
        return await super().dispatch(labelled_request, lambda _: call_next(request))

    @staticmethod
    def get_path_template(request: Request) -> tuple[str, bool]:
        """Return the route template, never the raw path.

        Args:
            request: The incoming request

        Returns:
            tuple[str, bool]: The route template and whether a route matched
        """
        _, path_template = get_request_labels(request)
        return path_template, path_template != UNMATCHED_PATH


def setup_metrics(app):
    """Set up Prometheus metrics middleware and endpoints.

    Args:
        app: FastAPI application instance
    """
    # Add Prometheus middleware
    app.add_middleware(BoundedPrometheusMiddleware)

    # Add metrics endpoint
    app.add_route("/metrics", metrics)
