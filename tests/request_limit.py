"""A time limit for every request to an app under test: an event stream that nobody ends fails its test instead of
holding it, and the client's shutdown after it, for ever."""

from __future__ import annotations

import asyncio

from waits import scaled


def limit_requests(app, seconds: float = 30) -> None:
    """From here on each HTTP request to `app` fails after `scaled(seconds)`. Call it before the app's first request."""
    inner = app.build_middleware_stack()

    async def limited(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)
        limit = scaled(seconds)
        try:
            await asyncio.wait_for(inner(scope, receive, send), limit)
        except asyncio.TimeoutError:
            raise AssertionError(f"{scope['method']} {scope['path']} was not over after {limit:g} s") from None

    app.middleware_stack = limited
