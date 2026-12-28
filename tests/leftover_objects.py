"""What an earlier test may leave to the garbage collector, for the tests that end at the recursion limit. Imported by
conftest.py so they find the fixtures."""
from __future__ import annotations

import gc

import pytest


@pytest.fixture
def collector_waits():
    """The garbage collector doesn't run by itself during the test. One that ends at the recursion limit has too little
    stack left there for the clean-up of an object that an earlier test left behind."""
    was_on = gc.isenabled()
    gc.disable()
    yield
    if was_on:
        gc.enable()


class LeftBehind:
    """In a cycle of its own, so only the garbage collector clears it. Its clean-up takes a call, and leaves another one
    behind while `going`: whenever the collector runs, there is one to clear."""
    going = False

    def __init__(self, cleared: list[int]):
        self.itself, self.cleared = self, cleared

    def __del__(self):
        self._tidy()

    def _tidy(self):
        self.cleared.append(1)
        if LeftBehind.going:
            LeftBehind(self.cleared)


@pytest.fixture
def left_behind(monkeypatch):
    """What an earlier test may leave to the collector, which runs after every few new objects. The list has an entry
    for each that was cleared."""
    cleared: list[int] = []
    thresholds = gc.get_threshold()
    monkeypatch.setattr(LeftBehind, "going", True)
    LeftBehind(cleared)
    gc.set_threshold(1)
    try:
        yield cleared
    finally:
        gc.set_threshold(*thresholds)
        LeftBehind.going = False
        gc.collect()
