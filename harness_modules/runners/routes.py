"""Runner transport, pairing and Mac client downloads at their original URLs."""
import logging
import unicodedata

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

from harness.modules import (BodyList, HarnessError, RouteTable, documented, response_docs, manager as mgr, runtime,
                             require_admin, log_safe, compat, API_VERSION, credential_audit,
                             refuse_hub_owner_key, repo_file, body_limit, unusable, JSON_BODY_BYTES,
                             UNAUTHENTICATED_BODY_BYTES)

from .store import RunnerPairingStore

log = logging.getLogger("harness.runners")
RUNNER_BODY_LIMIT = compat.RUNNER_RESULT_BYTES
PAIRING_TTL_SECONDS = 10 * 60
INFO_LEVELS = 32              # a runner sends two: `info` itself and its last update
WORKSPACES_CHARS = 1024       # macOS's longest path
# Control characters, line and paragraph separators, and half surrogate pairs.
NOT_IN_A_LINE = {"Cc", "Zl", "Zp", "Cs"}
owner_routes = RouteTable()
public_routes = RouteTable()


def _folder(value: object) -> bool:
    """Whether a runner's workspace folder can go into a session's prompt: one line, no longer than a path. Any other
    character is kept, also one that isn't seen or that turns the direction of text: the files are in the folder of
    exactly that name."""
    return (isinstance(value, str) and 0 < len(value) <= WORKSPACES_CHARS
            and not any(unicodedata.category(character) in NOT_IN_A_LINE for character in value))


# The fields of `info` the server itself uses, with what it can use; all others are only shown.
INFO_FIELDS = {
    "free_gb": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "workspaces": _folder,
    "last_update": lambda value: value is None or isinstance(value, dict),
}


class RunnerPoll(BaseModel):
    instance: str = Field(max_length=200)
    inflight: BodyList[str] = []
    info: dict = {}

    @field_validator("info")
    @classmethod
    def _info_the_pages_can_show(cls, value: dict) -> dict:
        """What a runner says about itself is checked here once, for every page and session that uses it. A field the
        server can't use is left out rather than refused: a runner that can't poll can't be updated either."""
        problem = unusable(value, INFO_LEVELS)
        if problem:
            raise ValueError(f"info {problem}")
        return {key: item for key, item in value.items() if key not in INFO_FIELDS or INFO_FIELDS[key](item)}


class RunnerResult(BaseModel):
    id: str
    ok: bool
    value: object = None
    error: str = ""
    kind: str = "internal"
    shown: str = ""


class RunnerPairingCodeRequest(BaseModel):
    name: str = Field(default="Agent Harness for Mac", min_length=1, max_length=60)
    runner: str = Field(default="macbook", min_length=1, max_length=60)
    ttl_seconds: int = Field(default=PAIRING_TTL_SECONDS, ge=60, le=PAIRING_TTL_SECONDS)


class RunnerPairRequest(BaseModel):
    code: str = Field(min_length=8, max_length=200)


class RunnerPairResponse(BaseModel):
    server: str
    owner_token: str
    owner_key: dict
    runner: dict
    api_version: str


# runners (the MacBook): outbound long-polling, authenticated with a per-runner bearer token
def runner_auth(request: Request, name: str):
    """The manager, if the bearer is this runner's token. Every other caller gets one answer and one log line, whether
    or not a runner has that name, so a refusal does not tell which names exist."""
    m = mgr(request)
    authorized = m.hub.authorized(name, request.headers.get("authorization"))
    runner = m.hub.state.get(name)
    if runner is None or not authorized:
        # The configured name, never the URL's copy of it; the client address can come from proxy headers.
        log.warning("refused %s request from %s", f"runner {runner.name}" if runner else "unknown runner",
                    log_safe(request.client.host if request.client else "?"))
        raise HarnessError(404, "unknown runner")
    return m


def runner_poll_limit(request: Request) -> int:
    """The poll route's body limit, the default one, given only to the runner itself: any other caller is refused
    here, before a byte of the body is read."""
    runner_auth(request, request.path_params["name"])
    return JSON_BODY_BYTES


def runner_result_limit(request: Request) -> int:
    """The results route's body limit, given only to the runner itself, as for a poll."""
    runner_auth(request, request.path_params["name"])
    return RUNNER_BODY_LIMIT


@owner_routes.get("/runners", responses=documented(list[response_docs.RunnerResponse]))
async def runners(request: Request):
    """List each runner's presence, compatibility, pending requests, and whether remote update is supported."""
    return mgr(request).hub.status()


@owner_routes.post("/runners/{name}/poll")
@body_limit(runner_poll_limit)  # checks the token first
async def runner_poll(name: str, body: RunnerPoll, request: Request):
    """Long-poll for requests queued to this runner; returns when work arrives or the hold ends."""
    m = runner_auth(request, name)  # again: the token may have changed while the body arrived
    return await m.hub.poll(name, body.instance, body.inflight, body.info)


