"""A fake Docker engine for the sandbox tests: containers and networks with full IDs and names, answering the `docker`
commands the sandbox, the maintenance sweep and the network migration send, the way Engine 29 answers them.

- A container is created stopped (`created`) with the network it was given, which Docker keeps as `NetworkMode` and
  shows with an empty network ID until the first start. `start` joins it to that network: by the endpoint's network ID
  once it has one, by name before (as Docker does). `stop` and `kill` leave it `exited` and keep the network ID.
- Networks answer to their name or their ID; containers to their name or their full ID. Every start, exec, stop,
  kill, rm and network connect or disconnect that names a session container (label `agent-harness.session`) by
  anything but its full ID is recorded in `by_name`, so a test can assert there are none.
- `hook(args)` may answer any command first (a tuple), or return None to let the engine answer it. `exec_result`
  answers each exec (default exit 0, "ok"). `version` is the server version, "" for an unreachable daemon.
- Each container shows the workspace bind mount it was created with; one added with `add_container` shows the
  workspace `make()` mounts unless given another.
- `clock()` is the engine's own clock in nanoseconds (default the host's); a network shows when it was created by it,
  as Docker does (`Created`, RFC 3339 with nanoseconds).

Use `install(monkeypatch)` to put it in place of `harness.sandbox.run_cmd` with a real install's networks."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import time
from pathlib import Path

from harness import sandbox
from harness.config import SandboxConfig

PROXY = "harness-egress-sandbox"
SESSION = sandbox.SESSION_LABEL
LIFECYCLE = {"start", "exec", "stop", "kill", "rm", "restart"}
SANDBOX_NET_OPTIONS = {"com.docker.network.bridge.enable_icc": "false",
                       **{o.split("=", 1)[0]: o.split("=", 1)[1] for o in sandbox.NO_HOST_ADDRESS}}
ISOLATED_KEY = sandbox.NO_HOST_ADDRESS[0].split("=", 1)[0]


def full_id(seed: str) -> str:
    """A 64-hex Docker ID, stable for `seed`."""
    return hashlib.sha256(seed.encode()).hexdigest()


class FakeEngine:
    def __init__(self):
        self.networks: dict[str, dict] = {}     # id -> name, internal, options, labels, driver, gateway
        self.containers: dict[str, dict] = {}   # id -> name, labels, state, mode, nets {name: network id or ""}
        self.calls: list[list[str]] = []
        self.execs: list[dict] = []             # container id, name, env options, command, networks (names)
        self.by_name: list[list[str]] = []      # lifecycle calls that named a session container other than by ID
        self.version = "29.7.1"
        self.hook = None
        self.exec_result = None                 # args -> (code, out, err), or None for (0, "ok", "")
        self.busy: set[str] = set()             # container IDs with a command running (`.ExecIDs` not null)
        self.clock = time.time_ns               # the engine's clock, which need not be the host's
        self._serial = itertools.count(1)

    # -- building state --------------------------------------------------------------------------------------------

    def add_network(self, name: str, *, internal: bool = True, options: dict | None = None, labels: dict | None = None,
                    driver: str = "bridge", gateway: str | None = None, net_id: str | None = None) -> str:
        nid = net_id or full_id(f"network {name} {next(self._serial)}")
        options = dict(options or {})
        if gateway is None:
            gateway = "" if options.get(ISOLATED_KEY) == "isolated" else "172.30.0.1"
        self.networks[nid] = {"name": name, "internal": internal, "options": options, "labels": dict(labels or {}),
                              "driver": driver, "gateway": gateway, "created": self.clock()}
        return nid

    def add_container(self, name: str, network: str, *, state: str = "running", labels: dict | None = None,
                      mode: str | None = None, workspace: str | None = None) -> str:
        """A container that already exists (created by someone else, or by an older release), on network `network`
        (a name), running or stopped, with `workspace` (default: the one `make()` mounts) bound at /workspace."""
        cid = full_id(f"container {name} {next(self._serial)}")
        nid = self.net(network)
        self.containers[cid] = {"name": name, "labels": dict(labels or {}), "state": state, "mode": mode or network,
                                "nets": {network: nid if state != "created" else ""}, "image": "",
                                "endpoints": {nid} if state == "running" else set(),
                                "workspace": str(Path(".").resolve()) if workspace is None else workspace}
        return cid

    # -- lookups ---------------------------------------------------------------------------------------------------

    def net(self, ref: str) -> str | None:
        """A network's ID from its name or ID."""
        if ref in self.networks:
            return ref
        return next((nid for nid, n in self.networks.items() if n["name"] == ref), None)

    def ctr(self, ref: str) -> str | None:
        """A container's ID from its full ID or its name."""
        if ref in self.containers:
            return ref
        return next((cid for cid, c in self.containers.items() if c["name"] == ref), None)

    def named(self, name: str) -> str | None:
        return self.net(name)

    def members(self, nid: str) -> set[str]:
        """IDs of the containers with an endpoint on the network (running ones)."""
        return {cid for cid, c in self.containers.items() if nid in c["endpoints"]}

    def attachments(self, cid: str) -> set[str]:
        """Names of the networks the container has an endpoint on."""
        return {self.networks[nid]["name"] for nid in self.containers[cid]["endpoints"]}

    def configured(self, cid: str) -> set[str]:
        """Names of the networks Docker shows for the container, running or stopped."""
        return set(self.containers[cid]["nets"])

    def session_containers(self, session: str = "s1") -> list[str]:
        return [cid for cid, c in self.containers.items() if c["labels"].get(sandbox.SANDBOX_LABEL) == session]

    def current(self, session: str = "s1") -> str:
        found = self.session_containers(session)
        assert len(found) == 1, found
        return found[0]

    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls]

    # -- the CLI ---------------------------------------------------------------------------------------------------

    async def __call__(self, args, timeout=60, input_=None, env=None, drain=0, finished=None, **kw):
        """As run_cmd: `finished` is set once the client is gone, which here is when the call returns or is
        cancelled, unless `outlives(args)` says a cancelled client keeps running."""
        args = list(args)
        self.calls.append(args)
        try:
            await asyncio.sleep(0)
            if self.hook is not None:
                answer = self.hook(args)
                if asyncio.iscoroutine(answer):
                    answer = await answer
                if answer is not None:
                    return answer
            return await self.answer(args)
        except asyncio.CancelledError:
            if finished is not None and self.outlives(args):
                finished = None
            raise
        finally:
            if finished is not None:
                finished.set()

    def outlives(self, args: list[str]) -> bool:
        """A test sets this to keep a cancelled client 'running' (its `finished` never set)."""
        return False

    def _note_ref(self, args: list[str], ref: str) -> None:
        cid = self.ctr(ref)
        if cid is not None and ref != cid and SESSION in self.containers[cid]["labels"]:
            self.by_name.append(args)

    async def answer(self, args: list[str]):
        verb = args[1]
        if verb == "version":
            return (0, self.version, "") if self.version else (1, "", "Cannot connect to the Docker daemon")
        if verb == "network":
            return self._network(args[2], args[3:], args)
        if verb == "container" and args[2] == "inspect":
            return self._inspect(args[3:])
        if verb == "ps":
            return self._ps(args[2:])
        if verb == "create":
            return self._create(args[2:])
        if verb == "exec":
            ref = args[args.index("-w") + 2]
            self._note_ref(args, ref)
            cid = self.ctr(ref)
            if cid is None:
                return 1, "", f"Error response from daemon: No such container: {ref}"
            c = self.containers[cid]
            if c["state"] != "running":
                return 1, "", f"Error response from daemon: container {cid} is not running"
            self.execs.append({"container": cid, "name": c["name"], "env": args[2:args.index("-w")],
                               "command": args[-1], "networks": self.attachments(cid)})
            return self.exec_result(args) if self.exec_result else (0, "ok", "")
        if verb in LIFECYCLE:
            ref = args[-1]
            self._note_ref(args, ref)
            cid = self.ctr(ref)
            if cid is None:
                return 1, "", f"Error response from daemon: No such container: {ref}"
            return getattr(self, f"_{verb}")(cid)
        raise AssertionError(f"unexpected docker command {args}")

    def _start(self, cid: str):
        c = self.containers[cid]
        if c["labels"].get(sandbox.SANDBOX_LABEL) and c["state"] != "created":
            raise AssertionError("a session container is started once, fresh from its image, never again")
        if c["state"] == "running":
            return 0, cid, ""
        joined = set()
        for name, nid in list(c["nets"].items()):
            found = nid if nid in self.networks else (self.net(name) if not nid else None)
            if found is None:
                return 1, "", f"Error response from daemon: network {nid or name} not found"
            c["nets"].pop(name)
            c["nets"][self.networks[found]["name"]] = found
            joined.add(found)
        c["state"], c["endpoints"] = "running", joined
        return 0, cid, ""

    def _stop(self, cid: str):
        c = self.containers[cid]
        c["state"], c["endpoints"] = ("exited" if c["state"] != "created" else "created"), set()
        return 0, cid, ""

    def _kill(self, cid: str):
        c = self.containers[cid]
        if c["state"] != "running":
            return 1, "", f"Error response from daemon: container {cid} is not running"
        return self._stop(cid)

    def _rm(self, cid: str):
        self.containers.pop(cid)
        self.busy.discard(cid)
        return 0, cid, ""

    def _restart(self, cid: str):
        raise AssertionError("docker restart is never used")

    def _create(self, rest: list[str]):
        name = rest[rest.index("--name") + 1]
        if any(c["name"] == name for c in self.containers.values()):
            return 1, "", f'Error response from daemon: Conflict. The container name "/{name}" is already in use'
        mode = rest[rest.index("--network") + 1]
        nid = self.net(mode)
        if nid is None:
            return 1, "", f"Error response from daemon: network {mode} not found"
        labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "--label")
        mounts = [dict(part.split("=", 1) for part in rest[i + 1].split(",")) for i, a in enumerate(rest) if a == "--mount"]
        workspace = next((m["source"] for m in mounts if m.get("target") == "/workspace"), "")
        cid = full_id(f"container {name} {next(self._serial)}")
        self.containers[cid] = {"name": name, "labels": labels, "state": "created", "mode": mode,
                                "nets": {self.networks[nid]["name"]: ""}, "endpoints": set(), "image": "",
                                "args": rest, "workspace": workspace}
        return 0, cid + "\n", ""

    def container_json(self, cid: str) -> dict:
        c = self.containers[cid]
        return {"Id": cid, "Name": f"/{c['name']}",
                "State": {"Status": c["state"], "Running": c["state"] == "running"},
                "Config": {"Labels": dict(c["labels"])}, "HostConfig": {"NetworkMode": c["mode"]},
                "Mounts": [{"Type": "bind", "Source": c["workspace"], "Destination": "/workspace"}] if c["workspace"] else [],
                "NetworkSettings": {"Networks": {name: {"NetworkID": nid} for name, nid in c["nets"].items()}}}

    def _inspect(self, rest: list[str]):
        ref = rest[-1]
        cid = self.ctr(ref)
        if cid is None:
            return 1, "[]", f"Error response from daemon: No such container: {ref}"
        if rest[0] == "-f":
            fmt = rest[1]
            c = self.containers[cid]
            if "ExecIDs" in fmt:
                return 0, f"{'[\"e1\"]' if cid in self.busy else 'null'} /{c['name']} {c['labels'].get(SESSION, '')}", ""
            if fmt == "{{.Id}}":
                return 0, cid, ""
            raise AssertionError(fmt)
        return 0, json.dumps([self.container_json(cid)]), ""

    def _ps(self, rest: list[str]):
        filters = [rest[i + 1] for i, a in enumerate(rest) if a == "--filter"]
        found = list(self.containers)
        for f in filters:
            key, _, value = f.partition("=")
            if key == "label":
                k, has, v = value.partition("=")
                found = [cid for cid in found if k in self.containers[cid]["labels"]
                         and (not has or self.containers[cid]["labels"][k] == v)]
            elif key == "network":
                nid = self.net(value)
                found = [cid for cid in found if nid is not None and (nid in self.containers[cid]["nets"].values()
                         or (self.networks[nid]["name"] in self.containers[cid]["nets"]))]
            else:
                raise AssertionError(f)
        fmt = rest[rest.index("--format") + 1]
        if fmt == "{{.ID}}":
            return 0, "\n".join(found), ""
        if fmt == "{{json .}}":
            return 0, "\n".join(json.dumps({
                "ID": cid if "--no-trunc" in rest else cid[:12], "Names": self.containers[cid]["name"],
                "State": self.containers[cid]["state"],
                "Labels": ",".join(f"{k}={v}" for k, v in self.containers[cid]["labels"].items())}) for cid in found), ""
        if fmt.startswith("{{.Names}}"):
            return 0, "\n".join(f"{self.containers[cid]['name']}\t{self.containers[cid]['state']}\t0B"
                                for cid in found), ""
        raise AssertionError(fmt)

    def network_json(self, nid: str) -> dict:
        n = self.networks[nid]
        seconds, nanos = divmod(n["created"], 10**9)
        created = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + f".{nanos:09d}Z"
        return {"Name": n["name"], "Id": nid, "Created": created, "Driver": n["driver"], "Internal": n["internal"],
                "Options": dict(n["options"]), "Labels": dict(n["labels"]),
                "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", **({"Gateway": n["gateway"]} if n["gateway"] else {})}]},
                "Containers": {cid: {"Name": self.containers[cid]["name"]} for cid in sorted(self.members(nid))}}

    def _network(self, verb: str, rest: list[str], args: list[str]):
        if verb == "ls":
            if "--filter" in rest:
                key, _, value = rest[rest.index("--filter") + 1].partition("=")
                assert key == "label", rest
                found = [nid for nid, n in self.networks.items() if value in n["labels"]]
                return 0, "\n".join(f"{nid} {self.networks[nid]['name']}" for nid in found), ""
            return 0, "\n".join(n["name"] for n in self.networks.values()), ""
        if verb == "create":
            name = rest[-1]
            if self.net(name) is not None:
                return 1, "", f"Error response from daemon: network with name {name} already exists"
            options = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "-o")
            labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "--label")
            nid = self.add_network(name, internal="--internal" in rest, options=options, labels=labels)
            return 0, nid + "\n", ""
        if verb == "inspect":
            assert "-f" not in rest, rest
            nid = self.net(rest[-1])
            if nid is None:
                return 1, "[]", f"Error response from daemon: network {rest[-1]} not found"
            return 0, json.dumps([self.network_json(nid)]), ""
        if verb in ("connect", "disconnect"):
            net_ref, ref = rest[-2], rest[-1]
            self._note_ref(args, ref)
            nid, cid = self.net(net_ref), self.ctr(ref)
            if nid is None:
                return 1, "", f"Error response from daemon: network {net_ref} not found"
            if cid is None:
                return 1, "", f"Error response from daemon: No such container: {ref}"
            c, name = self.containers[cid], self.networks[nid]["name"]
            if verb == "connect":
                if nid in c["endpoints"]:
                    return 1, "", f"Error response from daemon: endpoint with name {c['name']} already exists in network {name}"
                c["nets"][name] = nid
                if c["state"] == "running":
                    c["endpoints"].add(nid)
                return 0, "", ""
            c["endpoints"].discard(nid)
            c["nets"].pop(name, None)
            return 0, "", ""
        if verb == "rm":
            nid = self.net(rest[-1])
            if nid is None:
                return 1, "", f"Error response from daemon: network {rest[-1]} not found"
            if self.members(nid):
                return 1, "", f"Error response from daemon: error while removing network: network {rest[-1]} has active endpoints"
            self.networks.pop(nid)
            return 0, rest[-1], ""
        raise AssertionError(verb)


