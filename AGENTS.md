# Local checks

With project Python dependencies and `tools/openapi/requirements.txt` installed, run `python tools/openapi/export_schema.py --check` to verify the committed OpenAPI document.

`python scripts/packaging/agent_harness_build.py --out dist` builds the core wheel and one wheel per module (#334, stage e; standard library only, no network). `tests/test_packaging.py` installs them in a new virtual environment and runs the Server from it. A new non-`.py` file in a package must be listed in `pyproject.toml` (`[tool.agent-harness]`), and nothing may resolve a file against the folder above a package (`tests/test_checkout_paths.py`). In the backend only `Tree` reads (tracked files, never through a link) and only `Out` writes: `tests/test_packaging.py` fails on any other disk access.

With Docker, `docker build -t agent-harness-server .` builds the Server image and `python scripts/server_image_smoke.py agent-harness-server` checks it: `/health`, an unprivileged daemon on loopback only, state in the volume, no secret in the image. It runs offline and removes the container and the volume it made. `tests/test_server_image.py` checks the `Dockerfile`, the `.dockerignore` allowlist and the smoke script without Docker.

Stables, the browser client, lives in its own repository, dflippojr/stables (#334). After changing API routes or models, regenerate the document with `python tools/openapi/export_schema.py --write` and commit it; Stables pins a copy. This repository pins a Stables release in `tools/stables/pin.json` (see `tools/stables/README.md`): the tower deploys it, the Playwright journeys in `tools/ui-tests` run against it, and the management-parity tests read its API calls from `tools/stables/api-calls.json`. The Server's own tests serve a stand-in shell (`tests/fixtures/stables_shell`).

The Server core also has a repository of its own, dflippojr/agent-harness-server (#334, stage f; private for now). It is a `git filter-repo` copy of this repository at `9b6b103a`: everything except `harness_modules/`, `macrunner/`, the workflows and the old web-client paths, with history. The add-on modules stay here, and that repository's tests run against them at the commit pinned in its `tools/modules/pin.json`. Until the tower cutover (#334, stage g) this repository is still the source of truth and the tower deploys from it, so make changes here; a change to the core has to be carried over there before the cutover.

# How to prove a change works

CI (`.github/workflows/ci.yml`) is the gate. Its `gate` job always runs, needs every other job, and fails if any of them
failed or was cancelled. The gate-guard check is `gate-guard-target / gate-guard`, the job in
`.github/workflows/gate-guard-target.yml`, which runs from `main` under `pull_request_target`, so a pull request can't
replace its own judge. Require both checks, `gate` and `gate-guard-target / gate-guard`. Run the same jobs locally before you push. Keep test parallelism at 4 workers or fewer.

| CI job | Local command (repository root) |
| --- | --- |
| `test` | `python -m pip install -r requirements.txt -r requirements-repomap.txt -r requirements-telemetry.txt pytest-cov pytest-xdist`, then `python scripts/docs/build.py --check --base origin/main` and `python -m pytest tests -q -n 4 --dist loadfile -o faulthandler_timeout=300 --cov=harness --cov=harness_modules --cov=sdk --cov=scripts --cov=macrunner --cov=tools --cov-report=term --cov-fail-under=88`. CI checks the docs against the pull request's base (`--base FETCH_HEAD`), and on main with `--check --fragments-only`. In CI this job only records coverage; the `coverage` job applies the 88% floor to the union with `test-linux`. For one file: `python -m pytest tests/test_x.py -q`. |
| `test-linux` | The `test` job's install and pytest command on Linux (#973), without `--cov-fail-under`. CI runs it on `ubuntu-latest` and uploads `.coverage`. |
| `coverage` | CI only: `coverage combine` of the `test` and `test-linux` data, then `coverage report --fail-under=88` and the XML for SonarCloud. Locally, `python -m coverage combine <windows .coverage> <linux .coverage>`, then `python -m coverage report --fail-under=88`. |
| `test-py313` | On Python 3.13, `python -m pip install -r requirements.txt -r requirements-repomap.txt -r requirements-telemetry.txt pytest-xdist`, then `python -m pytest tests/test_import_smoke.py -q -p no:xdist --noconftest` and `python -m pytest tests -q -n 4 --dist loadfile -o faulthandler_timeout=300`. No coverage. |
| `lint` | `python -m pip install -r requirements.txt -r requirements-repomap.txt -r requirements-telemetry.txt -r tools/lint/requirements.txt`, then `python -m ruff check .` and `python tools/lint/pyright_baseline.py`. Fix a ruff finding, or silence that one line with `# noqa: <rule>` and a reason; no per-file ignores. Pyright fails only on errors its baseline (`tools/lint/pyright-baseline.json`) does not record: fix new ones rather than growing it. After fixing recorded ones, shrink it with `python tools/lint/pyright_baseline.py --write`. |
| `openapi` | `python tools/openapi/export_schema.py --check` (see Local checks above). |
| `ui-tests` | Check out the Stables tag pinned in `tools/stables/pin.json` and set `HARNESS_STABLES_DIR` to its `public/`. Then `python tools/stables/pin.py --check <stables checkout>`, `npm --prefix tools/ui-tests ci`, `npm --prefix tools/ui-tests exec -- playwright install chromium webkit` and `npm --prefix tools/ui-tests test -- --workers=1`. |
| `hub-contract` | Clone dflippojr/agent-harness-hub at the `ref:` pinned in `ci.yml`'s `hub-contract` job. In a venv of its own, from the Hub checkout: `python -m pip install --require-hashes -r requirements-e2e.lock -r requirements-build.lock` and `python -m pip install --no-deps --no-build-isolation -e .`. Then, still in the Hub checkout, `HUB_E2E_DAEMON_SRC=<this checkout> HUB_E2E_DAEMON_PYTHON=<a Python with this repository's requirements.txt> python -m pytest tests/contract -m e2e -v -p no:cacheprovider`. The suite starts this daemon itself, in fake-model mode on loopback with throwaway data. |
| `review-linux` | On Linux with `pwsh` 7.5+ and Pester 5 on PATH, after installing `requirements.txt`, `requirements-repomap.txt` and `requirements-telemetry.txt`: `REVIEW_TESTS_REQUIRE_PWSH=1 python -m pytest tests/test_review_runner.py tests/test_runner_install.py -q -rs -p no:cacheprovider`. |
| `unix-installers` | On Linux or macOS with bash, after installing `requirements.txt`, `requirements-repomap.txt` and `requirements-telemetry.txt`: `python -m pytest tests/test_unix_installers.py -q -rs -p no:cacheprovider`. |
| `deploy-linux` | On Linux with `pwsh` 7 on PATH: `python -m pytest tests/test_deploy_ci_linux.py -q -p no:xdist --noconftest`. The module skips elsewhere. |
| `server-image` | With Docker: `docker build -t agent-harness-server .`, then `python scripts/server_image_smoke.py agent-harness-server`. |
| `sonar` | CI only (SonarCloud). On a PR, list its new issues at `https://sonarcloud.io/api/issues/search?componentKeys=dflippojr_agent-harness&pullRequest=<PR>&resolved=false`. |
| `gate-guard` | CI only, on pull requests: an early signal inside `gate`. It fails a pull request that deletes or skips tests, adds retries, or edits workflow, Sonar, coverage or lint config; such a change needs the owner's `gate-change-approved` label. The check that decides is `gate-guard-target / gate-guard` (above). |
| `changes`, `gate` | CI only (`scripts/ci_gate.py`). A change touching only the files in `CI_SKIP_UNREAD_PATHS` skips the test jobs, and `gate` still passes. |

## Changing the API the Hub uses

The Hub (dflippojr/agent-harness-hub) is this daemon's main admin client. Its contract suite (`tests/contract` there;
`docs/daemon-contract.md` explains it) lists every endpoint the Hub calls, with the request it sends and the fields
and status codes it reads, and `hub-contract` runs that suite's `[daemon]` cases against each change here. A red
`hub-contract` means the change breaks the Hub: renamed or dropped fields, changed status codes or error codes, or a
removed endpoint. If the break is a mistake, fix the daemon. If it is deliberate:

1. Open a Hub PR first that updates the contract (`tests/contract/endpoints.py`), the Hub's fakes and the Hub for
   the new answer. The Hub's own CI runs its contract against the daemon commit it pins, so during the change the
   contract accepts both answers (the new field optional beside the old one, for example). Link the two PRs.
2. Once the Hub PR merges, bump the `ref:` of the Hub checkout in `ci.yml`'s `hub-contract` job, in this PR, to that
   Hub commit's full SHA. `hub-contract` turns green. The bump edits a workflow file, so the PR needs the owner's
   `gate-change-approved` label; say so under `### Gate changes`.
3. After this PR merges and the Hub bumps its daemon pin past it, a Hub follow-up drops the old answer.

Bump the Hub ref on its own (no daemon change) the same way when the Hub's contract grows, so new Hub expectations
judge this repository too.

To prove a change works in the running app, run the verify skill and paste its summary into the PR's Proof table:
`python .claude/skills/verify/scripts/verify.py run [--feature task]`. It starts a disposable fake-model instance on
loopback with synthetic data, checks it, drives the smoke journey on desktop and Pixel 7, writes
`.verify/<run>/summary.md` with screenshots and logs, and stops everything it started. Setup and the feature map are
in `.claude/skills/verify/SKILL.md`.

To poke at the app by hand instead, start the same disposable fake-model instance (no real model, no GPU, loopback
only), as `docs/ui-testing.md` describes:

```
python -m harness.fake_instance --dir "$TEMP/harness-proof"     # Git Bash; PowerShell: --dir "$env:TEMP\harness-proof"
python -m harness.fake_instance stop --dir "$TEMP/harness-proof"
```

It prints the Server and Web URLs. Stop it before you report.

Every PR body fills the `## Proof` table from the shared PR template (dflippojr/.github#13):

- **Acceptance criterion:** one row per criterion in the issue.
- **How verified:** the command, test name, or verify skill.
- **Evidence:** an output excerpt, artifact or run link, or red-before/green-after.
- **`### Not verified`:** what you did not check, and why (for example the Docker sandbox, the GPU, or hosted CLI
  backends, which CI never runs).
- **`### Gate changes`:** tests deleted or skipped, or config loosened, with the reason. Leave it empty if there are none.
