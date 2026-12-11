#!/usr/bin/env bash
# Log a hosted-provider CLI in inside its isolated Docker volume.
#
# Claude Code and Cursor keep the credential apart from their state, so one login (harness-login-<backend>) serves
# the owner's sessions and every App. Codex can't: the owner's login is harness-auth-codex and each App needs its own
# (`login.sh codex --app <app id>`, #371); Codex stays unavailable to an App until then.
set -euo pipefail

usage() {
    echo "usage: $0 claude|codex|cursor [--app APP_ID] [--status|--logout|--token] [--token-file FILE] [--image IMAGE]" >&2
    exit 64
}

[[ $# -ge 1 ]] || usage
backend=$1
shift
mode=login
image=agent-harness-cli:1
token_file=/var/lib/agent-harness/secrets/claude-oauth-token
app=
while [[ $# -gt 0 ]]; do
    case "$1" in
        --app) shift; [[ $# -gt 0 ]] || usage; app=$1 ;;
        --status) mode=status ;;
        --logout) mode=logout ;;
        --token) mode=token ;;
        --token-file) shift; [[ $# -gt 0 ]] || usage; token_file=$1 ;;
        --image) shift; [[ $# -gt 0 ]] || usage; image=$1 ;;
        *) usage ;;
    esac
    shift
done

# auth_dir: where the login volume is mounted. Claude and Cursor get a throwaway state directory in the container.
case "$backend" in
    claude)
        auth_dir=/home/agent/.claude-login
        env_args=(-e CLAUDE_CONFIG_DIR=/home/agent/.claude -e CLAUDE_SECURESTORAGE_CONFIG_DIR=/home/agent/.claude-login)
        login_cmd=(claude auth login --claudeai)
        status_cmd=(claude auth status)
        logout_cmd=(claude auth logout)
        ;;
    codex)
        auth_dir=/home/agent/.codex
        env_args=(-e CODEX_HOME=/home/agent/.codex)
        login_cmd=(codex login --device-auth)
        status_cmd=(codex login status)
        logout_cmd=(codex logout)
        ;;
    cursor)
        # Cursor's login is $XDG_CONFIG_HOME/cursor/auth.json (~/.config/cursor).
        auth_dir=/home/agent/.config/cursor
        env_args=(-e NO_OPEN_BROWSER=1)
        login_cmd=(agent login)
        status_cmd=(agent status)
        logout_cmd=(agent logout)
        ;;
    *) usage ;;
esac

if [[ -n $app ]]; then
    if [[ $backend != codex ]]; then
        echo "$backend has one login for every App; run it without --app" >&2
        exit 64
    fi
    # The daemon's App ids (k-<hex>) are their own volume name part (harness/cli_domains.py domain_slug).
    if [[ ! $app =~ ^[a-z0-9][a-z0-9_.-]{0,47}$ || $app =~ ^h-[0-9a-f]{24}$ ]]; then
        echo "not an App id: $app" >&2
        exit 64
    fi
    volume="harness-cli-codex-app-$app"
elif [[ $backend == codex ]]; then
    volume=harness-auth-codex
else
    volume="harness-login-$backend"
fi

docker image inspect "$image" >/dev/null 2>&1 || {
    echo "image $image not found; run install/install.sh --profile service first" >&2
    exit 1
}
[[ $(docker inspect -f '{{.State.Running}}' "harness-egress-$backend" 2>/dev/null || true) == true ]] || {
    echo "proxy harness-egress-$backend is not running" >&2
    exit 1
}