@owner_routes.post("/runners/{name}/results")
@body_limit(runner_result_limit)  # checks the token first; then counted while the result streams in
async def runner_result(name: str, body: RunnerResult, request: Request):
    """Report one request's result; accepted is false if it is no longer pending, and 413 for results over 16 MiB."""
    m = runner_auth(request, name)  # again: the token may have changed while the body arrived
    return {"accepted": m.hub.result(name, body.id, body.ok, body.value, body.error, body.kind, body.shown)}


@owner_routes.post("/runners/{name}/update", responses=documented(response_docs.RunnerUpdateResult))
async def runner_update(name: str, request: Request):
    """Ask an online Mac runner to update itself and wait for the outcome; 409 if offline, too old, or failed."""
    m = mgr(request)
    require_admin(request, mgr)
    if name not in m.hub.state:
        raise HarnessError(404, "unknown runner")
    state = m.hub.state[name]
    protocol = state.info.get("protocol")
    public = m.cfg.public_url or str(request.base_url).rstrip("/")
    fallback = (f"Run `harness update` on the Mac. If that command is unavailable, run "
                f"`curl -fsSL {public}/mac-client/install.sh | bash -s -- --server {public}`.")
    if not m.hub.online(name):
        raise HarnessError(409, f"runner is offline. {fallback}")
    try:
        remote_update_supported = 2 <= int(protocol) <= compat.PROTOCOLS["runner"]["max"]
    except (TypeError, ValueError):
        remote_update_supported = False
    if not remote_update_supported:
        raise HarnessError(409, f"runner is too old for remote update. {fallback}")
    try:
        return await m.hub.call(name, "update_client", {}, timeout=300, wait_if_offline=False)
    except Exception as exc:
        raise HarnessError(409, f"Mac client update failed: {exc}. {fallback}") from exc


@owner_routes.get("/runner-pairing-codes")
async def runner_pairing_codes(request: Request):
    """Owner view. Native pairing codes and runner tokens are never included."""
    return RunnerPairingStore(mgr(request).db).list_runner_pairing_codes()


@owner_routes.post("/runner-pairing-codes", status_code=201)
async def create_runner_pairing_code(body: RunnerPairingCodeRequest, request: Request):
    """Create a one-time Mac pairing code, returned only in this response, that expires after its lifetime."""
    name = body.name.strip()
    runner = body.runner.strip()
    if not name or not runner:
        raise HarnessError(400, "name and runner are required")
    m = mgr(request)
    rt = runtime(request, "runners")
    ctx = credential_audit.request_context(request, m)
    await refuse_hub_owner_key(m, ctx, "runner_pairing.create", "pairing")  # the code redeems to an owner key
    row, code = rt.create_runner_pairing_code(name, runner, body.ttl_seconds, ctx)
    return JSONResponse({**row, "code": code}, status_code=201,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@owner_routes.delete("/runner-pairing-codes/{pid}", status_code=204)
async def revoke_runner_pairing_code(pid: str, request: Request):
    """Revoke an unused, unexpired pairing code; 404 if no such code is active."""
    m = mgr(request)
    if not runtime(request, "runners").revoke_runner_pairing_code(
            pid, credential_audit.request_context(request, m)):
        raise HarnessError(404, "no such active runner pairing code")


@public_routes.post("/api/v1/runner-pair", status_code=201, response_model=RunnerPairResponse)
@body_limit(UNAUTHENTICATED_BODY_BYTES)
async def pair_runner(body: RunnerPairRequest, request: Request):
    """Redeem an owner-approved native Mac code without browser-origin authority."""
    paired, error = runtime(request, "runners").redeem_runner_pairing_code(body.code, str(request.base_url))
    if paired is None:
        raise HarnessError(400, error)
    return JSONResponse({**paired, "api_version": API_VERSION}, status_code=201,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@public_routes.get("/mac-client/install.sh", include_in_schema=False)
async def mac_client_installer():
    """Serve the shell script that installs the Mac client."""
    return FileResponse(repo_file(__package__, "macrunner/install.sh"),
                        media_type="text/x-shellscript", headers={"Cache-Control": "no-cache"})


@public_routes.get("/mac-client/package.tar.gz", include_in_schema=False)
async def mac_client_package():
    """Return the gzip tarball of the Mac client runtime, built once and cached in memory."""
    from .mac_client import package_bytes
    return Response(package_bytes(), media_type="application/gzip", headers={
        "Content-Disposition": 'attachment; filename="agent-harness-mac.tar.gz"',
        "Cache-Control": "no-cache",
    })


@public_routes.get("/mac-client/manifest.json", include_in_schema=False)
async def mac_client_manifest():
    """Describe the Mac client package: version, protocol numbers, size, and sha256."""
    from .mac_client import package_manifest
    return JSONResponse(package_manifest(), headers={"Cache-Control": "no-cache"})
