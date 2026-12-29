<#
.SYNOPSIS
Deploys one tested main-branch commit from GitHub Actions to the tower.

.DESCRIPTION
This is intentionally fail-closed. It only updates a clean `main` checkout, requires the requested commit to be
the newest on origin/main apart from docs regeneration commits, which have no CI run (#1345), pulls immutable
SHA-tagged sandbox images, and resolves dependencies in a side-by-side virtual environment before downtime. It
deploys the requested commit itself, never the docs commits after it. It then stops the daemon, swaps the
virtual environment, fast-forwards, retags the images, and starts and health-checks the daemon. A failure after
stop restores the old checkout and untouched virtual environment before restarting the old daemon. It never runs
for pull requests.

Stables, the browser client, ships from dflippojr/stables (#334). The workflow checks out the tag pinned in
tools/stables/pin.json; this script verifies that checkout is the pinned commit, copies its public/ side by side
before downtime, and points .stables-path at the copy with the virtual environment swap. run-daemon.ps1 hands that
path to the daemon as HARNESS_STABLES_DIR. A rollback restores the previous pointer.

Under pwsh on Linux (#812) the daemon is the systemd user unit install/install.sh installs for the runner's user:
-DaemonUnit runs <InstallDir>/bin/run-daemon.sh for the live checkout, and <InstallDir>/venv is its environment until a
deployment writes .venv-path. The script stops and starts that unit with `systemctl --user`, as the runner's user, and
checks before downtime that the unit exists and runs that supervisor. The supervisor reads the pointers, so while the
daemon is stopped it is replaced by the release's install/run-daemon.sh, and a rollback puts the previous one back.
A rollback confirms the unit is inactive before it restarts it, because a supervisor that never stopped keeps the new
environment. One it cannot stop is restarted instead, and if that fails too the new environment is kept for it.

On Linux, while the daemon is stopped, the deployment also rebuilds the egress proxies' images (ops/egress/compose.yaml)
from the fast-forwarded checkout and recreates each proxy container whose image, compose definition or mounted policy
file differs from the checkout, or that is not running. The session sandbox's proxy is created if it is missing; a
provider proxy the install never created is left out. A proxy that does not run the release after it was recreated
fails the deployment. A rollback leaves recreated proxies on the new release, for the next deployment to compare.
Before the proxies, it gives the CLI backends' internal networks and the sandbox proxy's network the gateway options
(harness sandbox migrate-network --cli-networks); after them, the sandbox network (harness sandbox migrate-network).
Each refuses while a container still uses a network it would replace, and a rollback after either began leaves the
daemon stopped unless the networks check as verified.

Rerunning the live commit changes nothing: if its environment, Stables copy, images (and on Linux the supervisor and
unit) are the deployed ones and the daemon is healthy, the script reports that and exits; otherwise it fails.
#>
param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$Commit,
    [string]$ReleaseRoot = (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent),
    [string]$DeployDir = $(if ($IsLinux) { Join-Path $HOME 'Projects/agent-harness' } else { 'D:\Projects\agent-harness' }),
    # Linux only: the install/install.sh layout and the systemd user unit that runs the daemon.
    [string]$InstallDir = (Join-Path $HOME '.local/share/agent-harness'),
    [string]$DaemonUnit = 'agent-harness-main-daemon.service',
    [string]$Registry = 'ghcr.io/dflippojr',
    [string]$StablesRelease = '',
    [switch]$DryRun,
    [ValidateSet('None', 'AfterStop', 'AfterSwap', 'AfterMerge', 'AfterStart')]
    [string]$DryRunFailure = 'None'
)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 has no $IsLinux.
$onLinux = [bool]$IsLinux
$venvPython = if ($onLinux) { 'bin/python' } else { 'Scripts\python.exe' }

function Run([string]$File, [string[]]$Arguments) {
    if ($DryRun) { Write-Host "[dry run] $File $($Arguments -join ' ')"; return }
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$File failed with exit code $LASTEXITCODE" }
}

function Get-GitOutput {
    param(
        [Parameter(Mandatory)][string]$FailureMessage,
        [Parameter(Mandatory)][string[]]$GitArguments
    )
    $output = & git @GitArguments
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) { throw "$FailureMessage (git exit code $exitCode)" }
    if ($null -eq $output) { return [string]::Empty }
    return ([string]::Join("`n", [string[]]$output)).Trim()
}

function Get-DockerImageId([string]$Image) {
    if ($DryRun) { return "dry-run-$($Image.Split(':')[0].Split('/')[-1])-image-id" }
    $output = & docker image inspect --format '{{.Id}}' $Image
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) { throw "could not inspect existing image $Image (docker exit code $exitCode)" }
    if ($null -eq $output) { throw "could not inspect existing image ${Image}: docker returned no image id" }
    return ([string]::Join("`n", [string[]]$output)).Trim()
}

function Remove-DeploymentDirectory([string]$Path) {
    if ($DryRun) { Write-Host "[dry run] Remove-Item -Recurse $Path"; return }
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Recurse -Force }
}

function Set-DeploymentPointer([string]$Pointer, [string]$TemporaryPointer, [string]$Target) {
    if ($DryRun) { Write-Host "[dry run] Set-Content $Pointer -> $Target"; return }
    [System.IO.File]::WriteAllText($TemporaryPointer, $Target)
    if (Test-Path -LiteralPath $Pointer) {
        Remove-Item -LiteralPath $Pointer -Force
    }
    Move-Item -LiteralPath $TemporaryPointer -Destination $Pointer
}

function Restore-DeploymentPointer(
    [string]$Pointer,
    [string]$TemporaryPointer,
    [bool]$PreviouslyExisted,
    [string]$PreviousTarget
) {
    if ($DryRun) {
        if ($PreviouslyExisted) { Write-Host "[dry run] Set-Content $Pointer -> $PreviousTarget" }
        else { Write-Host "[dry run] Remove-Item $Pointer" }
        return
    }
    if ($PreviouslyExisted) { Set-DeploymentPointer $Pointer $TemporaryPointer $PreviousTarget }
    elseif (Test-Path -LiteralPath $Pointer) { Remove-Item -LiteralPath $Pointer -Force }
}

function Copy-DeploymentStables([string]$Source, [string]$Target) {
    if ($DryRun) { Write-Host "[dry run] Copy-Item -Recurse $Source -> $Target"; return }
    New-Item -ItemType Directory -Force -Path $Target | Out-Null
    Copy-Item -LiteralPath $Source -Destination $Target -Recurse
}