# The daemon starts no CLI container on a network that isn't isolated (harness/sandbox.py cli_network_problem), and
# neither does this script: Docker Engine 28.0 or newer, and the network internal with both gateway options and no
# gateway address.
network="harness-cli-$backend"
gateway_v4=com.docker.network.bridge.gateway_mode_ipv4=isolated
gateway_v6=com.docker.network.bridge.gateway_mode_ipv6=isolated
network_problem() {
    local version shown driver internal v4 v6 ipam found=""
    local version_re='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(\+[0-9A-Za-z][0-9A-Za-z.~-]*)?$'
    local gateway_re='"Gateway":"[^"]+"'
    version=$(docker version --format '{{.Server.Version}}' 2>/dev/null) || version=
    if [[ ! $version =~ $version_re ]]; then
        echo "could not read the Docker Engine version: the CLI backend networks need 28.0 or newer for $gateway_v4 and $gateway_v6"
        return 0
    fi
    if (( BASH_REMATCH[1] < 28 )); then
        echo "Docker Engine $version is too old: the CLI backend networks need 28.0 or newer for $gateway_v4 and $gateway_v6"
        return 0
    fi
    if ! shown=$(docker network inspect --format "{{.Driver}}|{{.Internal}}|{{index .Options \"${gateway_v4%=*}\"}}|{{index .Options \"${gateway_v6%=*}\"}}|{{json .IPAM.Config}}" "$network" 2>&1); then
        if [[ $shown == *"not found"* ]]; then echo "network $network does not exist"; else echo "could not inspect network $network: $shown"; fi
        return 0
    fi
    IFS='|' read -r driver internal v4 v6 ipam <<<"$shown"
    [[ $driver == bridge ]] || found="$found; driver '$driver', not bridge"
    [[ $internal == true ]] || found="$found; not internal"
    [[ $v4 == isolated ]] || found="$found; lacks $gateway_v4"
    [[ $v6 == isolated ]] || found="$found; lacks $gateway_v6"
    if [[ $ipam =~ $gateway_re ]]; then found="$found; has a gateway address"; fi
    if [[ -n $found ]]; then
        echo "network $network is not isolated (${found#; }): it must be internal with $gateway_v4 and $gateway_v6 (Docker Engine 28.0 or newer). Stop the daemon and run: harness sandbox migrate-network --cli-networks"
    fi
    return 0
}
problem=$(network_problem)
if [[ -n $problem ]]; then
    echo "the login can't start: $problem" >&2
    exit 1
fi

show_token_status() {
    if [[ ! -s $token_file ]]; then echo "token: not set (run login.sh claude --token)"; return; fi
    if [[ -r $token_file.expires ]]; then
        end=$(tr -d '[:space:]' <"$token_file.expires")
        left=$(( ( $(date -d "$end" +%s) - $(date +%s) ) / 86400 ))
        note=; [[ $left -le 30 ]] && note=" ($left days left: reissue with --token)"
        echo "token: present, expires $end$note"
    else echo "token: present, expiry unknown"; fi
}

mount_args=(-v "$volume:$auth_dir")
tty_args=(-it)
command=("${login_cmd[@]}")
case $mode in
    status) tty_args=(); command=("${status_cmd[@]}") ;;
    logout) command=("${logout_cmd[@]}") ;;
    token)
        # The owner's long-lived token (#390), for the owner's own sessions only. No volume: setup-token only prints it.
        [[ $backend == claude ]] || { echo "--token is for claude only" >&2; exit 64; }
        mount_args=(); env_args=(); command=(claude setup-token) ;;
esac

if [[ $mode != token ]]; then
    docker volume create "$volume" >/dev/null
    # A volume mounted where the image has no directory starts out root's; hand it to the agent user.
    docker run --rm --network none --user 0:0 -v "$volume:/login" "$image" chown 1000:1000 /login
fi

run_in_sandbox() {
    docker run --rm "${tty_args[@]}" --network "harness-cli-$backend"         -e "HTTPS_PROXY=http://harness-egress-$backend:8888"         -e "HTTP_PROXY=http://harness-egress-$backend:8888" -e NO_PROXY=localhost,127.0.0.1         "${env_args[@]}" "${mount_args[@]}" "$image" "${command[@]}"
}

if [[ $mode == token ]]; then
    run_in_sandbox
    # setup-token printed the token: store what the owner pastes back (owner-only file, expiry beside it).
    read -r -s -p "Paste the token it printed (input hidden): " pasted
    echo
    [[ -n $pasted ]] || { echo "no token entered" >&2; exit 1; }
    mkdir -p "$(dirname "$token_file")"
    (umask 077; printf '%s' "$pasted" >"$token_file"; date -d "+1 year" +%F >"$token_file.expires")
    unset pasted
    show_token_status
    exit 0
fi

status=0
run_in_sandbox || status=$?
if [[ $mode == status && $backend == claude ]]; then show_token_status; fi
exit "$status"
