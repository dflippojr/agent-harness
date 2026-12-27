"""Core contracts for remote session execution; implementations belong to the runners add-on."""

import re
import subprocess

from . import projects

_COMMAND = re.compile(r"runner error: (TimeoutExpired|CalledProcessError): ")       # then the whole command


class RunnerOffline(Exception):
    """Its text is the harness's own."""

    @property
    def shown(self) -> str:
        return str(self)


class RunnerError(Exception):
    """A remote operation failed: tool, git, restarted, timeout, or internal. `shown` is what may be said of it outside
    the log, as with `projects.GitError`: an error of kind git without it counts as git's own text. A runner sent it,
    so it counts only as a text, and is cleaned and cut like any other."""

    def __init__(self, message: str, kind: str = "internal", status: int = 409, shown: object = ""):
        super().__init__(message)
        self.kind = kind
        self.status = status
        if isinstance(shown, str) and shown:
            self.shown = projects.clean(shown)
        elif kind == "git":
            self.shown = projects.GitError("").shown
        elif late := _COMMAND.match(message):
            self.shown = projects.shown(subprocess.TimeoutExpired("", 0) if late[1] == "TimeoutExpired"
                                        else subprocess.SubprocessError())
        else:
            self.shown = projects.clean(message)


class RemoteWorkspace:
    """Marker for a workspace whose calls run remotely rather than on the tower."""


class NoRunnerHub:
    """Local-only stand-in when the runners package is absent or uninstalled."""

    def __init__(self):
        self.state = {}

    def status(self):
        return []

    def online(self, name):
        return False

    def startup_grace(self):
        return 0

    def close(self):
        pass

    async def wait_online(self, name):
        raise RunnerOffline("runners module is unavailable")

    async def call(self, name, op, params, **kwargs):
        raise RunnerOffline("runners module is unavailable")

    def sandbox(self, target, sid):
        raise RunnerOffline("runners module is unavailable")

    def workspace(self, target, sid, context_tokens, **kwargs):
        raise RunnerOffline("runners module is unavailable")
