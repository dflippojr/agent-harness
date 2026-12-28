import hashlib
import os
import re
import shutil
import tempfile
import time
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest

# Imported before any harness module: the import points XDG_DATA_HOME at this run's temp dir (#1057).
import stray_drive_guard  # noqa: F401 - the import itself sets XDG_DATA_HOME
import response_model_capture

# Every reply of a route with a documentation-only response model must match it (#1015). Installed before the
# Server's modules are imported, so every route FastAPI builds gets the check.
response_model_capture.install()

from harness import backend_state, cli_domains, manager as manager_mod, metrics, sandbox, secret_scan, stables_shell
from harness.fileops import grant_tree_owner_access
from harness.policy_checks import PolicyChecks
from harness_modules.local_model import service as gpu_guard
from harness_modules.local_model.warmup import READY, ModelWarmer
from leftover_objects import collector_waits, left_behind  # noqa: F401 - fixtures
from stray_drive_guard import pytest_sessionfinish  # noqa: F401 - pytest finds this hook by name
from suite_timing import pytest_runtest_logreport, pytest_terminal_summary  # noqa: F401 - likewise
import shared_setup
import sse_event_capture

# Every event the Server emits during a test must match its documented SSE schema (#1014).
sse_event_capture.install()


def _report_event_problems(where: str) -> None:
    found, sse_event_capture.problems[:] = list(sse_event_capture.problems), []
    if found:
        pytest.fail(f"{where}:\n" + "\n".join(found[:5])
                    + (f"\n... and {len(found) - 5} more" if len(found) > 5 else ""), pytrace=False)


@pytest.fixture(autouse=True)
def emitted_events_match_schema():
    """Fails a test for every off-schema event since the last check: its own, and any a module- or session-scoped
    fixture emitted while setting up for it (those run before this fixture, so nothing is cleared here)."""
    yield
    _report_event_problems("events emitted by this test or the fixtures set up for it")


@pytest.fixture(scope="session", autouse=True)
def emitted_events_match_schema_at_the_end():
    """What a fixture's teardown emits after the last test still fails the run."""
    yield
    _report_event_problems("events emitted after the last test (a fixture's teardown)")


def _report_response_problems(where: str) -> None:
    found, response_model_capture.problems[:] = list(response_model_capture.problems), []
    if found:
        pytest.fail(f"{where}:\n" + "\n".join(found[:5])
                    + (f"\n... and {len(found) - 5} more" if len(found) > 5 else ""), pytrace=False)


@pytest.fixture(autouse=True)
def responses_match_documented_models():
    """Fails a test for every reply since the last check that contradicts its route's documented model: its own, and
    any a module- or session-scoped fixture got while setting up for it (nothing is cleared here)."""
    yield
    _report_response_problems("replies that contradict their documented response model")


@pytest.fixture(scope="session", autouse=True)
def responses_match_documented_models_at_the_end():
    """A reply a fixture's teardown gets after the last test still fails the run."""
    yield
    _report_response_problems("replies after the last test (a fixture's teardown) that contradict their model")


# Stables lives in its own repository (#334). The Server's tests serve a stand-in shell instead of whatever copy the
# machine has (tests/fixtures/stables_shell/README.md); tests that need no shell set the variable themselves.
STABLES_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "stables_shell" / "public"
os.environ[stables_shell.ENV] = str(STABLES_FIXTURE)


def isolate_local_supervision(monkeypatch, flag_dir):
    """Supervision tests use temporary flags and fake hardware/process readings only."""
    import psutil
    from types import SimpleNamespace
    from harness_modules.local_model import resources

    original_init = gpu_guard.ServerControl.__init__

    def init(self, cfg, model):
        original_init(self, cfg, model)
        if str(self.flag).replace('\\', '/').lower().startswith('c:/ai/'):
            self.flag = flag_dir / 'llama-server.paused'

    async def fake_command(*args, **kwargs):
        return 0, '', ''

    original_run = resources._run

    def run(args, timeout=5):
        if args[0] == 'nvidia-smi':
            return None
        return original_run(args, timeout)

    monkeypatch.setattr(gpu_guard.ServerControl, '__init__', init)
    monkeypatch.setattr(gpu_guard, 'run_cmd', fake_command)
    monkeypatch.setattr(psutil, 'process_iter', lambda *args, **kwargs: iter(()))
    monkeypatch.setattr(psutil, 'net_connections', lambda *args, **kwargs: [])  # a park never signals a real server
    monkeypatch.setattr(psutil, 'virtual_memory', lambda: SimpleNamespace(available=64 * 1024**3, total=128 * 1024**3))
    monkeypatch.setattr(resources, '_run', run)


