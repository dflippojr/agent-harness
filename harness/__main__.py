"""Run the daemon: python -m harness"""

from __future__ import annotations

import argparse

import uvicorn

from . import config as config_mod
from . import log_codes
from .api import create_app
from .manager import Manager


def main() -> None:
    parser = argparse.ArgumentParser(description="agent-harness daemon")
    parser.add_argument("--config-dir")
    parser.add_argument("--data-dir")
    args = parser.parse_args()

    cfg = config_mod.load(args.config_dir, args.data_dir)
    log_codes.set_up()
    with log_codes.all_output():
        app = create_app(Manager(cfg))
        # One process, one event loop: the GPU scheduler and approval waiters live in memory.
        # No proxy headers: the request's client must stay the real TCP peer, which the tailscaled check looks up
        # (harness/tailscale_peer.py). uvicorn would otherwise take it from X-Forwarded-For on loopback connections.
        # h11 on the asyncio loop by name, not "auto": an installed httptools or uvloop would change how much of a
        # request body is read ahead of the app (tests/test_body_transport_bound.py).
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info", proxy_headers=False, forwarded_allow_ips="",
                    http="h11", loop="asyncio", log_config=log_codes.uvicorn_config())


if __name__ == "__main__":
    main()
