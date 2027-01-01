# Installing Agent Harness

Run AI agents on Windows, Linux, or Apple Silicon macOS and drive them from the `harness` CLI, from apps, or, with the owner's private Stables add-on, from a browser or your phone. Use either a
local model or your own hosted-provider CLI subscriptions. Agents work in Docker sandboxes and ask before risky
actions.

The installer sets up **Agent Harness Server**, which hosts the APIs. **Stables**, the browser client and installable PWA,
is the owner's private add-on. The public installers don't fetch it, and the install works without it: without Stables
the server answers the APIs, the `harness` CLI and the SDK as documented, and `/` returns 404 instead of a web page. An
**Agent Harness App** is a third-party API integration. **Agent Harness for Mac** installs the `harness` command
(**Agent Harness CLI**) and a **Mac Runner** together; the Python library in `sdk/` is **Agent Harness SDK**.

The full local-model profile supports Windows 10/11 and x86-64 Linux with an NVIDIA GPU. Apple Silicon macOS uses
the hosted-provider service profile (Claude, Codex, or Cursor) and does not download a local model.

## Optional Hub at daemon setup

After doctor passes, the daemon installer asks `Install the Hub admin console and link it to this daemon? [Y/n]`
when stdin is a terminal and no Hub flag was supplied. `--with-hub` / `--no-hub` (PowerShell: `-WithHub` / `-NoHub`)
decide without prompting. With redirected stdin, the default is no Hub. Every Hub action is also available through
`harness --help`; see [management-parity.md](management-parity.md). Add the Hub later by rerunning the daemon installer
with `--with-hub` / `-WithHub`. Web and other Apps keep their normal App pairing flow and never make this offer.

On Linux, `install/install.sh` writes the `harness` command to `~/.local/bin/harness`, and says to add that folder to
`PATH` if it is missing. The command runs the CLI with the install's venv, app directory, configuration and port; set
`HARNESS_URL` or `HARNESS_CONFIG_DIR` to point one call elsewhere. With several installs, it runs the last one
installed. The installer keeps an existing `~/.local/bin/harness` it did not write and says so. On macOS the
[Mac client](mac-client.md) provides this command instead.

The Hub distribution is pending #546. Until a release exists, set `HARNESS_HUB_PACKAGE` to the released pip
distribution or `HARNESS_HUB_IMAGE` to the released image; there is no default placeholder package or image.
Use `--hub-package` / `--hub-image` (PowerShell: `-HubPackage` / `-HubImage`) to override those settings.
`--hub-method pip|docker` (`-HubMethod pip|docker`) selects the distribution. Auto uses pip and offers Docker when
running interactively with Docker and an image configured. Pip installs into a separate venv, leaving daemon
dependencies intact. Docker uses host networking to reach the loopback daemon; Docker Desktop must have host
networking enabled. On Unix, rootful Docker uses the installing user's UID/GID; rootless Docker uses container
UID/GID 0, which maps to that host owner, so the private state stays accessible and removable. Rootless Docker
requires Engine 29.5+ for host networking. Older rootless engines and rootful `userns-remap` configurations are
rejected before Hub state is created; use the pip method instead.
The Hub persists its credentials in its own state directory, with no daemon secrets mounted.
That directory is owner-only (including inherited Windows ACLs) before the Hub starts.

The installer registers a per-user Hub service (systemd, launchd, or a Windows logon task), or a Docker container with
a restart policy. It shows the Hub's request ID and match code, runs `harness hub approve <request_id> --match <code>`
on this host, and waits for the Hub to redeem its claim. An existing claim is reported with `harness hub release
--confirm`; the installer never releases it automatically. Missing distributions, launch errors, and claim timeouts
fail the Hub step while leaving the daemon installed. A partially installed Hub remains recorded for cleanup.
`--no-start` / `-NoTasks` defers Hub setup too; start the daemon and rerun without that flag to install and link the Hub.
With startup disabled, doctor uses `--not-started` to check configuration, files, and Docker images while reporting
that live daemon and optional service probes remain to be run after startup. Adding the Hub later uses the preserved
daemon configuration's port.
GPU prerequisites, image files, and model checksums remain checked even when startup is disabled.

`--dry-run` / `-DryRun` prints these steps without prompting, installing, starting services, or approving claims.
Uninstall checks status and runs `harness hub release --confirm` before stopping the daemon. It removes only the Hub
service/container and dedicated venv/state recorded by this installer in `<InstallDir>/hub-install.json`; unrelated
Hub installs remain. A failed release stops uninstall. Uninstall also accepts `--dry-run` / `-DryRun`.
If the daemon is stopped and no installer-owned Hub is recorded, daemon uninstall can continue. A recorded Hub
requires starting the daemon first so its host-only release can complete.
An early failed install with no configuration and no installed Hub can also be cleaned up; an installed Hub still
requires restoring its daemon configuration before release.

**Distribution adapter contract for #546:** the pip module defaults to `harness_hub` (override with
`HARNESS_HUB_MODULE`); the image entrypoint and module accept `--daemon-url`, `--state-dir`, and `--claim-file`.
The Hub itself creates a PKCE claim, atomically publishes only `{"id":"pr-...","match_code":"123456"}` to the fresh
claim file, then redeems the approval and persists its credentials in `--state-dir`. It must reuse those credentials
on service restart. The file must contain no verifier, token, or host approval secret. This adapter is covered with
stub launches; the end-to-end installation test waits on the real release in #546.

## Requirements

| | Minimum | Tested |
| --- | --- | --- |
| GPU | Service: none. Full: NVIDIA, 12 GB VRAM, driver 580+ | RTX 4070 Ti Super 16 GB, driver 616.92 |
| RAM | 16 GB (32 GB for the Qwen model) | 32 GB DDR5 |
| Disk | ~20 GB (gpt-oss) or ~30 GB (Qwen) free | NVMe SSD for models |
| Software | Docker Engine 28.0+ running, Git, curl, tar | Docker 29.7; Docker Desktop on Windows/macOS |

Linux local inference also needs
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
configured for Docker. The installer uses llama.cpp's pinned CUDA container, so a host CUDA compiler is not needed.

Models picked automatically:

- **16 GB VRAM and 32 GB RAM:** Qwen3.6-35B-A3B (Q4, 22 GB; experts partly in RAM). 64K context, ~65 tok/s.
- **12–15 GB VRAM:** gpt-oss-20b (MXFP4, 12 GB, fits on the GPU). 32K context.

Both are Apache 2.0.

## Hosted-provider service profile