@pytest.fixture(autouse=True)
def fresh_sandbox_checks(monkeypatch):
    """The sandbox's once-per-process engine and network checks start over in each test."""
    from harness import sandbox
    monkeypatch.setattr(sandbox, "_engine_checked", False)
    monkeypatch.setattr(sandbox, "_networks_checked", {})


@pytest.fixture(autouse=True)
def isolated_local_supervision(monkeypatch, tmp_path):
    isolate_local_supervision(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def policy_workers_end_with_the_test():
    """Every Manager starts four threads for its policy decisions, and most tests never stop theirs. A few thousand idle
    ones in a worker process slow the tests that measure how long the event loop is held, so the pools a test opened
    are closed after it. A pool of a module-scoped fixture was opened before this one and stays open. Its own patcher,
    so a test's `monkeypatch.undo()` does not drop it; weak references, so a test can still drop a pool."""
    opened: list[weakref.ref[PolicyChecks]] = []
    real_init = PolicyChecks.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        opened.append(weakref.ref(self))

    patcher = pytest.MonkeyPatch()
    patcher.setattr(PolicyChecks, "__init__", init)
    yield
    patcher.undo()
    for ref in opened:
        checks = ref()
        if checks is not None:
            checks.close()


@pytest.fixture(autouse=True)
def writable_tmp_path(tmp_path):
    """Git makes the objects of a repo it creates read-only. Restore owner write under tmp_path at teardown, so pytest
    can clear the basetemp: an entry it can't delete piles up across runs (#754)."""
    yield
    grant_tree_owner_access(tmp_path)


@pytest.fixture(scope="session", autouse=True)
def writable_basetemp(tmp_path_factory):
    """Module- and session-scoped fixtures build their repos under the basetemp, outside any test's tmp_path (#754)."""
    yield
    grant_tree_owner_access(tmp_path_factory.getbasetemp())


# One pinned gitleaks per machine, fetched once and checked against harness/gitleaks/pin.json (issue #263). CI keeps
# the folder in an actions/cache keyed on the pin (#1116): TOOLS_DIR_ENV names the cached folder, and TOOLS_CACHED_ENV
# is the cache step's cache-hit output, so a restored cache makes no request at all.
TOOLS_DIR_ENV = "HARNESS_TEST_TOOLS_DIR"
TOOLS_CACHED_ENV = "HARNESS_TEST_TOOLS_CACHED"
FETCH_ATTEMPTS = 3
_real_download = secret_scan._download


def scanner_tools_dir(environ) -> Path:
    return Path(environ.get(TOOLS_DIR_ENV) or Path(tempfile.gettempdir()) / "agent-harness-test-tools")


SCANNER_TOOLS = scanner_tools_dir(os.environ)

# The setup work that gives every test the same result is done once per process (#1238).
shared_setup.install(SCANNER_TOOLS)


def retrying(fetch, attempts: int = FETCH_ATTEMPTS, sleep=time.sleep):
    """`fetch`, tried up to `attempts` times with a doubling pause; the last failure propagates."""
    def call(url):
        for attempt in range(1, attempts + 1):
            try:
                return fetch(url)
            except Exception:
                if attempt == attempts:
                    raise
                sleep(2 ** attempt)
    return call


def scanner_fetch(environ, download=None, sleep=time.sleep):
    """How the tests may fetch the pinned release: never once CI restored the tools cache, else with a bounded retry."""
    if environ.get(TOOLS_CACHED_ENV) == "true":
        def refuse(url):
            raise RuntimeError(f"the CI cache of the test tools was restored ({TOOLS_CACHED_ENV}), so tests "
                               f"download nothing, yet {url} was requested")
        return refuse
    return retrying(download or _real_download, sleep=sleep)


def archive_fetch(tools: Path, fetch):
    """A fetch that serves the release archive kept in `tools`, and keeps a downloaded one there once it matches the
    pin, so the archive is fetched at most once and the CI cache holds it beside the binary."""
    asset = secret_scan.PIN["assets"][secret_scan.asset_key()]
    kept = Path(tools) / asset["name"]

    def call(url):
        if kept.exists():
            return kept.read_bytes()
        data = fetch(url)
        if hashlib.sha256(data).hexdigest() == asset["sha256"]:
            kept.parent.mkdir(parents=True, exist_ok=True)
            part = kept.with_name(f"{kept.name}.{os.getpid()}.part")
            part.write_bytes(data)
            os.replace(part, kept)
        return data
    return call


def pinned_scanner_problem() -> str:
    """Install the pinned gitleaks into SCANNER_TOOLS unless it is there; '' or the scanner's error. A fresh install
    keeps the archive too, so a cache saved from any job serves the daemon-start tests without a request."""
    return secret_scan.Scanner(SCANNER_TOOLS).ensure(fetch=archive_fetch(SCANNER_TOOLS, scanner_fetch(os.environ)))


BOOTSTRAP_OK = "ok"
BOOTSTRAP_RESULT = "agent_harness_gitleaks_bootstrap"  # config attribute and xdist workerinput key: the result file


def bootstrap_problem(result: Path) -> str:
    """'' or the error of this run's one bootstrap, read from its result file. Never fetches: a worker with no
    readable result reports that instead of downloading on its own."""
    try:
        text = Path(result).read_text(encoding="utf-8").strip()
    except OSError as e:
        return f"the run's gitleaks bootstrap left no readable result at {result}: {type(e).__name__}: {e}"
    return secret_scan.Scanner(SCANNER_TOOLS).problem() if text == BOOTSTRAP_OK else text


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    """Fetch once per run: on the xdist controller before any worker starts. The result (ok, or the error) goes to a
    file of this run in the tools dir, which the workers read instead of fetching again."""
    config = session.config
    if hasattr(config, "workerinput"):
        return
    problem = pinned_scanner_problem()
    result = SCANNER_TOOLS / f"gitleaks-bootstrap-{os.getpid()}-{time.time_ns()}.txt"
    setattr(config, BOOTSTRAP_RESULT, result)
    try:
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(problem or BOOTSTRAP_OK, encoding="utf-8")
    except OSError:
        pass  # the workers report the missing result, and fetch nothing


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """xdist: each worker learns which result file is this run's, so a file left by another run never counts."""
    result = getattr(node.config, BOOTSTRAP_RESULT, None)
    if result is not None:
        node.workerinput[BOOTSTRAP_RESULT] = str(result)


def pytest_unconfigure(config):
    result = getattr(config, BOOTSTRAP_RESULT, None)
    if result is not None:
        Path(result).unlink(missing_ok=True)


def fresh_metric_values(monkeypatch):
    """Tests read /metrics right after changing the database; the 10 s aggregate cache would hide the change."""
    monkeypatch.setattr(metrics, "CORE_CACHE_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def fresh_metrics(monkeypatch):
    fresh_metric_values(monkeypatch)


def block_real_cli_volumes(monkeypatch):
    """No test reaches the server's hosted-CLI volumes (#371): preparing a domain is a no-op, and a docker call from
    cli_domains that names a standard harness volume fails. Container tests use their own uniquely named volumes."""
    real = cli_domains.run_cmd
    standard = re.compile(r"harness-(auth|login)-|harness-cli-\w+-app-")

    async def guarded(args, *rest, **kwargs):
        if any(standard.search(str(arg)) for arg in args):
            raise AssertionError(f"a test reached a real CLI volume: {args}")
        return await real(args, *rest, **kwargs)

    async def prepare(*_args, **_kwargs):
        return None
    monkeypatch.setattr(cli_domains, "run_cmd", guarded)
    monkeypatch.setattr(cli_domains, "prepare", prepare)
    # The login probe runs `docker run -v <login volume>`, which would also create a missing one.
    monkeypatch.setattr(backend_state, "_probe_subscription", lambda *_args, **_kwargs: False)
    # Nor the server's CLI networks: a backend start finds its network isolated. tests/test_cli_networks.py checks
    # the real check against a fake engine.
    monkeypatch.setattr(sandbox, "cli_network_problem", lambda _network, _setting="": None)


@pytest.fixture(autouse=True)
def no_running_session_containers(monkeypatch):
    """Review asks Docker whether a session container still runs; tests answer "none" without an engine.
    tests/test_secret_scan.py drives the real query (`sandbox._running_session_containers`) against a fake one."""
    async def none_running(_session_id, _install):
        return []
    monkeypatch.setattr(sandbox, "running_session_containers", none_running)


@pytest.fixture(autouse=True)
def no_real_cli_volumes(monkeypatch):
    block_real_cli_volumes(monkeypatch)


@pytest.fixture(autouse=True)
def fresh_cli_route_cache(monkeypatch):
    """backend_state keeps each `kind: cli` route probe for 45 s in a module global. A test that lists backends would
    leave its answer for the next test in the worker process; each test starts and ends with an empty cache."""
    monkeypatch.setattr(backend_state, "_route_cache", {})


def fixed_ram(monkeypatch):
    """The resource guard's RAM check must not depend on how busy the test machine is."""
    gib = 1024 ** 3
    monkeypatch.setattr(gpu_guard, "memory_reading", lambda: {"available": 64 * gib, "total": 128 * gib,
                                                              "commit": 32 * gib, "commit_limit": 160 * gib})


@pytest.fixture(autouse=True)
def plenty_of_ram(monkeypatch):
    fixed_ram(monkeypatch)


PLENTY_FREE_GB = 1024  # 1 TiB: more room than any cleanup.min_free_gb a test sets


class ManagerShutil:
    """What harness.manager sees as `shutil`: disk_usage reports the pinned free space, and every other name is the live
    module's. A test that patches shutil.disk_usage itself does not reach the session guard (#789)."""

    def __init__(self, free_bytes: int):
        self.disk_usage = lambda path: SimpleNamespace(total=free_bytes, used=0, free=free_bytes)

    def __getattr__(self, name):
        return getattr(shutil, name)


def pin_session_free_space(monkeypatch, free_gb: float):
    """Creating a session refuses with 507 when the disk its workspace lands on has less than cleanup.min_free_gb free
    (Manager._check_free_space). The suite must not depend on the free space of the temp filesystem (#789), so only
    harness.manager's name for shutil changes; the real module keeps its disk_usage for the tests that read real usage.
    A test that exercises the refusal pins the low reading it wants."""
    monkeypatch.setattr(manager_mod, "shutil", ManagerShutil(int(free_gb * 2**30)))


@pytest.fixture(autouse=True)
def plenty_of_disk():
    """Its own patcher, so a test's `monkeypatch.undo()` does not drop the pin (#789)."""
    patcher = pytest.MonkeyPatch()
    pin_session_free_space(patcher, PLENTY_FREE_GB)
    yield
    patcher.undo()


def awake_model(monkeypatch):
    """Scripted-model tests have no llama-server to ask whether the model is asleep."""
    async def state(self, model):
        return READY
    monkeypatch.setattr(ModelWarmer, "state", state)


@pytest.fixture(autouse=True)
def model_awake(monkeypatch):
    awake_model(monkeypatch)


@pytest.fixture(scope="session")
def gitleaks_tools(pytestconfig) -> Path:
    """A tools dir holding the pinned gitleaks. Review push/merge fail closed without it. The run's bootstrap
    (pytest_sessionstart) already tried; only a process it didn't run for (no conftest at session start) fetches."""
    result = getattr(pytestconfig, "workerinput", {}).get(BOOTSTRAP_RESULT) or getattr(pytestconfig,
                                                                                         BOOTSTRAP_RESULT, None)
    problem = bootstrap_problem(result) if result is not None else pinned_scanner_problem()
    assert not problem, f"tests need the pinned gitleaks: {problem}"
    return SCANNER_TOOLS


def pin_scanner(monkeypatch, gitleaks_tools):
    """Every Manager scans with the shared pinned binary; no test downloads anything by accident."""
    monkeypatch.setattr(secret_scan, "tools_dir", lambda cfg: gitleaks_tools)

    def no_download(url):
        raise RuntimeError("tests don't download; use the gitleaks_tools fixture")
    monkeypatch.setattr(secret_scan, "_download", no_download)


@pytest.fixture(autouse=True)
def pinned_scanner(monkeypatch, gitleaks_tools):
    pin_scanner(monkeypatch, gitleaks_tools)


def guard_process_signals(monkeypatch):
    """No test may signal pid 0, 1 or -1 for real: killpg(1) and kill(-1) reach every process the user owns, and pid 0
    is pytest's own group (#745). A fake Popen with a small pid must stub the signal call it leads to."""
    def guarded(real, name):
        def call(pid, sig):
            if -1 <= pid <= 1:
                pytest.fail(f"a test called the real os.{name}({pid}, {sig})")
            return real(pid, sig)
        return call

    monkeypatch.setattr(os, "kill", guarded(os.kill, "kill"))
    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", guarded(os.killpg, "killpg"))


@pytest.fixture(autouse=True)
def guarded_process_signals(monkeypatch):
    guard_process_signals(monkeypatch)


@pytest.fixture(scope="module")
def module_isolation(tmp_path_factory, gitleaks_tools):
    """The isolation every test gets from the autouse fixtures above, for a fixture that outlives one test (a
    module-scoped Manager is started before any function-scoped fixture applies)."""
    patcher = pytest.MonkeyPatch()
    isolate_local_supervision(patcher, tmp_path_factory.mktemp("supervision"))
    fresh_metric_values(patcher)
    block_real_cli_volumes(patcher)
    fixed_ram(patcher)
    pin_session_free_space(patcher, PLENTY_FREE_GB)
    awake_model(patcher)
    pin_scanner(patcher, gitleaks_tools)
    guard_process_signals(patcher)
    yield
    patcher.undo()


@pytest.fixture(autouse=True, scope="session")
def local_owner_client():
    """A test client speaks for the owner on this machine: it sends the daemon's local owner token, as the CLI does.
    A test of a caller without it sets `client.local_owner = False`. A request with a Tailscale login gets another
    node's `X-Forwarded-For`, as `tailscale serve` adds; a test without it sets `client.serve_forwarded = False`."""
    from starlette.testclient import TestClient
    from harness import local_owner

    original = TestClient.build_request

    def build_request(self, *args, **kwargs):
        request = original(self, *args, **kwargs)
        # TestClient's synthetic default stands in for the daemon's configured loopback listener. Explicit
        # hosts and custom base URLs are left intact so Host validation tests exercise the real guard.
        manager = getattr(getattr(self.app, "state", None), "manager", None)
        headers = kwargs.get("headers") or {}
        names = headers.keys() if hasattr(headers, "keys") else (key for key, _ in headers)
        if (manager and str(self.base_url).rstrip("/") == "http://testserver"
                and request.url.host == "testserver" and not any(key.lower() == "host" for key in names)
                and "host" not in self.headers):
            request.url = request.url.copy_with(host="127.0.0.1", port=manager.cfg.port)
            request.headers["Host"] = f"127.0.0.1:{manager.cfg.port}"
        # A request with a Tailscale login stands in for `tailscale serve`, which names the calling node.
        if (getattr(self, "serve_forwarded", True) and "tailscale-user-login" in request.headers
                and "x-forwarded-for" not in request.headers):
            request.headers["X-Forwarded-For"] = FAKE_PEER_IP
        token = getattr(manager, "local_owner_token", "")
        # Like the CLI, it sends no local token with another credential; a browser preflight never carries one.
        if (token and getattr(self, "local_owner", True) and local_owner.HEADER not in request.headers
                and "authorization" not in request.headers and request.method != "OPTIONS"):
            request.headers[local_owner.HEADER] = token
        return request

    # Its own patcher, so module-scoped clients get it and a test's `monkeypatch.undo()` keeps it.
    patcher = pytest.MonkeyPatch()
    patcher.setattr(TestClient, "build_request", build_request, raising=False)
    yield
    patcher.undo()


FAKE_TAILSCALE_DIR = Path("C:/Program Files/Tailscale")
FAKE_NODE_IPS = ("100.64.0.1", "fd7a:115c:a1e0::1")  # the daemon host's own Tailscale addresses
FAKE_PEER_IP = "100.64.0.2"  # another tailnet node, which `tailscale serve` names in X-Forwarded-For
FAKE_SERVE_CONFIG = {"TCP": {"443": {"HTTPS": True}},  # `tailscale serve` proxies HTTPS to the daemon
                     "Web": {"tower.example.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8100"}}}}}


