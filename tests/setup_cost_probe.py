"""Temporary measurement for #1238, removed before review: calls and wall seconds of the shared setup costs, by worker."""

import functools
import json
import threading
import time
from collections import defaultdict

import pytest

calls = defaultdict(lambda: [0, 0.0])
_active = threading.local()


def timed(name, fn):
    @functools.wraps(fn)
    def call(*args, **kwargs):
        depth = getattr(_active, name.replace(".", "_"), 0)
        setattr(_active, name.replace(".", "_"), depth + 1)
        start = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            setattr(_active, name.replace(".", "_"), depth)
            if not depth:
                entry = calls[name]
                entry[0] += 1
                entry[1] += time.perf_counter() - start
    return call


def install():
    import subprocess

    import fastapi.routing
    import yaml
    from starlette.testclient import TestClient

    from harness import api, db, manager
    from harness import migrations

    for owner, attr in ((db.Database, "__init__"), (db.Database, "close"), (db.Database, "_bootstrap"),
                        (migrations, "apply_pending"), (migrations, "discover"), (manager.Manager, "__init__"),
                        (api.RouteTable, "install"), (fastapi.routing.APIRoute, "__init__"), (yaml, "safe_load"),
                        (TestClient, "__enter__"), (TestClient, "__exit__"), (subprocess.Popen, "__init__"),
                        (subprocess, "run")):
        name = f"{getattr(owner, '__name__', owner)}.{attr}"
        setattr(owner, attr, timed(name, getattr(owner, attr)))


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    out = getattr(node, "workeroutput", {}).get("setup_cost")
    if out:
        print(f"\nsetup cost {node.gateway.id} {out}")


def pytest_sessionfinish(session):
    if hasattr(session.config, "workeroutput"):
        session.config.workeroutput["setup_cost"] = json.dumps(
            {name: [count, round(seconds, 1)] for name, (count, seconds) in calls.items()})
