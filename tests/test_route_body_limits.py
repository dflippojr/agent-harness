"""Every route limits its request body while it streams in (harness/body_limit.py), and the routes that take more or
less than the 1 MiB default say so. The streaming behaviour itself is tested in tests/test_request_body_streaming.py.
"""
from __future__ import annotations

from fastapi.routing import APIRoute

from harness.api import create_app
from harness.body_limit import BODY_LIMIT_ATTR, LimitedRoute
from harness.request_body import JSON_BODY_BYTES, UNAUTHENTICATED_BODY_BYTES
from harness_modules.endpoint.service import MAX_BODY, ROUTES
from harness_modules.images.routes import upload_form_limit
from harness_modules.runners.routes import runner_poll_limit, runner_result_limit
from test_module_runners import runner_manager

EXPECTED = {
    ("POST", "/api/v1/pair/requests"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair/requests/{rid}/claim"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair/requests/{rid}/token"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/pair"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/api/v1/runner-pair"): UNAUTHENTICATED_BODY_BYTES,
    ("POST", "/runners/{name}/poll"): runner_poll_limit,  # the default, only with the runner's token
    ("POST", "/runners/{name}/results"): runner_result_limit,  # 16 MiB, only with the runner's token
    **{("POST", path): MAX_BODY for path in ROUTES},
}


def _routes(tmp_path):
    m = runner_manager(tmp_path)
    app = create_app(m)
    return app, m, [route for route in app.routes if isinstance(route, APIRoute)]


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
        found = {(method, route.path): getattr(route.endpoint, BODY_LIMIT_ATTR, JSON_BODY_BYTES)
                 for route in routes for method in route.methods}
        missing = [key for key in EXPECTED if key not in found]
        assert not missing, f"expected routes not installed: {missing}"
        assert {key: found[key] for key in EXPECTED} == EXPECTED
        others = {key: limit for key, limit in found.items()
                  if key not in EXPECTED and limit not in (JSON_BODY_BYTES, upload_form_limit)}
        assert others == {}, f"routes with an unexpected body limit: {others}"
    finally:
        m.db.close()


def test_the_image_upload_routes_follow_the_upload_setting(tmp_path):
    """Their limit is read per request from images.max_upload_bytes (tests/test_image_upload_streaming.py)."""
    app, m, routes = _routes(tmp_path)
    try:
        limits = {route.path: getattr(route.endpoint, BODY_LIMIT_ATTR, None) for route in routes
                  if route.path in ("/images/uploads", "/images/{iid}/edit")}
        assert limits == {"/images/uploads": upload_form_limit, "/images/{iid}/edit": upload_form_limit}
    finally:
        m.db.close()


def test_the_routes_that_parse_a_body_document_the_413(tmp_path):
    """A route whose body model or form the limit guards lists the 413 and its error shape; a route that reads its
    body by hand (and answers as it always did) does not."""
    app, m, _ = _routes(tmp_path)
    try:
        paths = app.openapi()["paths"]
    finally:
        m.db.close()
    for path in ("/api/v1/pair/requests", "/api/v1/pair/requests/{rid}/claim", "/api/v1/pair", "/sessions",
                 "/api/admin/v1/pairing-requests"):
        too_large = paths[path]["post"]["responses"].get("413")
        assert too_large is not None, f"POST {path} does not document its 413"
        schema = too_large["content"]["application/json"]["schema"]
        assert schema == {"$ref": "#/components/schemas/BodyTooLargeResponse"}, schema
    assert "413" not in paths["/api/v1/pair/requests/{rid}/token"]["post"]["responses"]
    assert "413" not in paths["/keys"]["post"]["responses"]
