"""Issue #1124: a session_read find pattern that re.compile cannot build (a repeat count too large, or nested groups past
the recursion limit) is an ok=False tool result the model can recover from, not an internal_error that ends the session.
Scripted model, no GPU or Docker."""

from __future__ import annotations

import asyncio

import pytest

from harness.llm import Completion
from harness.manager import Manager

from test_daemon import Script, call, events, wait_status
from test_phase7 import search_cfg

OVERFLOW = "a{4294967296}"
NESTED = "(" * 1000 + "a" + ")" * 1000


@pytest.mark.usefixtures("collector_waits")
@pytest.mark.parametrize("pattern", [OVERFLOW, NESTED], ids=["overflow", "nested"])
def test_a_find_pattern_that_cannot_compile_fails_the_read_not_the_session(tmp_path, pattern, left_behind):
    cfg = search_cfg(tmp_path)

    async def body():
        m = Manager(cfg, chat=Script([Completion(content="Noted the release date.")]))
        await m.start(maintenance=False)
        first = m.create("write down the release date")
        await wait_status(m, first["id"], "done")
        await m.stop()

        m = Manager(cfg, chat=Script([
            Completion(tool_calls=[call("session_read", 0, session_id=first["id"], find=pattern)]),
            Completion(content="That search pattern was invalid, so I could not read the earlier session."),
        ]))
        await m.start(maintenance=False)
        second = m.create("what did I note about the release date?")
        s = await wait_status(m, second["id"], "done", "failed")
        assert s["status"] == "done", s.get("stop_reason")
        [read] = events(m, second["id"], "tool_result")
        assert not read["ok"]
        assert read["output"].startswith("Error: bad find pattern: ")
        await m.stop()
    asyncio.run(body())