def install(monkeypatch, engine: FakeEngine | None = None, cfg: SandboxConfig | None = None) -> FakeEngine:
    """Put `engine` in place of run_cmd with the networks of a real install: the sandbox network as the harness
    creates it, the proxies' networks and the running proxy container."""
    engine = engine or FakeEngine()
    cfg = cfg or SandboxConfig()
    engine.add_network(cfg.egress_network, internal=False, options={"com.docker.network.bridge.enable_icc": "false"})
    engine.add_network(cfg.proxy_network, options=dict(SANDBOX_NET_OPTIONS),   # as ops/egress/compose.yaml makes it
                       labels={"com.docker.compose.project": "harness-egress",
                               "com.docker.compose.network": cfg.proxy_network})
    engine.add_network(cfg.network, options=dict(SANDBOX_NET_OPTIONS),
                       labels={sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE})
    engine.add_container(PROXY, cfg.egress_network)
    monkeypatch.setattr(sandbox, "run_cmd", engine)
    monkeypatch.setattr(sandbox, "_networks_checked", {})
    monkeypatch.setattr(sandbox, "_engine_checked", False)
    return engine


def make(session: str = "s1", **kw) -> sandbox.Sandbox:
    return sandbox.Sandbox(session, Path("."), kw.pop("cfg", None) or SandboxConfig(), **kw)