def served_by_tailscale(host) -> bool:
    """TestClient puts its URL's host in scope["server"]. A tailnet URL stands in for `tailscale serve`, which connects
    to the daemon's loopback listener."""
    from harness import tailscale_peer
    return tailscale_peer.is_loopback(host) or str(host).endswith(".ts.net")


def fake_tailscaled_check(**overrides):
    """A peer check whose connection table says every peer is the Tailscale service's tailscaled (PID 4242), on a
    node whose Tailscale addresses are FAKE_NODE_IPS."""
    from harness import tailscale_peer
    options = dict(owner=lambda client, server: 4242, exe=lambda pid: str(FAKE_TAILSCALE_DIR / "tailscaled.exe"),
                   dirs=lambda: [FAKE_TAILSCALE_DIR], platform_ok=lambda: True, service=lambda: 4242,
                   child_of=lambda pid, parent: False,
                   tailscale_ips=lambda: FAKE_NODE_IPS, interface_addrs=lambda: ("127.0.0.1", "::1", *FAKE_NODE_IPS),
                   serve=lambda: FAKE_SERVE_CONFIG, server_ok=served_by_tailscale)
    options.update(overrides)
    return tailscale_peer.PeerCheck(**options)


@pytest.fixture(autouse=True, scope="session")
def tailscaled_peer():
    """A test that sends Tailscale identity headers stands in for `tailscale serve`, so its peer is tailscaled.
    Tests of other peers give the manager their own `tailscale_peer.PeerCheck`; none reads the live connection table."""
    from harness import tailscale_peer

    patcher = pytest.MonkeyPatch()  # session-wide, so module-scoped managers get it too
    patcher.setattr(tailscale_peer, "default_check", fake_tailscaled_check)
    yield
    patcher.undo()
