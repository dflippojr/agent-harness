"""A call that the App answered doesn't reach it again because the Server restarted before the hosted CLI had the answer
(#1384). The CLI goes on with its run and makes the call again, under the same id or, as Claude Code does, under a new one."""
from __future__ import annotations

import asyncio
import json

import pytest

from harness.config import BackendConfig
from harness.manager import Manager
from harness.runner import new_run
from test_app_calls_close import _calls, _insert, parks_at_once  # noqa: F401
from test_daemon import events, make_cfg
from waits import scaled

ANSWERS = pytest.mark.parametrize(("ok", "output", "gets"), [(True, "ordered", ("ordered", True)),
                                                             (False, "sold out", ("Error: sold out", False))],
                                  ids=["done", "an error"])
AGAIN = pytest.mark.parametrize("again", ["c1", "c2"], ids=["the same id", "a new id"])


class Cli:
    """A hosted CLI of session s1 and its Server, which can stop and start; no CLI process runs."""

    def __init__(self, tmp_path):
        self.cfg = make_cfg(tmp_path)
        self.cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5")
        self.m = Manager(self.cfg)
        _insert(self.m, "s1", "running", backend="claude", run=new_run())
        self.tasks: list[asyncio.Task] = []

    def ask(self, call_id: str, n: int = 1, approved_as: str = "") -> asyncio.Task:
        """The CLI's call, which the policy allowed, or a person, when the CLI first asked for it as `approved_as`."""
        self.m.runner._grant_mcp("s1", "mcp__harness__order", {"n": n}, call_id, approval_call_id=approved_as)
        self.tasks.append(asyncio.create_task(self.m.runner.mcp_call("s1", "order", {"n": n}, call_id)))
        return self.tasks[-1]

    async def gets(self, call_id: str, n: int = 1) -> tuple[str, bool]:
        """What the CLI gets for a call that the App has answered already."""
        before, task = self.app_got(), self.ask(call_id, n)
        async with asyncio.timeout(scaled(10)):
            while not task.done() and self.app_got() == before:
                await asyncio.sleep(0.005)
        assert self.app_got() == before, "the App got the call a second time"
        return task.result()

    async def waits(self, call_id: str, n: int = 1) -> tuple[asyncio.Task, str]:
        """A call that reaches the App as a new one, and the App's id of it."""
        before = set(self.app_got())
        task = self.ask(call_id, n)
        await asyncio.sleep(0.05)
        [new] = set(self.app_got()) - before
        assert not task.done()
        return task, new

    def app_got(self) -> list[str]:
        return [e["call_id"] for e in events(self.m, "s1", "app_tool_call")]

    def answer(self, call_id: str, output: str = "ordered", ok: bool = True) -> bool:
        return self.m.app_tools.submit("s1", call_id, output, ok)

    def reports(self, call_id: str) -> None:
        """The CLI says what the result of its call was: it has the answer."""
        self.m.runner._record_cli_tool_result("s1", call_id, "mcp__harness__order", True, "ordered")

    async def cut(self) -> None:
        """What a stop of the Server does to the calls that wait."""
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def restart(self) -> None:
        """Stop the Server where it is, and start it again. The run goes on, and its CLI with it."""
        self.m.db.close()       # first: nothing is written by what is cut off
        await self.cut()
        self.m = Manager(self.cfg)
        self.m._spawn = lambda *_args, **_kwargs: None
        await self.m.start()
        self.m.runner.set_status("s1", "running")   # as `_start_cli` does

    async def end(self) -> None:
        await self.cut()
        await self.m.stop()
        self.m.db.close()


def _with_cli(tmp_path, body) -> None:
    async def main():
        cli = Cli(tmp_path)
        try:
            await body(cli)
        finally:
            await cli.end()
    asyncio.run(main())


@ANSWERS
@AGAIN
def test_an_answer_from_before_the_stop_is_handed_to_the_cli_once(tmp_path, ok, output, gets, again):
    async def body(cli):
        await cli.waits("c1")
        assert cli.answer("c1", output, ok)     # the App has its 200, and the Server stops before the CLI has the answer
        await cli.restart()
        assert await cli.gets(again) == gets
        assert cli.app_got() == ["c1"] and _calls(cli.m, "s1") == [("c1", "done")]
        cli.reports(again)
        _, new = await cli.waits("c3")          # the same call on purpose: the CLI has had the answer to the first
        assert new == "c3"
        assert cli.answer("c3")
    _with_cli(tmp_path, body)


@AGAIN
def test_a_stop_after_each_write_of_a_call_brings_the_app_no_second_one(tmp_path, again):
    """The writes: the call is made, the run parks, the answer is accepted, the CLI reports the result. The answer is
    handed over between the last two."""
    async def body(cli):
        await cli.waits("c1")
        await cli.restart()                     # made
        asking = cli.ask(again)
        async with asyncio.timeout(scaled(10)):
            while cli.m.db.sessions.get_session("s1")["status"] != "waiting_app":
                await asyncio.sleep(0.005)      # parked
        assert cli.app_got() == ["c1"] and not asking.done()
        await cli.restart()
        assert cli.answer("c1")                 # accepted, and nobody waits for it
        await cli.restart()
        assert await cli.gets(again) == ("ordered", True)
        await cli.restart()                     # handed over, and the Server can't know whether the CLI got it
        assert await cli.gets(again) == ("ordered", True)
        cli.reports(again)
        await cli.restart()                     # reported
        assert cli.app_got() == ["c1"] and _calls(cli.m, "s1") == [("c1", "done")]
        _, new = await cli.waits(again)         # from here on it is another call
        assert cli.app_got() == ["c1", new]
    _with_cli(tmp_path, body)


