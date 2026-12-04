"""An image upload or edit mask is limited while its form streams in, to the configured upload limit.

The limit follows `images.max_upload_bytes` (plus a fixed allowance for the form's boundaries and other fields), read
when the request arrives, so a file at the setting still goes through and a larger body is refused before more of it
is handed to the form parser and spooled. Counting as in tests/test_request_body_streaming.py. Synthetic data only.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from harness.api import create_app
from test_image_edit import LOGIN, edit_manager, seed_done_image
from test_request_body_streaming import KIB, MIB, _owner, assert_too_large, send_body

UPLOAD_BYTES = 2 * MIB  # the setting, made small for the test
FORM_ALLOWANCE = 64 * KIB
LIMIT = UPLOAD_BYTES + FORM_ALLOWANCE
BOUNDARY = "test-boundary-0123456789"
IMAGE_ID = "eeeeeeeeeeee"


def _form(field: str, data: bytes, prompt: bool) -> bytes:
    parts = []
    if prompt:
        parts.append(f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nmake it dusk\r\n'.encode())
    parts.append(f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{field}"; filename="photo.png"\r\n'
                 f"Content-Type: image/png\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


ROUTES = {
    "upload": ("/images/uploads", "file", False),
    "edit": (f"/images/{IMAGE_ID}/edit", "mask", True),
}


@pytest.fixture
def images(tmp_path):
    m, _, _ = edit_manager(tmp_path)
    m.cfg.allowed_logins = [LOGIN]
    m.images.cfg.max_upload_bytes = UPLOAD_BYTES
    seed_done_image(m, iid=IMAGE_ID, width=64, height=64)
    app = create_app(m)
    with TestClient(app) as client:
        yield client, app


def _send(images, route: str, file_bytes: int, declared: bool):
    client, app = images
    path, field, prompt = ROUTES[route]
    return send_body(client, app, path, _form(field, b"\x89" * file_bytes, prompt), declared=declared,
                     chunk=256 * KIB, headers=_owner(app),
                     content_type=f"multipart/form-data; boundary={BOUNDARY}".encode())


@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_an_image_form_over_the_upload_limit_is_refused_while_it_streams(images, route, declared):
    status, body, pulled = _send(images, route, 4 * UPLOAD_BYTES, declared)
    assert_too_large(status, body, LIMIT)
    assert pulled <= (0 if declared else LIMIT + 256 * KIB), f"the Server read {pulled} bytes, past the limit"


@pytest.mark.parametrize("route", list(ROUTES))
def test_an_image_at_the_upload_limit_reaches_the_handler(images, route):
    """The bytes are not a PNG, so the handler refuses them (400): the form itself was read whole."""
    status, body, _ = _send(images, route, UPLOAD_BYTES, False)
    assert status == 400, body[:300]