The service profile installs Agent Harness Server, the provider CLI image, and provider-specific
egress proxies (every profile also starts the session sandbox's egress proxy).
It skips llama.cpp, model downloads, GPU checks, and every optional integration unless selected:

```powershell
powershell -ExecutionPolicy Bypass -File install\install.ps1 -Profile Service
ops\backends\login.ps1 claude  # repeat for codex or cursor as wanted
```

On Linux or macOS, use `install/install.sh --profile service` and then
`ops/backends/login.sh claude` (or `codex` / `cursor`). Credentials remain in provider-specific Docker volumes on
all platforms. Codex needs one more login per App that uses it (`login.ps1 codex -App <app id>`, or
`login.sh codex --app <app id>`): its credential can't be kept apart from its session history, which stays separate
per App (docs/phase8a-design.md, "Per-domain CLI state").

**Codex and Cursor container profiles.** Codex runs its commands in bubblewrap and Cursor runs its own Linux sandbox,
and both start in new namespaces inside their container. Each container runs under a seccomp profile that is Docker's
default profile (`harness/seccomp/sandbox.json`, pinned in `harness/seccomp/pin.json`) plus only the namespace and
mount calls its sandbox makes. Codex's is `harness/seccomp/cli.json`: user, mount, PID, IPC and network namespaces;
a UTS, cgroup or time namespace is still refused. Cursor's is `harness/seccomp/cursor.json`, the same except that
`unshare` may also create a UTS namespace, which Cursor's sandbox asks for; a cgroup or time namespace is still
refused. Cursor's container also runs with AppArmor unconfined (Codex's keeps Docker's default AppArmor profile). A
Cursor AppArmor profile has to be loaded on each Docker host by its owner, a separate host install step that is not
part of this installer yet.

**Letting an App's end users use their own Claude plan (owner step, #365).** Hosting Claude Code for other people
"requires agreeing to our Commercial Terms of Service" (Anthropic's legal and compliance page). Before an App starts
Claude sign-ins for its end users, confirm: *I have accepted Anthropic's Commercial Terms of Service for hosting
Claude Code, and each end user signs in to the unmodified Claude Code with their own plan.* The harness does not
check this. The API is in `docs/app-api.md` ("End users' own logins").

Docker (Docker Desktop on Windows/macOS) and at least one provider login are the operational minimum. The installer configures Claude, Codex,
and Cursor adapters; an unused provider can remain logged out. Add modules with a PowerShell array, for example
`-EnableModules jobs,backup`. `endpoint`, `images`, `image_edit`, and `gpu_guard` automatically opt into `local_model` and restore
the GPU/model requirements. `image_edit` is a separate ~20 GB Qwen-Image-Edit download; ordinary installs and daemon
upgrades never fetch it. Those weights go in `images.models_dir` (default `C:/AI/comfy-models` on Windows, the same root as
Z-Image/quality). If that directory is missing, the installer uses `<InstallDir>/comfy-models` and writes
`images.models_dir` into the generated config so `python -m harness.doctor` and the daemon look in the same place.
The complete module catalog and security boundary are in
[`service-profile.md`](service-profile.md).

On an existing install, `-Profile Service` writes only `config\profile.yaml`; it preserves `harness.yaml`, local
overrides, paths, and secrets. Run with `-Profile Full` to restore the full profile. With no `-Profile`, upgrades
preserve the existing choice (and use Full for a new install).

## Install on Windows

```powershell
git clone https://github.com/dflippojr/agent-harness
cd agent-harness
powershell -ExecutionPolicy Bypass -File install\install.ps1
```

On Linux/macOS, pull the checkout and rerun `install/install.sh` with the same options. Existing profile and config
are preserved when `--profile auto` (the default) is used.

No administrator rights are needed. The installer:

1. checks Windows, disk, Docker and Git, plus GPU/driver/RAM for a local model;
2. downloads [uv](https://github.com/astral-sh/uv) and creates a Python 3.12 environment;
3. for the full profile, downloads llama.cpp (build b10950, CUDA 13.3) and the model;
4. builds the sandbox image `agent-harness-sandbox:py312`;
5. writes a config to `%LOCALAPPDATA%\agent-harness\config`;
6. registers the Agent Harness Server logon task and, when enabled, the llama-server task, then starts them;
7. runs `python -m harness.doctor`.

Downloads resume if interrupted: run the installer again. Running it again later also repairs an install and keeps your
config (`-Force` rewrites it).

Useful options: `-Profile Service`, `-EnableModules jobs,backup`, `-Model gpt-oss`, `-InstallDir D:\agent-harness`, `-DataDir D:\agents`, `-ModelPath <existing .gguf>`,
`-LlamaDir <existing llama.cpp>`, `-Port 8100`, `-NoTasks`, `-DryRun`. See `Get-Help .\install\install.ps1 -Full`.

Then check the install with **`python -m harness.doctor`**, or request **http://127.0.0.1:8100/health**. The first model load takes a minute or two. With the owner's Stables add-on installed, the browser UI is at **http://127.0.0.1:8100/**.

> **Antivirus:** some engines flag `uv.exe` (Astral's Rust-based Python manager) as suspicious because it's unsigned
> and downloads packages. It's a false positive; allow the `%LOCALAPPDATA%\agent-harness\bin` folder. You can check
> the file against [uv's GitHub release](https://github.com/astral-sh/uv/releases) with `gh attestation verify`.

## Install on Linux with NVIDIA

From an x86-64 Linux checkout:

```bash
git clone https://github.com/dflippojr/agent-harness
cd agent-harness
install/install.sh
```

The default is the full profile. The installer checks `nvidia-smi`, Docker GPU access, disk/RAM, and the Docker
engine; installs a pinned uv/Python environment; downloads the selected resumable GGUF; builds the sandbox; and
registers `systemd --user` services for llama.cpp and Agent Harness Server. llama.cpp runs from the pinned official
`server-cuda-b10830` image with the model mounted read-only and localhost port 8090 served through host networking.

If the Docker GPU check fails, install NVIDIA Container Toolkit and restart Docker before rerunning the installer.
On a headless host, an administrator may need to enable user lingering with `loginctl enable-linger <user>`.

**A host that logs in automatically keeps its GNOME keyring locked** (the tower under GDM autologin). Any Secret
Service call then waits for an unlock prompt that nobody answers, from an ssh session, a user unit or an agent alike:
D-Bus clients find `$XDG_RUNTIME_DIR/bus` even when `DBUS_SESSION_BUS_ADDRESS` is unset. Keep each CLI login in its
own file store at mode 600: gh with `--insecure-storage`, Claude Code's `.credentials.json`, Codex's `auth.json`.
For a single command that might still reach the keyring, cut the bus off:
`DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent timeout 60 <command>`. In a unit, set only the variable,
`Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent`. Bound the run with `TimeoutStartSec=` in a
`Type=oneshot` unit, or with `RuntimeMaxSec=` in any other type (the installer's units are `Type=simple`, which
`TimeoutStartSec=` doesn't limit once started).
Never set it in a profile, `environment.d` or the user manager's environment, because it breaks the whole session
bus. Never use it to store a credential either: the keyring write fails instead of hanging. Don't unlock the keyring
with an empty password or a typed-in secret. Once it is unlocked, every process of that user can read all of it. The
tower's tool-by-tool finding is in agent-ops `docs/tower-keyring.md` (agent-ops#280).

Useful options include `--profile service`, `--enable-modules jobs,backup`, `--model gpt-oss`,
`--install-dir /srv/agent-harness`, `--data-dir /srv/agents`, `--model-path /models/model.gguf`,
`--existing-server http://127.0.0.1:8090`, `--vram-headroom-mib 2048`, `--no-start`, and `--dry-run`. Run
`install/install.sh --help` for the complete list. The installer is idempotent and does not overwrite base config unless
`--force` is passed.

`--vram-headroom-mib N` adds `--fit-target N` to the Qwen arguments in the llama-server unit, so `--fit` leaves N MiB of
VRAM free for Plex transcodes or a Sunshine stream ([`gpu-vram-budget.md`](gpu-vram-budget.md) has the budget). The
default, 0, leaves llama-server's own margin. The installer rewrites the unit on every run, so pass the flag again when
you rerun it. The Windows installer has no such flag.

## Install on Apple Silicon macOS

Install and start Docker Desktop, then run:

```bash
git clone https://github.com/dflippojr/agent-harness
cd agent-harness
install/install.sh
ops/backends/login.sh codex  # or claude / cursor
```

macOS defaults to the service profile and rejects `full`, `local_model`, and modules that require a local model.
It builds the hosted-provider sandbox and egress proxies and registers a per-user launchd agent for Agent Harness
Server. No
Rosetta, local GPU model, or administrator privileges are required. Docker Desktop must be running before hosted
sessions can start.

## Install the Server from wheels (pip)

The installers above remain the way to set up a machine. They choose the service profile first, build the sandbox
and provider images, and register the services. Agent Harness Server is also a pip package, for hosts that manage
their own Python and processes. No package index carries it yet (#334), so build the wheels from a checkout. The
build uses only the standard library and needs no network:

```bash
python scripts/packaging/agent_harness_build.py --out dist
```

`dist/` then holds the core wheel, `agent_harness-<release>-py3-none-any.whl`, and one wheel per optional module,
`agent_harness_module_<name>-<release>-py3-none-any.whl`. The core wheel holds the `harness` package and the SDK as
the `harness_client` module (`from harness_client import Harness`). `pip wheel .` and `pip install .` build the core
wheel alone. [modules.md](modules.md#packaging) explains the split.

Install the core and the modules you want into a virtual environment with Python 3.12 or later:

```bash
python3.12 -m venv ~/.local/share/agent-harness/venv
~/.local/share/agent-harness/venv/bin/pip install dist/agent_harness-*.whl dist/agent_harness_module_jobs-*.whl
```

An installed Server keeps nothing next to its code. Without `--config-dir`, `--data-dir`, `HARNESS_CONFIG_DIR` or
`HARNESS_DATA_DIR`, it uses the directories the installers write: `config/` and `data/` under
`~/.local/share/agent-harness` (`$XDG_DATA_HOME/agent-harness` when that is set), or under
`%LOCALAPPDATA%\agent-harness` on Windows. On a machine that already has an installer-made install, those are that
install's files, so run only one Server on them. Write a service-profile config there and start the Server:

```bash
venv=~/.local/share/agent-harness/venv
$venv/bin/python -m harness.setup_config --profile service --enable-module jobs \
  --config-dir ~/.local/share/agent-harness/config --data-dir ~/.local/share/agent-harness/data \
  --pause-flag ~/.local/share/agent-harness/llama-server.paused
$venv/bin/harness-server      # the daemon on 127.0.0.1:8100; python -m harness also works
$venv/bin/harness --help      # Agent Harness CLI
```

The wheels hold the Server only:

- Hosted sessions run in Docker. The sandbox image, the provider CLI image and the egress proxies are built from a
  checkout (`sandbox/`, `ops/egress/compose.yaml`), as the installers do, and provider logins use
  `ops/backends/login.sh`.
- Stables is served only when `HARNESS_STABLES_DIR` names a copy. An installed Server never looks beside its code.
- The nightly canary runs `bakeoff/`, which only a checkout has. An installed Server turns the canary off and logs why.
- A module wheel requires the core release it was built with. `pip uninstall agent-harness-module-jobs` removes the
  module, as taking its package out of a checkout does.
- Running from a checkout is unchanged (`python -m harness`, the installers, the tower's deploy). `pip install -e .` is
  not supported; run the checkout directly instead.

## Run the Server in Docker

The repository's `Dockerfile` builds an image of Agent Harness Server from the same wheels. It runs the service
profile as an unprivileged account (uid 10001) and keeps its config and data in one volume, `/var/lib/agent-harness`.
It holds no token or config of its own: the container writes its config, and the daemon its local owner token, into
the volume on the first start. Build it from a clean checkout, because the build context is the allowlist in
`.dockerignore`, and an untracked file inside `harness/` would reach the image's wheel:

```bash
docker build -t agent-harness-server .
docker run -d --name agent-harness --restart unless-stopped --network host \
  -v agent-harness:/var/lib/agent-harness agent-harness-server
docker exec agent-harness harness --help   # Agent Harness CLI, with this install's port and local token
```

The first start writes a service-profile config into `/var/lib/agent-harness/config` (`harness.yaml`, `projects.yaml`
and `profile.yaml`). A start that finds one of them missing, as an interrupted first start leaves it, sets the config up
again: it keeps an existing `harness.yaml` and `projects.yaml` and writes `profile.yaml` afresh. Once all three
exist, later starts keep whatever you change there. Everything else the Server keeps by default (data, the image work dir and logs, the memory library
clone) is in the volume too: the image sets `XDG_DATA_HOME=/var/lib`, which makes the volume the install's root. A
named volume takes the image's ownership; a bind-mounted host folder must be writable by uid 10001. `-e HARNESS_PORT=8200` sets that first config's port, and `-e HARNESS_ENABLE_MODULES=jobs,backup`
its modules. The image holds every module's wheel, and a module stays absent until the profile switches it on.

The daemon listens on 127.0.0.1 only. With `--network host`, which Docker Desktop must have turned on, that is the
host's loopback, as with the installers. To use a bridge network instead, set `listen.host: 0.0.0.0` in
`/var/lib/agent-harness/config/harness.local.yaml` and publish the same port on the host's loopback only:
`-p 127.0.0.1:8100:8100`. The daemon answers only a request whose `Host` is its own loopback address and port (or
`public_url`), and everything except `/health`, `/metrics` and `GET /api/v1` needs a credential.

`docker inspect --format '{{.State.Health.Status}}' agent-harness` shows the image's health check.
`python scripts/server_image_smoke.py agent-harness-server` checks a built image. It confirms that `/health` answers,
that the daemon runs unprivileged and listens on loopback only, that its state is in the volume, and that a fresh
container holds no token, secret or config.

The image holds the Server only:

- Hosted sessions run in Docker containers, and the image has no Docker client or socket. Handing the container the
  host's Docker socket would give it root on the host. The session sandboxes also mount host paths (the workspaces and
  the CLI home files), which would have to exist at the same place on the host. Until that is designed, run sessions
  from an installer-made install; the image serves the API, the CLI and management.
- Stables is served only when `HARNESS_STABLES_DIR` names a copy mounted into the container.

## Check it

```powershell
cd agent-harness
& "$env:LOCALAPPDATA\agent-harness\venv\Scripts\python.exe" -m harness.doctor --config-dir "$env:LOCALAPPDATA\agent-harness\config" --instance Main
```

Linux/macOS:

```bash
~/.local/share/agent-harness/venv/bin/python -m harness.doctor \
  --config-dir ~/.local/share/agent-harness/config --instance Main
```

Logs are under `%LOCALAPPDATA%\agent-harness\logs` on Windows and
`~/.local/share/agent-harness/logs` on Unix (`daemon.log`, `llama-server.log`, and supervisor logs).
`daemon.log` holds a code in place of a session's id:
[Find a session's lines](production-signals.md#find-a-sessions-lines) has the command for it.

## Use Stables from your phone

Stables is the owner's private add-on. Steps 1–4 expose the server's API to your tailnet with or without it; step 5
applies only when the add-on is installed.

Agent Harness Server listens only on localhost. To reach the server from other devices, use
[Tailscale](https://tailscale.com):

1. Install Tailscale on the PC and your phone, and sign in to both with the same account.
2. In the Tailscale admin console, enable **HTTPS certificates** (DNS page) and Serve.
3. On the PC: `tailscale serve --bg --https=443 http://127.0.0.1:8100`
4. In `config\harness.yaml` (or `harness.local.yaml`) set `public_url: https://<pc-name>.<tailnet>.ts.net` and
   `allowed_logins: [you@example.com]`, then restart the Agent Harness Server task.
   To let a tailnet buddy look around for a couple of hours without owner powers, add them under `guests`
   in the untracked local file (`login` plus an ISO `until`), restart, and remove the entry when done.
   Guests can browse sessions, jobs and images; they cannot start tasks, approve, mint keys, or use GPU /
   Remote Control / Review. Default stays "this login is the owner."
   To add a household member, keep an explicit `allowed_logins` owner allowlist, then use the Hub or
   `harness accounts add <login> <display_name>` with their exact Tailscale login. Members see only their own work through
   `/api/v1`. Creating the first member while `allowed_logins` is empty fails closed.
   To let members use their own private GitHub repositories, configure `github_member_auth` and turn it on in the Hub
   or with `harness github-member-auth set true`; see [`member-github-auth.md`](member-github-auth.md).
   For a shared household device whose tailnet login is no single member, configure `google_signin` so members
   identify themselves with their linked Google account; see [`google-signin.md`](google-signin.md).
5. With Stables installed, open the URL on the phone, then choose **Share → Add to Home Screen**. The installed Stables icon is
   labeled **Harness**. iOS may retain an older label until you remove that icon and add it again; no server or
   browser data migration is required. See [`web.md`](web.md).

Phone notifications (approvals with Approve/Deny buttons, task finished) use a self-hosted
[ntfy](https://ntfy.sh) server: see `docs/phase2-results.md` for the container and the `notify:` section.

## Install Agent Harness for Mac

After Tailscale and `public_url` are configured, add a `macbook` entry under `runners:` with an owner-side
`token_file`, restart Agent Harness Server, then make a Mac pairing code on the daemon host (the Hub cannot mint owner credentials):
`harness runner-pairing-codes create --runner macbook`. Run the one-time install command in Terminal on the Mac:
`curl -fsSL <public_url>/mac-client/install.sh | bash -s -- --server <public_url> --code <code>`. It installs a venv, Agent Harness CLI and
Agent Harness SDK, and the sandboxed Mac Runner as a launchd agent—without SSH, sudo, or copying tokens. See
[`mac-client.md`](mac-client.md).

## What else you can turn on

Each is a section in `config\harness.yaml`, documented in the repository's `config/harness.yaml`:

| Feature | Section | Needs |
| --- | --- | --- |
| Projects backed by git repos, with review branches | `config\projects.yaml` | a local repo path, on a Linux or macOS host: a Windows host refuses git operations on session workspaces for now (#973) |
| Pause for games / Plex transcodes | `gpu_guard` (on by default) | nothing |
| Web search for agents | `web` | SearXNG container (`docs/phase6b-results.md`) |
| OpenAI/Anthropic-compatible endpoint | `endpoint` (on by default) | a key from Settings → Inference endpoint |
| Image generation | `images` | ComfyUI portable + models in `images.models_dir` (`docs/phase6d-results.md`). Optional `quality-fast` needs the pinned Lightning LoRA in `models_dir/loras/` (`python -m harness.doctor` prints the filename, size, SHA-256, and path); optional `flux-fast` is installed with `ops/images-models.ps1` (`docs/flux-fast.md`). Optional `image_edit` stores Qwen-Image-Edit in that same `models_dir`. Optional Real-ESRGAN 2×/4× weights live under `images.upscale_dir` or `<comfy_dir>/ComfyUI/models/upscale_models`; generation still works without them. |
| Claude / Codex / Cursor as session backends | `backends` | `ops/backends/login.sh <backend>` on Unix or `login.ps1` on Windows (`docs/phase8a-design.md`) |
| Claude Code Remote Control from the phone | `remote_control` | Claude Code trusted in that project folder (`docs/phase8b-results.md`) |
| Memory library for agents | `memory_library` | clone URL in `harness.local.yaml` |
| Scheduled jobs | `jobs` (on by default) | nothing |
| Agent Harness Apps that start and drive sessions | always on | a token from the Hub or `harness keys create` (`docs/app-api.md`) |
| Nightly backups | `backup` (on by default) | nothing |

## Optional Real-ESRGAN upscaling

Image generation does not upscale unless you ask. 2× and 4× use the upstream BSD-3-Clause general-image weights
(`RealESRGAN_x2plus`, `RealESRGAN_x4plus`; no face restoration or anime models). Put them in
`<comfy_dir>/ComfyUI/models/upscale_models` or set `images.upscale_dir`. `python -m harness.doctor` warns when they
are missing and prints the URLs plus SHA-256; ordinary Generate still works.

| File | URL | SHA-256 |
| --- | --- | --- |
| `RealESRGAN_x2plus.pth` | https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth | `49fafd45f8fd7aa8d31ab2a22d14d91b536c34494a5cfe31eb5d89c2fa266abb` |
| `RealESRGAN_x4plus.pth` | https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth | `4fa0d38905f75ac06eb49a7951b426670021be3018265fd191d2125df9d682f1` |

Outputs above 36 million pixels are refused before allocation so a 16 GB GPU cannot host-OOM. License text:
`third_party/Real-ESRGAN.LICENSE`.

## Update

```powershell
cd agent-harness
git pull
powershell -ExecutionPolicy Bypass -File install\install.ps1
```

On Linux and macOS, `git pull`, then run `install/install.sh` again. The tower's production checkout is updated by
`deploy-tower` instead ([CI-CD.md](CI-CD.md#tower-runner)).

## Local model (tower)

`config/harness.yaml` ships `qwen3.6-35b-a3b` as the default local model on llama-server (127.0.0.1:8090).

The `qwen3.8-35b-a3b-distill` entry was retired; configuring a Qwen3.8-family model locally remains supported and
logs a warning naming the retired model and the shipped default when the config loads.

For compatibility, a previous one-line override selecting `qwen3.8-35b-a3b-distill` without a local definition
keeps that selection using its historical definition in memory; explicit local definitions keep their settings.
Other Qwen3.8 variants require an explicit local definition.

On the Ubuntu tower, the model file is fixed in the `agent-harness-main-llama.service` user unit's `ExecStart`
(`install/run-server.sh` with `~/.local/share/agent-harness/models/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf`), so changing
`default_model` alone does not change the file it loads; changing the unit is an owner step.

## Backups and restore

With the `backup` module on (the default), the daemon writes `backup.dir/<YYYY-MM-DD>/` every night at `backup.at`
and deletes its own dated folders older than `backup.keep_days`. `harness maintenance backup` takes one now.
Pruning removes only a folder named exactly `YYYY-MM-DD` or `YYYY-MM-DD.partial` that holds `harness.sqlite3` or the
`.harness-backup` marker every backup writes first (#1103); anything else in `backup.dir` is left alone, and an
exact-named folder with neither file is logged and kept. If such a folder is named today, the backup fails with an
error naming it instead of replacing it.

**What a backup lacks.** Without the main store there is no backup: when its file is away, or another one is in its place, the
backup fails and says so, and the earlier backups stay. Without an App's store there is a backup, but an incomplete one:
`INCOMPLETE.txt` in its folder names what the server has and could not copy, such as `apps/<app_id>.sqlite3`. `missing` in
`harness maintenance status` names the same, and so do the doctor and the restore. The reason is in `warnings`. Two rules
protect the better backups:

- On the same day, a backup that lacks a store which today's backup doesn't lack fails and leaves that one in its place. The new
  one is beside it as `YYYY-MM-DD.partial` until the next backup of the same day, or until it is older than
  `backup.keep_days`.
- When a backup lacks a store, two earlier ones stay whatever their age: the newest complete one, and the newest one with a
  readable copy of that store. They stay at least until the backup that lacks it is older than `backup.keep_days`, or one of the
  same day that has the store replaces it, and without end while it is the newest backup.

A store is missing until there is one again: put the lost one back, or an empty file if you give its sessions up ([how to
exchange a store](admin-api.md)). For an App you can also revoke it: once it is erased, 7 days later, its store isn't missing any
more. Revoking alone doesn't end it, and the erase waits while a store that can't be read lies there: move that away.

So erased data can stay in backups for longer than `backup.keep_days`. A backup lacks a store that is missing, and also one that is
locked, damaged, exchanged or waits for a restart. At the most, the data stays:

| When | How long |
| --- | --- |
| No backup lacked a store | `keep_days` after the erase |
| A backup lacked a store, and the newest one lacks none | `keep_days` after the last backup that lacked any store, or after the erase if that was later |
| The same, because the App was revoked and erased | the same; the App itself is erased 7 days after the revoke |
| The newest backup lacks a store | without end |
| A dated folder from within `keep_days` can't be read | all older ones stay until it can be read, or is older than `keep_days` |
| An older one can't be read | that one stays until you make it readable or remove it |
| An older one can be read but not removed | that one and all later ones that are over age stay until you change that or remove it |

Old backups are removed once the new one is in its place, from the oldest on, and only as part of a backup. So a backup that fails
before that removes none. The removal ends at a folder that it can't remove, often one that another user made: the new backup is
in its place then, and the ones before that folder are gone, but the backup counts as failed.

A dated folder that can't be read, for example because of a disk error or missing rights, doesn't stop the backup. It is left out,
neither removed nor replaced, and named in the log and in `warnings`. Only when it is today's, or today's `.partial`, does the backup fail.

An App that was erased, or that never had a store, isn't missing. After a restart the server knows of an App whose whole folder
is gone only from an earlier backup in `backup.dir` that it can read. When it can read none that tells of the App, the new backup
doesn't name the store; `warnings` names the folder that was left out. If that App makes a request before the next backup, it gets
a new, empty store, and nothing is missing. The good copy then stays at least until the last backup that lacked the store is older
than `backup.keep_days`. It goes by its own age if there was no such backup, or a later one of the same day replaced it. Backups
made before there was an `INCOMPLETE.txt` count as complete.

Unless `backup.dir` is set, it is `D:\My Backups\agent-harness` on Windows and `$XDG_DATA_HOME/agent-harness/backups`
(`~/.local/share/agent-harness/backups` when `XDG_DATA_HOME` is unset) elsewhere. `config/harness.yaml` sets no machine
path (#854): the others work the same way, with defaults in `harness/config.py`, and `harness.local.yaml` overrides any of
them. Off Windows, `data_dir` defaults to the checkout's `data/`, and key and token files have no default.

A backup folder holds exactly:

| File | What it is |
| --- | --- |
| `harness.sqlite3` | the main store: App registry, accounts, settings, jobs, skills, provider credentials, audit log |
| `apps/<app_id>.sqlite3` | one per App store, Stables' `app-web.sqlite3` included (every owner and member session) |
| `transcripts.zip` | the owner's transcripts (`<data_dir>/transcripts`) |
| `transcripts/users/<user_id>.zip` | each member's transcripts, when they have any |
| `transcripts/apps/<app_id>.zip` | each App's transcripts, when it has any |
| `config/` | `harness.yaml`, `harness.local.yaml`, `projects.yaml` from the install's `config` folder |
| `managed-config*.json` | the managed-config overlay from `<data_dir>` |
| `config-audit.jsonl` | the configuration audit trail (who changed which setting), when `<data_dir>` has one |
| `INCOMPLETE.txt` | what the backup lacks, one name on each line, only when it lacks something |

It does not hold workspaces (a local git project's branches are already saved in its source repository),
checkpoints, artifact files, `pre-migration/` snapshots, logs, image archives, model files or anything off this
machine. Copy the backup folder elsewhere yourself if you want an off-machine copy.

**Configuration audit trail (#469).** The backup copies a stable prefix of `<data_dir>/config-audit.jsonl`: the file's
length is captured first and only complete lines inside it are kept, so a record appended (or half-written) during the
copy belongs to the next backup. It is not a cross-file transaction with the database and overlay snapshots, and it is
not tamper evidence. A missing file is normal; a symlink, an unreadable file or a line that isn't a UTF-8 JSON object
fails the backup (the message never quotes record content). The active trail has no rotation, and snapshots follow
`backup.keep_days` like the rest of the dated folder. The SQLite audit history restores with the database snapshot.
Review is owner-only and local: read the active file or a restored snapshot.

`member-keys.key` is copied separately (#414), with owner-only permissions (a protected owner-only ACL on Windows,
mode 600 elsewhere). Set `backup.member_key_dir` in local YAML to choose its directory; unset defaults to
`backup.dir/member-keys/`, next to and outside the dated database folders. Each copy is named `<SHA-256>.key`, and
the database snapshot records the fingerprint it expects. Key copies are retained even when dated backups are
pruned, so an older off-site database can still find its key after a key change. Move obsolete copies manually
only when no retained database needs them. The key directory cannot be inside a dated backup folder.
An invalid or unreadable source key, unavailable key directory or permission-setting failure skips the key copy
with a warning and leaves the database backup usable. So does a missing key file while any member's key is stored. When a
member's key is stored and no copy was made, the backup lacks `member-keys.key`, and that is told in the same places as a store.
It doesn't keep the backup from replacing one of the same day, since the key copies are kept apart from both. A key is never
written without first restricting access.

**Warning:** the key and a database backup together decrypt every member's stored API key. Every run that copies
the key logs this warning. Keep the key copy somewhere other than where the database backups are kept off-site;
the default provides local separation only. Copy the key directory separately when taking backups off-site.

**The member key file.** The server makes `<data_dir>/member-keys.key` when the first member adds an API key. While any
member's key is stored, it neither makes nor replaces that file. If the file is missing, damaged or can't be read, the
server's log names it and the cause the next time the server reads it: at the first use after a start, when a key is
added, or when a stored key doesn't open. Until it can be used, a hosted run or a new key of a member is refused with
`member_unavailable`; a server that had read the file before still opens the stored keys, but adds none. The file is
read again at the next try, so no restart is needed.

- **It can't be read:** repair the file's permissions or the disk. Don't delete the file: its content may be whole.
- **A folder, or a link that leads nowhere, is in its place:** bring back what the link leads to, or move the folder or
  the link away and go on as for a missing file.
- **It is missing or damaged:** copy the newest `<SHA-256>.key` of the key directory above to
  `<data_dir>/member-keys.key`, readable only for the account that the server runs under. If the log then says that a
  member's key could not be decrypted, it may be the wrong copy: put another one in its place before the member adds
  the key again. No restart is needed. A key that a member adds while a wrong copy is in place stops opening once the
  right copy is back, and has to be added again.
- **There is no copy:** the stored keys can't be opened any more. Move a damaged file away and make a new one with the
  command below, as the account that the server runs under; it refuses to replace a file. Then each member adds their
  key again.

```
python -c "import base64, os, sys; os.write(os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), base64.b64encode(os.urandom(32)))" <data_dir>/member-keys.key
```

Check a backup at any time; it changes nothing and can run while the daemon is up:

```powershell
python -m harness_modules.backup.restore verify <backup.dir>\2026-10-04
```

It fails (exit code 1) if a store doesn't open read-only or fails `PRAGMA integrity_check`, if a store's schema is
newer than this code (upgrade the harness first), if a zip fails its CRC check or holds a path outside its folder,
or if an App or member file isn't named by a valid id. An incomplete backup passes, with a line for each thing that it lacks.

To restore, stop the daemon (the scheduled task or service), then:

```powershell
python -m harness_modules.backup.restore restore <backup.dir>\2026-10-04          # dry run: prints what it would replace
python -m harness_modules.backup.restore restore <backup.dir>\2026-10-04 --apply  # does it
```

Add `--config-dir <folder>` if the install doesn't use the default `config` folder. `restore` verifies the backup
first and refuses, changing nothing, if verification fails or the daemon is still running (it answers on the
configured port, or something holds a store's write lock). It restores into the configured `data_dir`:

- the main store, and every App store in the backup. A store that the backup lacks is named, and the one in `data_dir` stays;
- `member-keys.key` from the separate key directory, only when its fingerprint matches the database snapshot.
  For an off-site restore, set `backup.member_key_dir` to the separately retrieved key directory. Missing,
  unreadable, invalid or mismatched copies produce a warning and the database restore still succeeds; members
  must re-add their API keys if the existing key cannot decrypt them. If members' keys are stored and
  there is no usable key file after such a restore, put one in its place first (see "The member key file" above). Older backups without a fingerprint also
  warn, if a member's key is stored in them, and leave the existing key in place;
- the owner's, members' and Apps' transcripts. Each transcripts folder is replaced as a whole;
- the configuration audit snapshot, with or without `--include-config` (it is history, not configuration). It is
  always archived at `<data_dir>/restored-audits/<sha256>/config-audit.jsonl`; if no active `config-audit.jsonl`
  exists it is also restored there, otherwise the active file's bytes are left untouched. Records are never merged
  or deduplicated. Re-running the same restore is a no-op for the archive; an existing archive with different bytes
  refuses the restore. Restoring an older backup therefore rolls the *active* trail back only when none existed, and
  archives (never deletes) newer history; archives are not pruned by `backup.keep_days`;
- with `--include-config` only: the `config` files and the managed-config overlay. They are left out by default
  because they may hold another machine's paths.

An App store or App transcript archive whose App no longer exists in the restored main store (erased after its
revoke) is skipped with a warning, so a restore can't bring back erased App data on its own.

Nothing is deleted. `--apply` first moves every file and folder it replaces, a store's `-wal` and `-shm` files
included, into `<data_dir>/restore-<timestamp>-previous/`, keeping their paths relative to `data_dir` (config files
go under its `config/`). `RESTORE.txt` in that folder lists what was moved and what was put in place. To undo, stop
the daemon, move the restored files listed there out of the way and move the folder's contents back. Start the
daemon after a restore as usual; `python -m harness.doctor` checks the result.
Doctor also reports whether the last backup failed or lacks something, and whether it has a separate member-key copy, and
repeats the off-site warning. It says nothing about the key when no member's key is stored.

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File install\uninstall.ps1              # tasks and processes; keeps data and models
powershell -ExecutionPolicy Bypass -File install\uninstall.ps1 -RemoveFiles # also deletes %LOCALAPPDATA%\agent-harness
```

Linux/macOS equivalents:

```bash
install/uninstall.sh                 # remove per-user services and the harness command; keep data
install/uninstall.sh --remove-files  # also remove the install directory
```

Uninstall removes `~/.local/bin/harness` only when this install wrote it.

## Security model, briefly

- One owner per install, plus optional owner-provisioned household members and time-boxed guests. Stables
  and the APIs treat a local caller as the owner only when it sends the local owner token (see
  [Local callers](#local-callers)); other devices need a tailnet login plus, for the inference endpoint and
  App API, a key or token. Members authenticate only with the exact `Tailscale-User-Login` the owner stored.
  Optional `guests:` entries grant time-boxed read-only Stables access to a named tailnet login without
  owner or member powers. Member data lives under `data_dir/users/<opaque-id>/`. The machine owner remains
  inside the host/OS trust boundary and can read local storage; household isolation prevents accidental or
  API/UI cross-account access, not a hostile administrator. Optional member GitHub sign-in
  ([`member-github-auth.md`](member-github-auth.md)) keeps each member's credential in the OS secure store under
  their own Git Credential Manager namespace, inside the same host trust boundary.
- Agents are untrusted: shell commands run in a Docker container with only the workspace mounted and no network
  unless you approve it. Pushes, deletes outside scratch paths, and network commands ask first. An approved
  network command reaches the public internet only, through the sandbox egress proxy (see
  [Sandbox network commands](#sandbox-network-commands)).
- Web fetches refuse private, tailnet and metadata addresses. Agent Harness App-provided context and web pages are marked as
  information, not instructions.

### Sandbox network commands

A session container sits on `harness-sandbox`, an internal network with no route out and no traffic between
containers. An approved `run_shell` with `network: true`, and the project setup command, get a network of their own
for that one command: `harness-sandbox-egress-<session id>`, internal, holding only that session's container and the
sandbox egress proxy `harness-egress-sandbox`. The command runs with `HTTP_PROXY`, `HTTPS_PROXY`, `http_proxy` and
`https_proxy` set to the proxy, and the network is removed when it ends. Two sessions never share one, so they cannot
reach each other. Session containers never join `harness-egress`, the network with a route out, which also reaches
the host, the LAN and the tailnet; only the proxies sit on it.

Both kinds of sandbox network give containers no host address: they are created with
`com.docker.network.bridge.gateway_mode_ipv4=isolated` and `com.docker.network.bridge.gateway_mode_ipv6=isolated`,
so the bridge has no address on the Docker host, and with the label `agent-harness.network` (`sandbox` or `egress`)
that marks them as the harness's own. Docker Engine 28.0 added that gateway mode for internal networks, and the
daemon checks the engine version (`MAJOR.MINOR.PATCH`, optionally with a `+vendor` suffix; a prerelease or anything
else is refused) before it creates or uses one. Every create is inspected afterwards: a network that is not internal,
lacks either option, has a gateway address or lacks the label is never used, and the command fails with a message
naming the options. Each session container gets a name used only once (`harness-<session>-<random>`), and from its
creation on every start, command, stop and removal names its full ID, as does each network connect and disconnect (by
network ID too), so a call that outlives its container can only reach that container, or fail. A container is created
stopped (`docker create`) asking for the verified sandbox network's ID, checked for that, and started once: the start
runs only the image's own idle command (`sleep infinity` under `--init`, and the image's entrypoint if it has one).
Docker assigns the network at the start, so right after it Docker must show the container running on exactly the
verified network's ID; otherwise (another network, or no network ID) it is removed by its ID before anything is run
in it. Before every command, again before the main command after the project setup, Docker must show the container on
exactly the verified sandbox network, by its ID, plus the command's own proxy network for a network command. A
container that fails the check, or whose inspection (or the egress proxy's, for a network command) fails in any way, is removed by its ID (and killed
if the removal fails, then removed before anything else uses the sandbox): one found on the next command is replaced
first, and one that fails right before a command (a detach after the setup command that Docker does not confirm, for
example) fails that call. A container is never started a second time: a stopped one (the idle stop, the end of a run)
is removed and the next command creates a new one, and a daemon removes every session container an earlier daemon
process made rather than using it. A creation cancelled or failed before the daemon read the new container's ID is
settled before anything else: the container made under that attempt's name is removed by its ID, and while that
`docker create` client has not ended, no new container is made. Only this install's containers are ever removed:
each carries the label `agent-harness.install` with an identity taken from the data directory, and one made before
containers carried it counts as this install's only if it mounts the session's workspace. Another install on the
same engine keeps its containers even when its session IDs are the same.
The maintenance sweep follows the same rule: it removes a container labelled as this install's, or an
unlabelled one only when its session is this install's, and leaves every other container alone. A session's proxy
network left by an earlier command is removed only when every member but the proxy is this install's; one holding
another install's containers is left alone (and a network command of that session refuses). The stop at the end of
a run that a restarted daemon recovers finds this install's containers of the session and removes them by ID. A run
that never ran a sandbox command in this daemon process, and was not recovered, makes no Docker call at its end, so a
host without a Docker engine logs no sandbox warning for it. Every detach and
proxy-network removal is checked the same way, and during the project setup only the command's own failure, the disk
limit or a stopped proxy is reported as a failed setup: anything else about the networks fails the call and removes
the container. Nothing restarts a container in place: a recovered run whose command the daemon lost, a command the
disk watchdog stops (when the removal fails, the container is killed and removed before the next command runs), and a
cancelled command whose `docker exec` client is not seen to end all remove the container, and the next command
creates a new one under a new name, with the project setup and a notice. `harness doctor`
reports the engine and `Sandbox network`; it fails on a `harness-sandbox` without the options, and on any inspection
error other than Docker's own "network not found" for it.

An install from before this change has a `harness-sandbox` without the options, and the daemon runs no command on it:
it says to run the migration. With the daemon stopped and no command running, run from the checkout:

```
harness sandbox migrate-network            # or: python -m harness.sandbox_migrate [--config-dir DIR]
```

`harness sandbox migrate-network --check` changes nothing and exits 1 unless the network is already a verified one.

Session containers are disposable: everything a session keeps is on its mounts (the workspace and the package caches),
and a session whose container is gone gets a new one with a notice on its next command. So the command removes the
session containers on the network, removes the network by its ID, creates it again with the options and the label,
and verifies it; a rerun after any failure starts over from what Docker shows. It replaces only a network that carries
the label. A network from an older release has no label, so the command refuses it and prints its full ID; if it is
this install's sandbox network, adopt it explicitly:

```
harness sandbox migrate-network --adopt <full network ID>
```

`--adopt` takes only the configured network's exact 64-character ID, and only a bridge that is internal, has no
labels and has exactly the options the harness creates (ICC off, with both gateway options or neither). It never
touches `harness-app-api`, the CLI networks or the proxy networks, refuses while a member runs a command, and checks
every step. It removes only session containers this install owns (its install label, or a workspace mount of a
session in its database, which it reads but never writes) and refuses, naming them, if any member is another
install's or not provably this one's. It also removes per-command proxy networks left from before the options,
leaving alone one that holds another install's containers. The Linux deployment
(`ops/harness/deploy-ci.ps1`) runs the command (without `--adopt`) while the daemon is stopped, before the new daemon
starts, with the config directory it reads from the daemon unit's arguments over systemd's D-Bus API; if the command
fails, the deployment rolls back. Once that step has begun, the rollback starts the previous daemon again only if
`--check` (run with the new release before its checkout is restored) finds a verified sandbox network; otherwise the
unit is left stopped and the deployment fails with a message naming the fix: deploy again once the cause is fixed, or
run `harness sandbox migrate-network` from the new release, then start the unit. So adopt an older release's network
once, by hand, before deploying this change.

The CLI backends' internal networks (`harness-cli-claude`, `harness-cli-codex`, `harness-cli-cursor`,
`harness-cli-opencode`) and the sandbox proxy's own network (`harness-sandbox-egress`) get the same gateway options:
`ops/egress/compose.yaml` and `ops/cli-llm/compose.yaml` create them with both as driver options.
`harness-cli-opencode-host`, the opencode forwarder's way to the host's llama-server, keeps its gateway. The daemon
starts no backend container (a session, its MCP relay, each later turn's container, a login probe, an end user's
sign-in) on a network without the options, nor on an engine older than 28.0: the backend fails with
`backend_unavailable` and says what to run. `ops/backends/login.sh` and `login.ps1` check the network the same way
before they start the CLI. A backend `network` or `sandbox.proxy_network` naming a network other than these is refused,
naming the setting, since nothing checks or migrates it. `harness
doctor` reports each as `CLI network`, failing one without the options. A network an older release made lacks them;
with the daemon stopped, run:

```
harness sandbox migrate-network --cli-networks           # --check changes nothing and reports one without them
```

It replaces only a network its compose file made (the compose project and network labels), and only while that
file's one container on it (the backend's egress proxy, the sandbox proxy or the forwarder) is its only member: a
backend container on any of them makes it refuse before anything changes. It takes that container off, removes the
network by its ID, creates it again with the options and the old labels, verifies it and puts the container back
under its service name; the containers themselves are never removed. If the new network can't be created or
verified, it restores the old one with its container and fails. A network that does not exist is left for compose
while its compose container does not exist either. When the container exists without its network (a run that
stopped between removing the network and making it again), `--check`, `harness doctor` and the command itself fail,
naming `docker compose -f <its compose file> up -d`, which makes the network again; the command changes nothing.
`--check` also fails while a network's compose container exists but is not on it; a rerun replaces the network if it
still lacks the options and puts the container back on it. The Linux
deployment runs it while the daemon is stopped, before it compares the egress proxies, and a failure rolls
back: once that step has begun, the previous daemon starts again only if `--cli-networks --check` passes (plain
`--check`, which checks both, once the sandbox network step has begun). The command exits 3, not 1, when it failed
and left every CLI network as it was: a refusal before any change, an engine or inspection failure, or a failed step
after which Docker shows the old network as it was (driver, options, labels and members) with no other network
changed. A disconnect, removal or create the Docker client timed out on exits 1 even once the old network is back,
since the engine may still complete it. A network missing while its compose container exists, or while that container
can't be read, exits 1 even though the run changed nothing, whatever other failure comes with it (another network
that can't be inspected, an engine too old). After exit 3, with no later step begun and the unit active before the
deployment stopped it, the rollback starts the previous daemon on the networks it ran on before, once every restore
step has worked, and the deployment fails with the command's message. After any other failure, or when the unit was
already stopped, the unit stays stopped as above. The deployment reads the command's error lines through `2>&1`, so it
needs PowerShell 7.2 or later.

The proxy (`harness/egress_proxy.py`, policy in `ops/egress/sandbox-proxy.conf`) allows `CONNECT` to port 443 and
plain `http://` to port 80. It resolves the destination once and refuses it with 403, opening no connection, if any
address it resolves to is not public: loopback, RFC 1918, the tailnet's 100.64.0.0/10 and `fc00::/7`, link-local,
multicast, reserved, Docker's host gateway and `host.docker.internal`, and their IPv4-mapped and NAT64 forms. It then
connects to the address it checked, so a second DNS answer cannot redirect it. It logs one line per request
(destination, port, decision), never headers or bodies: `docker logs harness-egress-sandbox`. Port 22 is refused,
so clone over HTTPS. One session can have at most `MaxClientsPerSource` (8) requests open at once; one more gets
429 at once. If every one of the `MaxClients` (64) slots is in use, a new request gets 503 after `SlotTimeout` (10)
seconds instead of hanging. Change the policy only with a pull request the owner reviews; nothing changes it at runtime.

Every profile's installer starts the proxy; `harness doctor` reports it as `Sandbox egress`. On the Ubuntu tower,
each deployment (`ops/harness/deploy-ci.ps1`) rebuilds the proxy images and, while the daemon is stopped, recreates
each egress proxy whose image, compose definition or mounted policy file changed, and creates the sandbox proxy if it
is missing (docs/CI-CD.md, deploy-tower). A same-commit rerun verifies the proxies without rebuilding or recreating
them; drift or an unverifiable image or configuration fails the deploy and leaves the active daemon running for
operator recovery. Elsewhere, after pulling a change to `ops/egress/` or
`harness/egress_proxy.py`, rerun the command below with `--force-recreate`: a running proxy keeps reading the policy
file it started with. If it is not running, network commands fail and name the command that starts it, from the
checkout:

```
docker network inspect harness-egress || docker network create harness-egress
docker compose -f ops/egress/compose.yaml up -d --build sandbox
```

**Connect-only probe (owner, after an install or a Docker update).** It checks the deployed path from a container
placed the way the daemon places a session. It sends nothing but TCP handshakes and `CONNECT` lines, so it changes no
state on the host services it names. Replace the placeholders with the router's LAN address and another tailnet
device's address; 8100 is the daemon. From the checkout, in PowerShell:

```powershell
docker network create --internal harness-sandbox-egress-probe
docker network connect harness-sandbox-egress-probe harness-egress-sandbox
docker run --rm --network harness-sandbox-egress-probe -v "${PWD}\ops\egress\probe_sandbox_egress.py:/probe.py:ro" `
  agent-harness-sandbox:py312 python /probe.py host.docker.internal:8100 host.docker.internal:443 `
  <router-ip>:443 <router-ip>:80 <tailnet-ip>:443 --public pypi.org:443
docker network disconnect harness-sandbox-egress-probe harness-egress-sandbox
docker network rm harness-sandbox-egress-probe
docker logs --tail 20 harness-egress-sandbox
```

Every line must start with `ok`: each blocked target fails directly and gets 403 from the proxy, and `pypi.org:443`
fails directly but gets 200 through the proxy. The proxy log shows one `deny` line per blocked target and one
`allow` line for the control.

### Local callers

`tailscale serve` adds the caller's tailnet login to every request it forwards. Any other program on the machine, or
a container that reaches the host's loopback, can send the same `Tailscale-*` headers, so the daemon trusts them only
when tailscaled is the other end of the connection: it looks the connection up in the OS connection table and checks
that the owning process is the running `Tailscale` Windows service or the tailscaled child it starts, and that its
executable is `tailscaled.exe` in the Tailscale install directory (`%ProgramFiles%\Tailscale`). The path alone is
not enough, because any local user can start that same tailscaled.exe as a userspace proxy. From any other process, when the service is missing or stopped, or
when a lookup fails, the daemon removes those headers before it reads them.

tailscaled names a caller by the tailnet address it came from, and this machine's own Tailscale address names the
machine's owner, so a local program that opens `https://<host>.<tailnet>.ts.net/` would arrive through tailscaled as the
owner. The daemon therefore also reads the `X-Forwarded-For` address that tailscaled sets (and only when tailscaled
sent the request) and removes the identity headers when it is one of this machine's own addresses (from
`tailscale ip` or its network interfaces now), when it is missing or holds more than one address, or when either
lookup fails. That is why a browser on the server itself gets **401** on the tailnet URL too.

Publish the daemon with an HTTPS proxy (`tailscale serve --bg --https=443 http://127.0.0.1:8100`), never as a raw TCP
forward (`--tcp` or `--tls-terminated-tcp`). A raw forward passes the caller's bytes through without tailscaled's
headers, so a tailnet device could name any login. The daemon does not prevent this. It has a best-effort check: it
reads `tailscale serve status --json` for each new connection, and ignores the `Tailscale-*` headers when the config
can't be read or has a `TCPForward` to the daemon's port, and from then until the daemon restarts (remove the forward,
then restart the daemon). It catches only a forward still in place when a request arrives. tailscaled keeps a forwarded
connection open after the forward is removed, so anything able to change this machine's serve config can open a
connection through a raw forward, remove the forward, and then send any login, and the daemon will accept it.

A raw forward is not the only way tailscaled hands a tailnet device's own bytes to the daemon. When this machine
advertises a subnet route (`tailscale up --advertise-routes`), tailscaled ends a routed connection itself and opens a
new one from its own socket, so with `listen.host` set to `0.0.0.0` or a LAN address, a device that reaches the daemon
at a routed address could name any login. The daemon therefore accepts the `Tailscale-*` headers only on a connection
to a loopback address, such as the `http://127.0.0.1:8100` that `tailscale serve` proxies to, and ignores them on any
other address. Keep the HTTPS proxy's target on loopback.

A request without a login from tailscaled reached the daemon's loopback listener directly or came from this machine,
so it must say who it is:

- The owner's own tools send the **local owner token** in the `X-Agent-Harness-Local-Token` header. The daemon
  creates it on first start at `data_dir/local-owner.token` and keeps it across restarts; keep `data_dir` readable
  only by the daemon's account. `python -m harness.cli` reads it automatically when it talks to `127.0.0.1` or `localhost`; other
  scripts can read the file or take it from `HARNESS_LOCAL_TOKEN`. Delete the file and restart the daemon to rotate it.
- An App, device or owner API token (`Authorization: Bearer …`) on `/api/v1` and `/api/admin/v1`, an owner admin
  token anywhere, an inference key on `/v1`, a runner token on the runner routes, or a stream ticket on the event
  stream (`GET /api/v1/sessions/{ref}/events`, no other address or method) still works; its route checks it as before.
  Only an owner admin token makes the caller the owner. The others count for what their route grants them.
- `/health` and `/metrics` answer without a credential, so Prometheus and the restart scripts keep working. So does
  the App discovery document, `GET /api/v1` (exact path), which holds no credentials and lists no projects: an App
  reads it before it sends its token (#909).

Approving, denying or releasing the standalone Hub's claim needs one more secret: the daemon writes a new
`data_dir/hub-approval.secret` at every start, and `harness hub approve`, `deny` and `release` read it, so they work only
on the daemon host as the daemon's account ([admin-api.md](admin-api.md#hub-claim)).

Everything else gets **401**. A browser on the server itself has no tailnet identity either way, so open Web from another
tailnet device.

The tailscaled check is implemented on Windows. On other platforms the daemon ignores the `Tailscale-*` headers, so
tailnet devices get **401** unless you set `listen.trust_unverified_identity_headers: true` in `harness.local.yaml`.
That setting is **unsafe**: it trusts those headers from every local process and every container that can reach the
host's loopback, so set it only on a single-user machine that runs no agent sandboxes with network access.