def test_an_open_call_that_is_made_again_under_a_new_id_is_the_one_the_app_has(tmp_path):
    async def body(cli):
        await cli.waits("c1")
        await cli.restart()
        asking = cli.ask("c2")
        await asyncio.sleep(0.05)
        assert cli.app_got() == ["c1"] and not asking.done()
        assert cli.answer("c1")
        assert await asyncio.wait_for(asking, scaled(10)) == ("ordered", True)
    _with_cli(tmp_path, body)


def test_an_open_call_past_its_time_closes_when_it_is_made_again(tmp_path):
    """Its answer would reach nobody: the App gets a new call, and 409 for the old one."""
    async def body(cli):
        await cli.waits("c1")
        store = cli.m.db.for_session("s1")
        began = cli.m.db.sessions.get_session("s1")["run"]["started_at"]
        store.write(lambda: cli.m.db.sessions.patch_run("s1", started_at=began - 2000))
        store.write(lambda: store.conn.execute("UPDATE app_tool_calls SET created_at = created_at - 1000"))
        await cli.restart()
        _, new = await cli.waits("c2")
        assert new == "c2" and _calls(cli.m, "s1") == [("c1", "expired"), ("c2", "pending")]
        assert not cli.answer("c1")
    _with_cli(tmp_path, body)


def test_two_equal_calls_get_an_answer_each(tmp_path):
    """Two orders on purpose, in one reply of the model: two calls for the App, before the stop and after it."""
    async def body(cli):
        await cli.waits("a")
        await cli.waits("b")
        assert cli.answer("a", "first") and cli.answer("b", "second")
        await cli.restart()
        assert {await cli.gets("x"), await cli.gets("y")} == {("first", True), ("second", True)}
        assert cli.app_got() == ["a", "b"]
    _with_cli(tmp_path, body)


def test_two_equal_calls_of_a_cli_that_goes_on_stay_two(tmp_path):
    """The CLI has the answer to the first and hasn't reported it yet when it makes the second."""
    async def body(cli):
        first, _ = await cli.waits("a")
        assert cli.answer("a", "first")
        assert await asyncio.wait_for(first, scaled(10)) == ("first", True)
        second, new = await cli.waits("b")
        assert new == "b" and cli.answer("b", "second")
        assert await asyncio.wait_for(second, scaled(10)) == ("second", True)
    _with_cli(tmp_path, body)


def test_a_cli_that_is_started_again_by_the_same_server_gets_the_answer_it_did_not_report(tmp_path):
    """A provider's limit, say, ends the CLI while the Server goes on."""
    async def body(cli):
        await cli.waits("c1")
        assert cli.answer("c1")
        assert await asyncio.wait_for(cli.tasks[0], scaled(10)) == ("ordered", True)
        await cli.m.runner._stop_cli("s1")
        assert await cli.gets("c2") == ("ordered", True)
        assert cli.app_got() == ["c1"]
    _with_cli(tmp_path, body)


def test_a_call_that_runs_on_an_earlier_approval_is_reported_under_the_clis_own_id(tmp_path):
    """A person allowed the call before the stop. The CLI makes it again under a new id, and reports that one."""
    async def body(cli):
        asking = cli.ask("c2", approved_as="c1")
        await asyncio.sleep(0.05)
        assert cli.app_got() == ["c1"] and cli.answer("c1")
        assert await asyncio.wait_for(asking, scaled(10)) == ("ordered", True)
        assert cli.m.db.sessions.get_session("s1")["run"]["app_unread"] == ["c1"]
        cli.reports("c2")
        assert cli.m.db.sessions.get_session("s1")["run"]["app_unread"] == []
        await cli.restart()
        await cli.waits("c3")
    _with_cli(tmp_path, body)


@pytest.mark.parametrize("other", ["arguments", "run"])
def test_an_answer_is_for_its_own_call_and_run_only(tmp_path, other):
    async def body(cli):
        await cli.waits("c1")
        assert cli.answer("c1")
        if other == "run":
            cli.m.runner.set_status("s1", "cancelled")
            run = cli.m.db.sessions.get_session("s1")["run"]
            cli.m.db.sessions.update_session("s1", run=new_run(carry=run), status="running")
        await cli.restart()
        _, new = await cli.waits("c2", n=1 if other == "run" else 2)
        assert new == "c2" and cli.answer("c2")
    _with_cli(tmp_path, body)


def test_the_runs_record_names_an_answer_until_the_cli_reports_it(tmp_path):
    """Kept with the run, in the write that accepts the answer; and no answer of the local model's."""
    async def body(cli):
        await cli.waits("c1")
        assert cli.answer("c1")
        run = cli.m.db.sessions.get_session("s1")["run"]
        assert run["app_unread"] == ["c1"] and "app_unread" not in new_run(carry=run)
        await asyncio.wait_for(cli.tasks[0], scaled(10))
        cli.reports("c1")
        assert cli.m.db.sessions.get_session("s1")["run"]["app_unread"] == []
        _insert(cli.m, "s2", "running")
        cli.m.db.sessions.insert_app_tool_call("s2", "c1", "order", {"n": 1})
        assert cli.m.app_tools.submit("s2", "c1", "ordered", True)
        assert "app_unread" not in json.dumps(cli.m.db.sessions.get_session("s2")["run"])
    _with_cli(tmp_path, body)