function Set-DeploymentSupervisor([string]$Path, [string]$Text, [string]$Source) {
    if ($DryRun) { Write-Host "[dry run] install $Source -> $Path"; return }
    # Rewriting the file in place keeps its mode; the unit reads it only when it starts.
    [System.IO.File]::WriteAllText($Path, $Text)
}

function Read-DeploymentPointer([string]$Pointer) {
    if (-not (Test-Path -LiteralPath $Pointer)) { return '' }
    return ([string](Get-Content -Raw -LiteralPath $Pointer)).Trim()
}

function Test-NewestCommit([string]$Tip) {
    # Whether only docs regeneration commits follow $Commit on origin/main (#1345): the rule of the workflow's `guard`
    # (still_newest) from the release's own scripts/ci_gate.py, run with the live environment's Python; it needs only
    # the standard library. It reads the live checkout's git objects and changes nothing there.
    $activeVenv = Read-DeploymentPointer (Join-Path $deploy '.venv-path')
    if (-not $activeVenv) { $activeVenv = if ($onLinux) { Join-Path $InstallDir 'venv' } else { Join-Path $deploy '.venv' } }
    $rulePython = Join-Path $activeVenv $venvPython
    if (-not (Test-Path -LiteralPath $rulePython -PathType Leaf)) { throw "deployment Python is missing: $rulePython" }
    $rule = [System.IO.Path]::Combine($release, 'scripts', 'ci_gate.py')
    & $rulePython -I $rule still-newest --checkout $deploy --commit $Commit --tip $Tip | Out-Host
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0) { return $true }
    if ($exitCode -eq 3) { return $false }
    throw "could not judge the commits after $Commit on origin/main ($rule exit code $exitCode); refusing deployment"
}

function Test-DaemonHealth {
    try { return [bool](Invoke-RestMethod http://127.0.0.1:8100/health -TimeoutSec 3).ok } catch { return $false }
}

function Get-LinuxUnitState {
    # is-active prints the unit's state (active, inactive, failed, deactivating, ...); an unreachable manager, none.
    $shown = & systemctl --user is-active $DaemonUnit 2>$null
    $state = ([string]::Join("`n", [string[]]@($shown))).Trim()
    if ($state) { return $state }
    return 'unknown'
}

function Invoke-DryRunFailure([string]$Stage) {
    if ($DryRunFailure -eq $Stage) {
        $message = "simulated dry-run failure after $($Stage.Substring(5).ToLowerInvariant())"
        Write-Host "[dry run] $message"
        throw $message
    }
}

$release = (Resolve-Path -LiteralPath $ReleaseRoot).Path
$deploy = (Resolve-Path -LiteralPath $DeployDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $release '.git'))) { throw "release checkout is not a git repository: $release" }
if (-not (Test-Path -LiteralPath (Join-Path $deploy '.git'))) { throw "deploy checkout is not a git repository: $deploy" }
if ($onLinux) {
    # A runner service has no user session, so nothing sets XDG_RUNTIME_DIR. systemctl --user finds the user manager
    # through $XDG_RUNTIME_DIR (systemd/private, then the bus socket there), so DBUS_SESSION_BUS_ADDRESS is not needed.
    if (-not $env:XDG_RUNTIME_DIR) {
        $uid = (& id -u)
        if ($LASTEXITCODE -ne 0) { throw "could not resolve this user's uid (id exit code $LASTEXITCODE)" }
        $env:XDG_RUNTIME_DIR = "/run/user/$(([string]$uid).Trim())"
        Write-Host "[deploy] XDG_RUNTIME_DIR=$env:XDG_RUNTIME_DIR"
    }
    $supervisor = [System.IO.Path]::Combine($InstallDir, 'bin', 'run-daemon.sh')
    $unitProperties = @{}
    $shown = & systemctl --user show --property=LoadState $DaemonUnit
    if ($LASTEXITCODE -ne 0) {
        throw "could not read the user unit $DaemonUnit (systemctl --user exit code $LASTEXITCODE; is lingering on " +
            "and $env:XDG_RUNTIME_DIR this user's runtime directory?); refusing deployment"
    }
    foreach ($line in [string[]]@($shown)) {
        $name, $value = $line -split '=', 2
        if ($name) { $unitProperties[$name] = [string]$value }
    }
    if ($unitProperties['LoadState'] -ne 'loaded') {
        throw "user unit $DaemonUnit is not installed for this user (LoadState=$($unitProperties['LoadState'])); refusing deployment"
    }
    # A unit that runs another supervisor or checkout would never read the pointers this deployment switches. The
    # unit's arguments come from systemd's D-Bus API as a JSON array (`busctl --json`), so a path with spaces,
    # quotes or semicolons keeps its boundaries; the display form of ExecStart is never parsed.
    $unitObject = & busctl --user --json=short call org.freedesktop.systemd1 /org/freedesktop/systemd1 `
        org.freedesktop.systemd1.Manager GetUnit s $DaemonUnit
    if ($LASTEXITCODE -ne 0) { throw "could not look up $DaemonUnit on the user bus (busctl exit code $LASTEXITCODE); refusing deployment" }
    $unitPath = [string](([string]::Join("`n", [string[]]@($unitObject)) | ConvertFrom-Json).data[0])
    $execProperty = & busctl --user --json=short get-property org.freedesktop.systemd1 $unitPath `
        org.freedesktop.systemd1.Service ExecStart
    if ($LASTEXITCODE -ne 0) { throw "could not read the ExecStart of $DaemonUnit (busctl exit code $LASTEXITCODE); refusing deployment" }
    $execStart = [string]::Join("`n", [string[]]@($execProperty)) | ConvertFrom-Json -NoEnumerate
    $commands = @($execStart.data)
    if ($execStart.type -ne 'a(sasbttttuii)' -or $commands.Count -ne 1) {
        throw "$DaemonUnit has $($commands.Count) ExecStart commands, not one; refusing deployment"
    }
    # The installer's unit: /bin/bash <supervisor> <checkout> <config directory> <python> <log directory>.
    $unitArguments = [string[]]@($commands[0][1])
    if ($unitArguments.Count -ne 6 -or $unitArguments[0] -cne '/bin/bash' -or $unitArguments[1] -cne $supervisor -or
            $unitArguments[2] -cne $deploy) {
        throw "$DaemonUnit does not run $supervisor for $deploy; refusing deployment. ExecStart arguments: " +
            ($unitArguments | ConvertTo-Json -Compress)
    }
    if (-not (Test-Path -LiteralPath $supervisor)) { throw "daemon supervisor is missing: $supervisor" }
    # The sandbox network migration reads the same config the daemon does: the whole argument, checked as a path
    # (through .NET, which takes every character literally, as systemd does).
    $daemonConfigDir = $unitArguments[3]
    if (-not [System.IO.Path]::IsPathRooted($daemonConfigDir) -or
            -not [System.IO.File]::Exists([System.IO.Path]::Combine($daemonConfigDir, 'harness.yaml'))) {
        throw "the daemon's config directory $daemonConfigDir from $DaemonUnit holds no harness.yaml; refusing deployment"
    }
    Write-Host "[deploy] $DaemonUnit runs $supervisor"
}

