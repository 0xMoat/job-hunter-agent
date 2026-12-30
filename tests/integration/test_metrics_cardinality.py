"""Regression tests: HTTP metric series must not grow with client-controlled input."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from app.core.metrics import setup_metrics
from app.core.middleware import MetricsMiddleware

SESSION_TEMPLATE = "/api/v1/auth/session/{session_id}"
PREFIXES = ("http_request", "starlette_")


def _series() -> set[tuple]:
    """Return every HTTP metric series as (sample name, sorted labels)."""
    return {
        (sample.name, tuple(sorted(sample.labels.items())))
        for metric in REGISTRY.collect()
        if metric.name.startswith(PREFIXES)
        for sample in metric.samples
    }


def _requests(method: str, path: str, status: int) -> tuple[float, float]:
    """Return the (http_requests_total, starlette_responses_total) values for the labels."""
    custom = {"method": method, "endpoint": path, "status": str(status)}
    library = {"method": method, "path_template": path, "status_code": str(status)}
    return (
        REGISTRY.get_sample_value("http_requests_total", custom) or 0,
        REGISTRY.get_sample_value("starlette_responses_total", library) or 0,
    )


def _random_name() -> str:
    return f"X{uuid.uuid4().hex.upper()}"


async def _unknown_path(client: AsyncClient) -> None:
    assert (await client.get(f"/{uuid.uuid4()}/{uuid.uuid4()}")).status_code == 404


async def _random_method(client: AsyncClient) -> None:
    assert (await client.request(_random_name(), "/health")).status_code == 405


async def _random_method_on_unknown_path(client: AsyncClient) -> None:
    assert (await client.request(_random_name(), f"/{uuid.uuid4()}")).status_code == 404


async def _real_route(client: AsyncClient) -> None:
    # Unauthenticated: rejected by the auth dependency, after routing.
    response = await client.delete(f"/api/v1/auth/session/{uuid.uuid4()}")
    assert response.status_code in (401, 403)


async def _wrong_method_on_real_route(client: AsyncClient) -> None:
    assert (await client.get(f"/api/v1/auth/session/{uuid.uuid4()}")).status_code == 405


@pytest.mark.parametrize(
    "send",
    [_unknown_path, _random_method, _random_method_on_unknown_path, _real_route, _wrong_method_on_real_route],
)
async def test_series_do_not_grow(client, send):
    """After a warm-up request, further distinct values create no new series."""
    await send(client)
    before = _series()

    for _ in range(50):
        await send(client)

    assert _series() - before == set()


@pytest.mark.parametrize(
    "method, path, status, label_method, label_path",
    [
        ("GET", "/api/v1/health", 200, "GET", "/api/v1/health"),
        ("GET", "/metrics", 200, "GET", "/metrics"),
        ("GET", "/docs", 200, "GET", "/docs"),
        ("GET", "/api/v1/auth/session/abc", 405, "GET", SESSION_TEMPLATE),
        ("POST", "/health", 405, "POST", "/health"),
        ("OPTIONS", "/health", 405, "OPTIONS", "/health"),
        ("FOO", "/health", 405, "OTHER", "/health"),
        ("GET", "/no/such/path", 404, "GET", "/other"),
    ],
)
async def test_label_values(client, method, path, status, label_method, label_path):
    """Both metric sets record the route template and a known method."""
    before = _requests(label_method, label_path, status)

    assert (await client.request(method, path)).status_code == status

    assert _requests(label_method, label_path, status) == (before[0] + 1, before[1] + 1)


async def test_real_route_label_is_full_template(client):
    """A parameterised route is labelled with its /api/v1-prefixed template."""
    response = await client.delete("/api/v1/auth/session/abc")

    custom, library = _requests("DELETE", SESSION_TEMPLATE, response.status_code)
    assert custom >= 1
    assert library >= 1


async def test_unhandled_exception_uses_template():
    """A route that raises is recorded as a 500 under its template, without growth."""
    crashing_app = FastAPI()
    setup_metrics(crashing_app)
    crashing_app.add_middleware(MetricsMiddleware)

    @crashing_app.get("/crash/{item_id}")
    async def crash(item_id: str):
        raise RuntimeError(item_id)

    transport = ASGITransport(app=crashing_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/crash/first")).status_code == 500
        before = _series()
        for _ in range(20):
            await client.get(f"/crash/{uuid.uuid4()}")

    assert _series() - before == set()
    assert _requests("GET", "/crash/{item_id}", 500) == (21, 21)


async def test_cors_preflight_creates_no_series(client):
    """CORSMiddleware answers preflights before either metrics middleware runs."""
    before = _series()

    for _ in range(10):
        await client.options(
            f"/{uuid.uuid4()}",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": _random_name()},
        )

    assert _series() - before == set()
