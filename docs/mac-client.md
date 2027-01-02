# Agent Harness for Mac

Agent Harness for Mac installs **Agent Harness CLI** (the `harness` command) and the outbound **Mac Runner** together.
The installed Python library is **Agent Harness SDK**. The distribution does not need a repository clone, SSH,
sudo, or manual token copying.

## Install or update

1. Configure Agent Harness Server's `public_url` and a `runners.macbook.token_file`, then restart the Server.
2. Make a Mac pairing code on the daemon host (the Hub cannot mint owner credentials): `harness runner-pairing-codes create --runner macbook`.
3. Run `curl -fsSL <public_url>/mac-client/install.sh | bash -s -- --server <public_url> --code <code>` in Terminal on the Mac while its 10-minute code is valid.

The script comes from Agent Harness Server, downloads a version-matched bundle from the same Server, and installs:

- `~/.agent-harness/venv` — Python environment with the CLI dependency;
- `~/.local/bin/harness` — command wrapper (add this directory to `PATH` if prompted);
- `~/.agent-harness/client/harness_client.py` — Agent Harness SDK, importable from the installed venv;
- `~/.agent-harness/client/config.json` — Agent Harness Server URL and non-browser owner token, mode 0600;
- `~/.agent-harness/runner/config.json` — Mac Runner URL, name, token, and allowed project roots, mode 0600;
- `~/Library/LaunchAgents/dev.agent-harness.runner.plist` — runner started at login; and
- `~/.agent-harness/logs/runner.log` plus per-session workspaces.

The code works once. Redemption mints a revocable CLI connection shown in Settings and returns the Mac Runner's
configured token only in the no-store response. The code is hashed in SQLite; the runner token remains in the
Server's owner-managed file and the Mac's mode-0600 config. Re-running a newly generated command updates Agent
Harness CLI and the Mac Runner while keeping the same layout.

After the first pairing, update without minting another credential by rerunning the installer without `--code`:

```bash
curl -fsSL https://<server>/mac-client/install.sh | bash -s -- --server https://<server>
```

It preserves both mode-0600 config files and restarts the updated launchd agent.

## Use

```bash
harness new "Fix the failing test" --project my-mac-project
harness list
harness watch <session-id>
harness approve <session-id>                 # shows the open card, asks, and approves that card only
harness approve <session-id> <approval-id>   # asks nothing; a script needs this form
harness deny <session-id> [approval-id]

harness projects add ~/Projects/my-repo
harness runner status
harness runner restart
harness runner logs --follow
```

At a card's question only `y` or `yes`, typed alone, approves; `n` or `no` denies, `s` or Enter leaves the card open, and
after anything else, pasted text included, the question comes again. `new`, `watch` and `send --watch` ask only when input
and output are both a terminal; otherwise they say once that `harness approve <session-id>` answers the card.

The CLI also manages the server, so Stables is optional. Every owner setting and action Web offers has a
command; [management-parity.md](management-parity.md) maps each Web action to its owner API endpoint and command:

```bash
harness gpu pause --duration-seconds 1800
harness config set backup.at=03:30 --dry-run
harness keys create my-app --kind app --scopes sessions
harness accounts add alice@example.com Alice
harness jobs create nightly "Run the tests" "0 3 * * *" --project my-repo
harness <group> --help
```

These commands call the owner API (`/api/admin/v1`) with the paired config's owner token (or `HARNESS_TOKEN`),
or as the Tailscale/localhost owner when there is no token, and print its JSON response. `--set key=value` and
`--json '{…}'` send body fields a command has no option for.

`projects add` changes only the Mac runner's local repository-root allowlist and restarts it. It does not create or
edit the tower's project catalog; add a matching `target: macbook` project to Agent Harness Server configuration separately.
Shell commands continue to use the existing `sandbox-exec` profile, repository paths must be under an allowed root,
and approvals use the same Agent Harness Server flow as Stables.

The older `ops/macbook/deploy.ps1` SSH deployment remains available for repair and development. It installs the same
venv, Agent Harness CLI, and launchd layout, but native pairing is the normal first-install path.

## Secret scan before push and merge

Mac client 4.3 uses runner protocol 3. Before Merge or Push, `scan_input` snapshots uncommitted work and sends
bounded net and commit diffs to the tower's pinned gitleaks scanner. The Mac needs no gitleaks install.
Changes shows masked findings, audited owner dismissals and **Ask agent to fix**, including history findings.
Push checks every commit since the session base; squash merge checks the net diff. Published history is dismiss-only.

Merge and Push publish the session's own branch or nothing. The runner checks that the workspace is on that branch before
the scan and again before it publishes; if the agent left it on another branch, ask the agent to switch back.
The runner checks the scanned `expect_head` after snapshotting again; if it changed, review again before publishing.
The scanned commit itself is published.
A runner from before the branch check has to be updated with `harness update` before Merge or Push. The check stops
nothing else there: sessions, Changes and Discard work as they did before. An updated runner also refuses by itself when
the Server is the older one.
An offline runner, a timeout or oversized input blocks Merge and Push. Protocol 2 still runs sessions but requires
`harness update` before Merge or Push. Discard bypasses the scan. See [the API contract](app-api.md#secret-scan-before-push-and-merge).