$releaseCommit = Get-GitOutput -FailureMessage 'could not resolve Actions checkout HEAD' `
    -GitArguments @('-C', $release, 'rev-parse', 'HEAD')
if (-not $releaseCommit) { throw 'could not resolve Actions checkout HEAD: git returned no commit' }
if ($releaseCommit -ne $Commit) {
    throw "Actions checkout is $releaseCommit, expected $Commit"
}
$branch = Get-GitOutput -FailureMessage 'could not determine live checkout branch' `
    -GitArguments @('-C', $deploy, 'branch', '--show-current')
if (-not $branch) { throw 'live checkout must be on main; current branch is detached or unknown' }
if ($branch -ne 'main') { throw "live checkout must be on main, not $branch" }
$dirty = & git -C $deploy status --porcelain
if ($LASTEXITCODE -ne 0) { throw "could not inspect live checkout (git exit code $LASTEXITCODE)" }
if ($dirty) { throw "live checkout has uncommitted files; refusing deployment:`n$($dirty -join "`n")" }
$previousCommit = Get-GitOutput -FailureMessage 'could not resolve live checkout HEAD' `
    -GitArguments @('-C', $deploy, 'rev-parse', 'HEAD')
if (-not $previousCommit) { throw 'could not resolve live checkout HEAD: git returned no commit' }

Run git @('-C', $deploy, 'fetch', '--prune', 'origin', 'main')
if (-not $DryRun) {
    $remoteCommit = Get-GitOutput -FailureMessage 'could not resolve origin/main' `
        -GitArguments @('-C', $deploy, 'rev-parse', 'origin/main')
    if (-not $remoteCommit) { throw 'could not resolve origin/main: git returned no commit' }
    if ($remoteCommit -ne $Commit -and -not (Test-NewestCommit $remoteCommit)) {
        Write-Host "origin/main has moved to $remoteCommit; skipping obsolete deployment for $Commit"
        exit 0
    }
    & git -C $deploy merge-base --is-ancestor HEAD $Commit
    if ($LASTEXITCODE -ne 0) { throw "live checkout is not an ancestor of $Commit; refusing a non-fast-forward deployment" }
}
Write-Host '[deploy] guards passed'

$pinPath = [System.IO.Path]::Combine($release, 'tools', 'stables', 'pin.json')
if (-not (Test-Path -LiteralPath $pinPath)) { throw "Stables pin is missing: $pinPath" }
$stablesPin = Get-Content -Raw -LiteralPath $pinPath | ConvertFrom-Json
if ([string]$stablesPin.commit -notmatch '^[0-9a-f]{40}$') { throw "Stables pin names no commit: $pinPath" }
if (-not $StablesRelease) { $StablesRelease = Join-Path $release 'stables-release' }
$stablesIndex = [System.IO.Path]::Combine($StablesRelease, 'public', 'index.html')
if (-not (Test-Path -LiteralPath $stablesIndex)) { throw "Stables checkout has no $stablesIndex" }
$stablesCommit = Get-GitOutput -FailureMessage 'could not resolve the Stables checkout HEAD' `
    -GitArguments @('-C', $StablesRelease, 'rev-parse', 'HEAD')
if ($stablesCommit -ne $stablesPin.commit) {
    throw "Stables checkout is $stablesCommit, but tools/stables/pin.json pins $($stablesPin.tag) at $($stablesPin.commit)"
}
Write-Host "[deploy] Stables $($stablesPin.tag) verified"

$shaTag = "sha-$Commit"
$sandbox = "$Registry/agent-harness-sandbox:$shaTag"
$cli = "$Registry/agent-harness-cli:$shaTag"
$sandboxStable = 'agent-harness-sandbox:py312'
$cliStable = 'agent-harness-cli:1'
Run docker @('pull', $sandbox)
Run docker @('pull', $cli)

$deployParent = Split-Path $deploy -Parent
$deployName = Split-Path $deploy -Leaf
$stagedVenv = Join-Path $deployParent ".$deployName.venv.deploy-$Commit"
$managedStablesPrefix = Join-Path $deployParent ".$deployName.stables-"
$stagedStablesRoot = "$managedStablesPrefix$stablesCommit"
$stagedStables = Join-Path $stagedStablesRoot 'public'

# The egress proxies (ops/egress/compose.yaml) on Linux. Each service's container is harness-egress-<service>. A
# container does not follow its checkout by itself: `docker compose up` keeps one whose image tag was rebuilt under it,
# and a bind-mounted file that git rewrites (as a new file) stays the old one inside the container. So the deployment
# rebuilds their images and compares each container with the checkout, and recreates only the ones that differ.
$egressCompose = [System.IO.Path]::Combine($deploy, 'ops', 'egress', 'compose.yaml')
$egressInspectFormat = '{"status":{{json .State.Status}},"image":{{json .Image}},"tag":{{json .Config.Image}},' +
    '"hash":{{json (index .Config.Labels "com.docker.compose.config-hash")}},"mounts":{{json .Mounts}}}'
function Get-EgressServiceHashes {
    # Each service and compose's hash of its definition, which compose also labels each container it creates with.
    $shown = & docker compose -f $egressCompose config --hash '*'
    if ($LASTEXITCODE -ne 0) { throw "egress proxies: could not read $egressCompose (docker compose exit code $LASTEXITCODE)" }
    $hashes = [ordered]@{}
    foreach ($line in [string[]]@($shown)) {
        $name, $hash = ([string]$line).Trim() -split '\s+', 2
        if ($name -and -not $hash) { throw "egress proxies: could not determine the definition hash for $name" }
        if ($name) { $hashes[$name] = [string]$hash }
    }
    if (-not $hashes.Contains('sandbox')) { throw "egress proxies: $egressCompose defines no sandbox service" }
    return $hashes
}
function Get-EgressContainerNames {
    $shown = & docker ps --all --filter 'name=harness-egress-' --format '{{.Names}}'
    if ($LASTEXITCODE -ne 0) { throw "egress proxies: could not list their containers (docker exit code $LASTEXITCODE)" }
    return [string[]]@($shown | Where-Object { $_ } | ForEach-Object { ([string]$_).Trim() })
}
function Get-EgressDrift([string]$Service, [string]$DefinitionHash) {
    # Why the service's container does not run what the checkout describes: none when it does.
    $name = "harness-egress-$Service"
    $reasons = [System.Collections.Generic.List[string]]::new()
    $shown = & docker container inspect --format $egressInspectFormat $name
    if ($LASTEXITCODE -ne 0) { $reasons.Add("$name could not be inspected (docker exit code $LASTEXITCODE)"); return $reasons }
    $container = [string]::Join("`n", [string[]]@($shown)) | ConvertFrom-Json
    $running = $container.status -eq 'running'
    if (-not $running) { $reasons.Add("it is $($container.status)") }
    if ($container.hash -ne $DefinitionHash) { $reasons.Add('its definition in ops/egress/compose.yaml changed') }
    try {
        $tagged = Get-DockerImageId $container.tag
        if (-not $tagged) { throw "could not determine the image id for $($container.tag)" }
        if ($tagged -ne $container.image) { $reasons.Add("it runs image $($container.image), not $($container.tag) ($tagged)") }
    } catch { $reasons.Add($_.Exception.Message) }
    foreach ($mount in @($container.mounts | Where-Object { $_.Type -eq 'bind' })) {
        if (-not (Test-Path -LiteralPath $mount.Source -PathType Leaf)) {
            $reasons.Add("could not read the policy file $($mount.Source)")
            continue
        }
        if (-not $running) { continue }
        $wanted = (Get-FileHash -Algorithm SHA256 -LiteralPath $mount.Source).Hash.ToLowerInvariant()
        $read = & docker exec $name sha256sum $mount.Destination 2>$null
        $seen = if ($LASTEXITCODE -eq 0) { (([string]::Join(' ', [string[]]@($read))).Trim() -split '\s+')[0] } else { '' }
        if ($seen -ne $wanted) { $reasons.Add("it reads an older $($mount.Source) at $($mount.Destination)") }
    }
    return $reasons
}
function Test-EgressProxies {
    # Reruns verify the same services without rebuilding images or interrupting the active daemon.
    $hashes = Get-EgressServiceHashes
    $existing = Get-EgressContainerNames
    foreach ($service in $hashes.Keys) {
        if ($service -ne 'sandbox' -and "harness-egress-$service" -notin $existing) { continue }
        $reasons = @(Get-EgressDrift $service $hashes[$service])
        if ($reasons.Count -gt 0) {
            throw "harness-egress-$service does not match this release ($($reasons -join '; '))"
        }
    }
}
function Update-EgressProxies {
    # Returns the services it recreated. The provider proxies run only where the service profile installed them, so
    # one without a container is left out; the session sandbox's proxy runs on every install and is created if missing.
    if ($DryRun) {
        Write-Host "[dry run] docker compose -f $egressCompose build <sandbox and every installed proxy>"
        Write-Host "[dry run] docker compose -f $egressCompose up -d --no-build --no-deps --force-recreate <each one whose image, definition or mounted file changed>"
        return @()
    }
    $hashes = Get-EgressServiceHashes
    $existing = Get-EgressContainerNames
    $services = [System.Collections.Generic.List[string]]::new()
    foreach ($service in $hashes.Keys) {
        if ($service -eq 'sandbox' -or "harness-egress-$service" -in $existing) { $services.Add($service) }
        else { Write-Host "[deploy] egress proxy $service is not installed here; left alone" }
    }
    try { Run docker (@('compose', '-f', $egressCompose, 'build') + $services) | Out-Host }
    catch {
        throw "egress proxies: could not rebuild $($services -join ', ') ($($_.Exception.Message)); the running proxies " +
            'were not changed'
    }
    $stale = [ordered]@{}
    foreach ($service in $services) {
        $reasons = @(if ("harness-egress-$service" -in $existing) { Get-EgressDrift $service $hashes[$service] }
            else { 'it has no container' })
        if ($reasons.Count -gt 0) { $stale[$service] = $reasons -join '; ' }
    }
    if ($stale.Count -eq 0) {
        Write-Host "[deploy] egress proxies unchanged: $($services -join ', ')"
        return @()
    }
    foreach ($service in $stale.Keys) { Write-Host "[deploy] egress proxy ${service}: $($stale[$service])" }
    $recreate = [string[]]@($stale.Keys)
    $script:egressRecreateInitiated = $recreate
    try { Run docker (@('compose', '-f', $egressCompose, 'up', '-d', '--no-build', '--no-deps', '--force-recreate') + $recreate) | Out-Host }
    catch { throw "egress proxies: could not recreate $($recreate -join ', ') ($($_.Exception.Message))" }
    # A proxy that exits at once (a policy it cannot load) still lets `up` succeed, so each one is checked again.
    Start-Sleep -Seconds 2
    foreach ($service in $recreate) {
        $reasons = @(Get-EgressDrift $service $hashes[$service])
        if ($reasons.Count -gt 0) {
            throw "egress proxies: harness-egress-$service does not run this release after it was recreated ($($reasons -join '; '))"
        }
    }
    Write-Host "[deploy] egress proxies recreated: $($recreate -join ', ')"
    return $recreate
}

# A rerun of the live commit (#812). Its environment is the active one, which a deployment never restages or removes,
# so a commit that is fully deployed and healthy is a verified no-op, and anything less fails without touching it.
# That includes a pointer whose interpreter or Stables index is gone: /health answers without either, and redeploying
# would restage the very directories the running daemon uses, so the job fails naming them and leaves the unit up.
if (-not $DryRun -and $previousCommit -eq $Commit) {
    $mismatches = [System.Collections.Generic.List[string]]::new()
    $liveVenvTarget = Read-DeploymentPointer (Join-Path $deploy '.venv-path')
    if ($liveVenvTarget -ne $stagedVenv) { $mismatches.Add(".venv-path names '$liveVenvTarget', not $stagedVenv") }
    $liveStablesTarget = Read-DeploymentPointer (Join-Path $deploy '.stables-path')
    if ($liveStablesTarget -ne $stagedStables) {
        $mismatches.Add(".stables-path names '$liveStablesTarget', not $stagedStables")
    }
    foreach ($target in @((Join-Path $stagedVenv $venvPython), (Join-Path $stagedStables 'index.html'))) {
        if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { $mismatches.Add("$target is missing") }
    }
    foreach ($tags in @(@($sandbox, $sandboxStable), @($cli, $cliStable))) {
        try {
            if ((Get-DockerImageId $tags[0]) -ne (Get-DockerImageId $tags[1])) {
                $mismatches.Add("$($tags[1]) is not $($tags[0])")
            }
        } catch { $mismatches.Add($_.Exception.Message) }
    }
    if ($onLinux) {
        $releaseSupervisor = [System.IO.Path]::Combine($release, 'install', 'run-daemon.sh')
        if ([System.IO.File]::ReadAllText($releaseSupervisor) -cne [System.IO.File]::ReadAllText($supervisor)) {
            $mismatches.Add("$supervisor is not this release's install/run-daemon.sh")
        }
        $unitState = Get-LinuxUnitState
        if ($unitState -ne 'active') { $mismatches.Add("$DaemonUnit is $unitState") }
        try { Test-EgressProxies }
        catch { $mismatches.Add("egress proxies: $($_.Exception.Message)") }
    }
    if ($mismatches.Count -eq 0 -and -not (Test-DaemonHealth)) { $mismatches.Add('the daemon does not answer /health') }
    if ($mismatches.Count -gt 0) {
        throw "live checkout is already at $Commit, but its deployment is incomplete ($($mismatches -join '; ')); " +
            'refusing to redeploy over the active environment'
    }
    Write-Host "$Commit is already deployed and the daemon is healthy; nothing to do"
    exit 0
}

$previousSandboxImage = Get-DockerImageId $sandboxStable
$previousCliImage = Get-DockerImageId $cliStable

$liveVenv = Join-Path $deploy '.venv'
$venvPointer = Join-Path $deploy '.venv-path'
$venvPointerTemp = Join-Path $deployParent ".$deployName.venv-path-$Commit.tmp"
$hadVenvPointer = Test-Path -LiteralPath $venvPointer
if ($hadVenvPointer) {
    $pointerValue = Get-Content -Raw -LiteralPath $venvPointer
    if ($null -eq $pointerValue) { throw "deployment virtual environment pointer is empty: $venvPointer" }
    $previousVenv = ([string]$pointerValue).Trim()
    if (-not [System.IO.Path]::IsPathRooted($previousVenv) -or -not (Test-Path -LiteralPath $previousVenv)) {
        throw "deployment virtual environment pointer is invalid: $venvPointer"
    }
} elseif ($onLinux) {
    $previousVenv = Join-Path $InstallDir 'venv'
} else {
    $previousVenv = $liveVenv
}
$python = Join-Path $previousVenv $venvPython
if (-not (Test-Path -LiteralPath $python)) { throw "deployment Python is missing: $python" }
if (Test-Path -LiteralPath $stagedVenv) { throw "staged virtual environment already exists: $stagedVenv" }
if (Test-Path -LiteralPath $venvPointerTemp) { throw "temporary virtual environment pointer already exists: $venvPointerTemp" }
$requirements = Join-Path $release 'requirements.txt'
if (-not $DryRun -and -not (Test-Path -LiteralPath $requirements)) {
    throw "release requirements are missing: $requirements"
}

try {
    Run $python @('-m', 'venv', $stagedVenv)
    $stagedPython = Join-Path $stagedVenv $venvPython
    if (-not $DryRun -and -not (Test-Path -LiteralPath $stagedPython)) {
        throw "staged deployment Python is missing: $stagedPython"
    }
    Run $stagedPython @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', $requirements)
    # Optional tracing packages (#326); repomap stays opt-in.
    $telemetryRequirements = Join-Path $release 'requirements-telemetry.txt'
    if ($DryRun -or (Test-Path -LiteralPath $telemetryRequirements)) {
        Run $stagedPython @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', $telemetryRequirements)
    }
} catch {
    Remove-DeploymentDirectory $stagedVenv
    throw
}
Write-Host '[deploy] dependencies staged'

$stablesPointer = Join-Path $deploy '.stables-path'
$stablesPointerTemp = Join-Path $deployParent ".$deployName.stables-path-$Commit.tmp"
$hadStablesPointer = Test-Path -LiteralPath $stablesPointer
$previousStables = if ($hadStablesPointer) { ([string](Get-Content -Raw -LiteralPath $stablesPointer)).Trim() } else { '' }
$stablesChanged = ($previousStables -ne $stagedStables) -or `
    -not (Test-Path -LiteralPath (Join-Path $stagedStables 'index.html'))
if ($stablesChanged) {
    try {
        # A copy left by an interrupted deployment is never the active one here, so it is replaced.
        Remove-DeploymentDirectory $stagedStablesRoot
        Copy-DeploymentStables (Join-Path $StablesRelease 'public') $stagedStablesRoot
    } catch {
        Remove-DeploymentDirectory $stagedStablesRoot
        Remove-DeploymentDirectory $stagedVenv
        throw
    }
}
Write-Host '[deploy] Stables staged'

if ($onLinux) {
    $releaseSupervisor = [System.IO.Path]::Combine($release, 'install', 'run-daemon.sh')
    if (-not (Test-Path -LiteralPath $releaseSupervisor)) { throw "release supervisor is missing: $releaseSupervisor" }
    $supervisorText = [System.IO.File]::ReadAllText($releaseSupervisor)
    $previousSupervisorText = [System.IO.File]::ReadAllText($supervisor)
    $supervisorChanged = $supervisorText -cne $previousSupervisorText
}

if (-not $onLinux) {
    $restart = Join-Path $release 'ops\harness\restart-daemon.ps1'
    if (-not $DryRun) {
        try { . $restart }
        catch {
            Remove-DeploymentDirectory $stagedVenv
            if ($stablesChanged) { Remove-DeploymentDirectory $stagedStablesRoot }
            throw
        }
    }
}
function Wait-LinuxDaemonHealth {
    foreach ($i in 1..30) {
        Start-Sleep -Seconds 2
        if (Test-DaemonHealth) {
            Write-Host "daemon up after $($i * 2) s"
            return
        }
    }
    throw "daemon did not come back within 60 s; see journalctl --user -u $DaemonUnit and $InstallDir/logs"
}
function Stop-DeploymentDaemon {
    if ($onLinux) { Run systemctl @('--user', 'stop', $DaemonUnit); return }
    if ($DryRun) {
        Write-Host "[dry run] powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $restart -Mode Stop"
        return
    }
    Stop-HarnessDaemon
}
function Stop-RollbackDaemon {
    # Returns whether the daemon is stopped. On Linux a failed or unconfirmed stop is retried: the unit's supervisor
    # reads the pointers only when it starts, so one left running keeps the new environment whatever is restored.
    if (-not $onLinux -or $DryRun) { $null = Stop-DeploymentDaemon; return $true }
    foreach ($attempt in 1..3) {
        try { $null = Stop-DeploymentDaemon }
        catch { Write-Warning "[rollback] stop attempt $attempt failed: $($_.Exception.Message)" }
        $script:rollbackUnitState = Get-LinuxUnitState
        if ($script:rollbackUnitState -in 'inactive', 'failed') { return $true }
        if ($attempt -lt 3) { Start-Sleep -Seconds 2 }
    }
    return $false
}
function Start-DeploymentDaemon {
    if ($onLinux) {
        Run systemctl @('--user', 'start', $DaemonUnit)
        if (-not $DryRun) { Wait-LinuxDaemonHealth }
        return
    }
    if ($DryRun) {
        Write-Host "[dry run] powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $restart -Mode Start"
        return
    }
    Start-HarnessDaemon
}
function Test-SandboxNetworkVerified([switch]$CliNetworksOnly) {
    # Whether every CLI network that exists is internal with gateway mode isolated and, unless -CliNetworksOnly, the
    # configured sandbox network is a verified one (labelled, internal, gateway mode isolated), by the release's own
    # inspection; a failed or unreadable check counts as not verified.
    $only = [string[]]@(if ($CliNetworksOnly) { '--cli-networks' })
    $arguments = @('-m', 'harness.sandbox_migrate') + $only + @('--check', '--config-dir', $daemonConfigDir)
    if ($DryRun) { Write-Host "[dry run] $stagedPython $($arguments -join ' ')"; return $true }
    try { Push-Location -LiteralPath $deploy }
    catch { Write-Warning "[rollback] sandbox network check failed: $($_.Exception.Message)"; return $false }
    try {
        & $stagedPython @arguments | Out-Host
        return ($LASTEXITCODE -eq 0)
    } catch {
        Write-Warning "[rollback] sandbox network check failed: $($_.Exception.Message)"
        return $false
    } finally { Pop-Location }
}
function Invoke-CliNetworkMigration {
    # The release's CLI network migration, from the deploy checkout: its exit code and the last error it printed. Its
    # output is shown as it comes, its error lines on stderr. It exits 3 when it failed and left every CLI network as
    # it was before it (harness/sandbox_migrate.py, UNCHANGED_EXIT).
    $arguments = @('-m', 'harness.sandbox_migrate', '--cli-networks', '--config-dir', $daemonConfigDir)
    if ($DryRun) { Write-Host "[dry run] $stagedPython $($arguments -join ' ')"; return @{ Exit = 0; Error = '' } }
    $lastError = ''
    & $stagedPython @arguments 2>&1 | ForEach-Object {
        $line = "$_"
        if ($_ -is [System.Management.Automation.ErrorRecord]) {
            [Console]::Error.WriteLine($line)
            if ($line.StartsWith('error: ')) { $lastError = $line.Substring(7).Trim() }
        } else { Write-Host $line }
    }
    return @{ Exit = $LASTEXITCODE; Error = $lastError }
}
$egressRecreateInitiated = [string[]]@()
$egressRecreated = [string[]]@()
$stopInitiated = $false
$cliNetworkMaintenanceInitiated = $false
$cliNetworksUnchanged = $false
$unitStateBeforeStop = 'unknown'
$networkMaintenanceInitiated = $false
$venvSwitchInitiated = $false
$stablesSwitchInitiated = $false
$supervisorSwitchInitiated = $false
$mergeInitiated = $false
$imageRetagInitiated = $false
try {
    # Whether a daemon ran before this stop: only then are the CLI networks found at the migration ones it ran on.
    if ($onLinux -and -not $DryRun) { $unitStateBeforeStop = Get-LinuxUnitState }
    $stopInitiated = $true
    Stop-DeploymentDaemon
    Write-Host '[deploy] daemon stopped'
    Invoke-DryRunFailure 'AfterStop'

    $venvSwitchInitiated = $true
    Set-DeploymentPointer $venvPointer $venvPointerTemp $stagedVenv
    Write-Host '[deploy] virtual environment swapped'
    if ($stablesChanged) {
        $stablesSwitchInitiated = $true
        Set-DeploymentPointer $stablesPointer $stablesPointerTemp $stagedStables
    }
    Write-Host "[deploy] Stables $($stablesPin.tag) selected"
    if ($onLinux -and $supervisorChanged) {
        $supervisorSwitchInitiated = $true
        Set-DeploymentSupervisor $supervisor $supervisorText $releaseSupervisor
        Write-Host '[deploy] supervisor updated'
    }
    Invoke-DryRunFailure 'AfterSwap'

    $mergeInitiated = $true
    Run git @('-C', $deploy, 'merge', '--ff-only', $Commit)
    Write-Host '[deploy] checkout fast-forwarded'
    Invoke-DryRunFailure 'AfterMerge'

    $imageRetagInitiated = $true
    Run docker @('tag', $sandbox, $sandboxStable)
    Run docker @('tag', $cli, $cliStable)
    if ($onLinux) {
        # With the daemon stopped no backend container starts: give the CLI backends' internal networks and the
        # sandbox proxy's network the gateway options (docs/INSTALL.md, Sandbox network commands) before the proxies
        # are compared, so compose finds them as its file describes them. It refuses while a backend container still
        # uses one, and a failure rolls back; one that left every CLI network as it was says so with exit code 3.
        $cliNetworkMaintenanceInitiated = $true
        Push-Location -LiteralPath $deploy
        try { $cliMigration = Invoke-CliNetworkMigration }
        finally { Pop-Location }
        if ($cliMigration.Exit -ne 0) {
            $cliNetworksUnchanged = $cliMigration.Exit -eq 3
            $because = if ($cliMigration.Error) { ": $($cliMigration.Error)" } else { '' }
            throw "$stagedPython failed with exit code $($cliMigration.Exit)$because"
        }
        Write-Host '[deploy] CLI networks checked'
        # With the daemon stopped no network command runs through a proxy, so recreating one cuts none off.
        $egressRecreated = [string[]]@(Update-EgressProxies)
        # With the daemon stopped no command is admitted: give an existing sandbox network the gateway options.
        # It refuses while a command still runs, and a failure rolls back.
        $networkMaintenanceInitiated = $true
        Push-Location -LiteralPath $deploy
        try { Run $stagedPython @('-m', 'harness.sandbox_migrate', '--config-dir', $daemonConfigDir) }
        finally { Pop-Location }
        Write-Host '[deploy] sandbox network checked'
    }
    Start-DeploymentDaemon
    Write-Host '[deploy] daemon started and healthy'
    Invoke-DryRunFailure 'AfterStart'
} catch {
    $deploymentError = $_.Exception.Message
    if (-not $stopInitiated) {
        Remove-DeploymentDirectory $stagedVenv
        if ($stablesChanged) { Remove-DeploymentDirectory $stagedStablesRoot }
        throw
    }

    $rollbackErrors = [System.Collections.Generic.List[string]]::new()
    $rollbackUnitState = 'unknown'
    $daemonStopped = $false
    $stopFailure = ''
    try {
        $daemonStopped = Stop-RollbackDaemon
        if ($daemonStopped) { Write-Host '[rollback] stopped partially deployed daemon' }
        else {
            $stopFailure = "$DaemonUnit is still $rollbackUnitState after 3 attempts, on the new release's supervisor"
            Write-Warning "[rollback] $stopFailure; restarting it after the restore"
        }
    } catch {
        $stopFailure = $_.Exception.Message
    }
    # Whether the new release's supervisor is gone, so nothing runs the staged environment. Windows keeps its cleanup:
    # a running interpreter's files are locked there, so removing them fails instead of pulling them from under it.
    $stagedVenvReleased = (-not $onLinux) -or $daemonStopped

    # Once network maintenance began, the previous daemon starts again only on verified networks: the ones it began
    # on are checked with the release that ran the maintenance, before its checkout is restored. Health is no proof.
    # The one exception is a CLI network migration that failed and changed nothing, with no later step begun, while
    # the unit was active before the stop: the previous daemon ran on exactly those networks, and the check would
    # fail on them by design. It starts only once every restore step below worked, so it is the previous release.
    # The migration's code speaks only for its own run: after a stopped unit (an earlier deployment that left it
    # stopped), the networks are checked as after any other failure.
    $startOnUnchangedNetworks = $cliNetworksUnchanged -and $unitStateBeforeStop -eq 'active' -and
        $egressRecreateInitiated.Count -eq 0 -and -not $networkMaintenanceInitiated
    if ($cliNetworksUnchanged -and -not $startOnUnchangedNetworks) {
        Write-Host ("[rollback] $DaemonUnit was $unitStateBeforeStop before the deployment stopped it, so the CLI " +
            'networks are checked although their migration changed nothing')
    }
    $networkUnverified = if ($networkMaintenanceInitiated) { -not (Test-SandboxNetworkVerified) }
        elseif ($startOnUnchangedNetworks) {
            Write-Host ('[rollback] the CLI network migration changed nothing, so the previous daemon starts on the ' +
                'networks it ran on before the stop once the previous deployment is restored')
            $false
        }
        elseif ($cliNetworkMaintenanceInitiated) { -not (Test-SandboxNetworkVerified -CliNetworksOnly) }
        else { $false }
    if ($networkUnverified) {
        $rollbackErrors.Add("sandbox network: the sandbox network or a CLI network is not verified after the " +
            "failed network maintenance, so $DaemonUnit is left stopped. Fix the cause shown above, then deploy " +
            "$Commit again (its deployment runs harness sandbox migrate-network --cli-networks --config-dir " +
            "$daemonConfigDir and harness sandbox migrate-network --config-dir $daemonConfigDir) or run those " +
            "commands from release $Commit, and start the unit with systemctl --user start $DaemonUnit")
    }
    $notStartedBecause = if ($networkUnverified) { 'the sandbox network is not verified' } else { '' }
    $restoreErrorsFrom = $rollbackErrors.Count

    if ($mergeInitiated) {
        try {
            Run git @('-C', $deploy, 'reset', '--hard', $previousCommit)
            Write-Host "[rollback] restored checkout $previousCommit"
        } catch {
            $rollbackErrors.Add("checkout: $($_.Exception.Message)")
        }
    }

    try {
        if ($venvSwitchInitiated) {
            Restore-DeploymentPointer $venvPointer $venvPointerTemp $hadVenvPointer $previousVenv
        }
        Write-Host '[rollback] restored previous virtual environment'
    } catch {
        $rollbackErrors.Add("virtual environment: $($_.Exception.Message)")
    }

    try {
        if ($stablesSwitchInitiated) {
            Restore-DeploymentPointer $stablesPointer $stablesPointerTemp $hadStablesPointer $previousStables
        }
        Write-Host '[rollback] restored previous Stables'
    } catch {
        $rollbackErrors.Add("Stables: $($_.Exception.Message)")
    }

    if ($supervisorSwitchInitiated) {
        try {
            Set-DeploymentSupervisor $supervisor $previousSupervisorText 'the previous supervisor'
            Write-Host '[rollback] restored previous supervisor'
        } catch {
            $rollbackErrors.Add("supervisor: $($_.Exception.Message)")
        }
    }

    if ($imageRetagInitiated) {
        $imageRestoreFailed = $false
        try {
            Run docker @('tag', $previousSandboxImage, $sandboxStable)
            Write-Host '[rollback] restored previous sandbox image tag'
        } catch {
            $imageRestoreFailed = $true
            $rollbackErrors.Add("sandbox image tag: $($_.Exception.Message)")
        }
        try {
            Run docker @('tag', $previousCliImage, $cliStable)
            Write-Host '[rollback] restored previous CLI image tag'
        } catch {
            $imageRestoreFailed = $true
            $rollbackErrors.Add("CLI image tag: $($_.Exception.Message)")
        }
        if (-not $imageRestoreFailed) { Write-Host '[rollback] restored previous image tags' }
    }

    # Recreated egress proxies are not rolled back: they keep this release's images and policy files, which the
    # next deployment compares with its own checkout and recreates if they differ. One whose recreation failed may be
    # stopped or missing, and network commands fail until it runs again.
    $egressNote = ''
    if ($egressRecreated.Count -gt 0) {
        $egressNote = "; egress proxies $($egressRecreated -join ', ') keep release $Commit until the next deployment"
        Write-Warning "[rollback] egress proxies $($egressRecreated -join ', ') keep release $Commit"
    } elseif ($egressRecreateInitiated.Count -gt 0) {
        $rollbackErrors.Add("egress proxies: $($egressRecreateInitiated -join ', ') may be stopped or missing after " +
            "the failed recreation; start them from the checkout with docker compose -f $egressCompose up -d --build " +
            ($egressRecreateInitiated -join ' '))
    }

    if ($startOnUnchangedNetworks -and $rollbackErrors.Count -gt $restoreErrorsFrom) {
        $notStartedBecause = 'the previous deployment is not fully restored'
        $rollbackErrors.Add("CLI networks: the previous deployment is not fully restored, and $DaemonUnit runs on " +
            "CLI networks without the gateway options only as the previous release, so it is left stopped. Fix the " +
            "cause shown above, then deploy $Commit again or restore release $previousCommit, and start the unit " +
            "with systemctl --user start $DaemonUnit")
    }
    if ($notStartedBecause) {
        Write-Warning "[rollback] previous daemon not started: $notStartedBecause"
    } else { try {
        if ($onLinux) {
            # A start is a no-op on a unit that never stopped, so that one is restarted: either way a fresh supervisor
            # reads the restored pointers.
            $verb = if ($daemonStopped) { 'start' } else { 'restart' }
            Run systemctl @('--user', $verb, $DaemonUnit)
            $stagedVenvReleased = $true
            if (-not $daemonStopped) { Write-Host '[rollback] restarted the unit on the restored pointers' }
            if (-not $DryRun) { Wait-LinuxDaemonHealth }
        } else {
            Start-DeploymentDaemon
        }
        Write-Host '[rollback] previous daemon started and healthy'
    } catch { $rollbackErrors.Add("daemon restart: $($_.Exception.Message)") } }
    # A Linux restart replaced the supervisor the stop could not, so only a stop nothing recovered from is a failure.
    if ($stopFailure -and -not ($onLinux -and $stagedVenvReleased)) {
        $rollbackErrors.Insert(0, "daemon stop: $stopFailure")
    }

    # The new release's supervisor read both pointers when it started, so while it runs it keeps the staged
    # environment and Stables whatever the restored pointers name; both stay until it is replaced.
    $keptForSupervisor = [System.Collections.Generic.List[string]]::new()
    try {
        $activeVenv = if (Test-Path -LiteralPath $venvPointer) {
            ([string](Get-Content -Raw -LiteralPath $venvPointer)).Trim()
        } else { $liveVenv }
        if ($activeVenv -eq $stagedVenv) {
            $rollbackErrors.Add('staged environment cleanup: skipped because it is still the active virtual environment')
        } elseif (-not $stagedVenvReleased) {
            $keptForSupervisor.Add($stagedVenv)
        } else {
            Remove-DeploymentDirectory $stagedVenv
        }
    } catch { $rollbackErrors.Add("staged environment cleanup: $($_.Exception.Message)") }

    try {
        $activeStables = if (Test-Path -LiteralPath $stablesPointer) {
            ([string](Get-Content -Raw -LiteralPath $stablesPointer)).Trim()
        } else { '' }
        if ($stablesChanged -and $activeStables -ne $stagedStables) {
            if ($stagedVenvReleased) { Remove-DeploymentDirectory $stagedStablesRoot }
            else { $keptForSupervisor.Add($stagedStablesRoot) }
        }
    } catch { $rollbackErrors.Add("staged Stables cleanup: $($_.Exception.Message)") }

    if ($keptForSupervisor.Count -gt 0) {
        $kept = $keptForSupervisor -join ' and '
        $rollbackErrors.Add("staged environment cleanup: kept $kept because $DaemonUnit is still " +
            "$rollbackUnitState on the new release's supervisor, which read them at startup; the previous " +
            "deployment's files are restored, so run systemctl --user restart $DaemonUnit, then remove $kept")
    }

    if ($rollbackErrors.Count -gt 0) {
        throw "deployment failed after daemon stop ($deploymentError); rollback also failed: $($rollbackErrors -join '; ')$egressNote"
    }
    throw "deployment failed after daemon stop; previous deployment restored: $deploymentError$egressNote"
}

$managedVenvPrefix = Join-Path $deployParent ".$deployName.venv.deploy-"
if ($hadVenvPointer -and $previousVenv.StartsWith($managedVenvPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    try { Remove-DeploymentDirectory $previousVenv }
    catch { Write-Warning "deployment succeeded but old virtual environment cleanup failed: $($_.Exception.Message)" }
}

if ($stablesChanged -and $previousStables.StartsWith($managedStablesPrefix, [System.StringComparison]::OrdinalIgnoreCase) -and
        $previousStables -ne $stagedStables) {
    try { Remove-DeploymentDirectory (Split-Path $previousStables -Parent) }
    catch { Write-Warning "deployment succeeded but old Stables cleanup failed: $($_.Exception.Message)" }
}

Write-Host "Deployed $Commit"
Write-Host "  sandbox: $sandbox -> $sandboxStable"
Write-Host "  cli:     $cli -> $cliStable"
Write-Host "  stables: $($stablesPin.tag) ($stablesCommit) -> $stagedStables"
if ($onLinux) {
    $egressSummary = if ($egressRecreated.Count -gt 0) { "recreated $($egressRecreated -join ', ')" } else { 'unchanged' }
    Write-Host "  egress:  $egressSummary"
}
