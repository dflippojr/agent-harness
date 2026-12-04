"""Every route limits its request body while it streams in (harness/body_limit.py), and the routes that take more or
less than the 1 MiB default say so. The streaming behaviour itself is tested in tests/test_request_body_streaming.py.
"""
from __future__ import annotations

from fastapi.routing import APIRoute
from starlette.requests import Request

from harness.api import create_app
from harness.body_limit import LimitedRoute, limit_of
from harness.request_body import JSON_BODY_BYTES, UNAUTHENTICATED_BODY_BYTES
from harness_modules.endpoint.service import MAX_BODY, ROUTES
from harness_modules.runners.routes import RUNNER_BODY_LIMIT
from test_module_runners import runner_manager

EXPECTED = {
    ("POST", "/api/v1/pair/requests"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair/requests/{rid}/claim"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair/requests/{rid}/token"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/runner-pair"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/runners/{name}/results"): RUNNER_BODY_LIMIT,
    **{("POST", path): MAX_BODY for path in ROUTES},
}


def _routes(tmp_path):
    m = runner_manager(tmp_path)
    app = create_app(m)
    return app, m, [route for route in app.routes if isinstance(route, APIRoute)]


def _limit(app, route: APIRoute) -> int:
    return limit_of(route.endpoint, Request({"type": "http", "app": app, "headers": []}))


def test_every_route_limits_its_body_while_it_streams(tmp_path):
    app, m, routes = _routes(tmp_path)
    try:
        assert routes
        unlimited = [route.path for route in routes if not isinstance(route, LimitedRoute)]
        assert not unlimited, f"routes without a streaming body limit: {unlimited}"
        # Starlette's own limiter would sit beside this one and replace the daemon's 413 with its own.
        assert getattr(app, "max_body_size", None) is None
        assert not [route.path for route in routes if getattr(route, "max_body_size", None) is not None]
    finally:
        m.db.close()


def test_the_routes_that_take_more_or_less_than_the_default_say_so(tmp_path):
    app, m, routes = _routes(tmp_path)
    try:
        found = {(method, route.path): _limit(app, route) for route in routes for method in route.methods}
        missing = [key for key in EXPECTED if key not in found]
        assert not missing, f"expected routes not installed: {missing}"
        assert {key: found[key] for key in EXPECTED} == EXPECTED
        others = {key: limit for key, limit in found.items() if key not in EXPECTED and limit != JSON_BODY_BYTES}
        assert others == {}, f"routes with an unexpected body limit: {others}"
    finally:
        m.db.close()
