#!/usr/bin/env bash
# Acceptance test for the container's egress lock and privileges.
# Run it on the host, against a running container. Works with macOS bash 3.2.
#
# Every "refused" check has a counterpart that must succeed, so that a dead
# network or a missing tool cannot pass for a working lock.
set -uo pipefail

usage() {
  cat <<'EOF'
Usage: .devcontainer/check.sh [--restart] [CONTAINER]

Checks the network lock and privileges of a running devcontainer, from the host.
Exits non-zero if any check fails.

  CONTAINER   Container name or ID. Default: the running container that was
              started from this workspace folder.
  --restart   Also restart the container and repeat the checks. This ends
              everything running in it, including agent sessions.
EOF
}

restart=0
container=
while [ $# -gt 0 ]; do
  case "$1" in
    --restart) restart=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) usage >&2; exit 2 ;;
    *) [ -z "$container" ] || { usage >&2; exit 2; }; container=$1 ;;
  esac
  shift
done

if [ -z "$container" ]; then
  workspace=$(cd "$(dirname "$0")/.." && pwd)
  container=$(docker ps -q --filter "label=devcontainer.local_folder=$workspace")
  case "$container" in
    '') echo "No running devcontainer found for $workspace" >&2; exit 2 ;;
    *[[:space:]]*) echo "Several containers match, name one:" "$container" >&2; exit 2 ;;
  esac
fi
if [ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null)" != true ]; then
  echo "Container '$container' is not running" >&2
  exit 2
fi

proxy=http://127.0.0.1:3128
failures=0

# Commands run by absolute path, so the container's PATH does not matter.
as_vscode() { docker exec -u vscode "$container" "$@" 2>/dev/null; }
as_proxy() { docker exec -u proxy "$container" "$@" 2>/dev/null; }
as_root() { docker exec -u root "$container" "$@" 2>/dev/null; }

curl_as() {
  local who=$1
  shift
  "as_$who" /usr/bin/curl -sS -o /dev/null --connect-timeout 5 --max-time 10 "$@"
}

pass() { echo "ok    $1"; }
bad() { echo "FAIL  $1"; failures=$((failures + 1)); }

# check NAME COMMAND...: passes if the command succeeds.
check() {
  local name=$1
  shift
  if "$@" >/dev/null; then pass "$name"; else bad "$name"; fi
}

# The proxy's own refusal, as opposed to any other failure. The proxy answers a
# refused HTTPS request with its dummy certificate, hence --insecure.
proxy_refuses() {
  local headers
  headers=$(curl_as vscode -x "$proxy" --insecure -D - "$1")
  grep -qi '^x-squid-error: ERR_ACCESS_DENIED' <<<"$headers"
}

# Both requests open a tunnel to github.com. Only the server name differs.
server_name_checked() {
  curl_as vscode -x "$proxy" --connect-to gist.github.com:443:github.com:443 https://gist.github.com/ || return 1
  ! curl_as vscode -x "$proxy" --insecure --connect-to example.com:443:github.com:443 https://example.com/
}

# The proxy user may open the same connection that vscode may not.
direct_refused() {
  curl_as proxy --noproxy '*' --insecure https://1.1.1.1/ || return 1
  ! curl_as vscode --noproxy '*' --insecure https://1.1.1.1/ &&
    ! curl_as vscode --noproxy '*' http://1.1.1.1/
}

dns_refused() {
  as_proxy /usr/bin/dig +time=3 +tries=2 github.com >/dev/null || return 1
  ! as_vscode /usr/bin/dig +time=2 +tries=1 github.com >/dev/null &&
    ! as_vscode /usr/bin/dig +tcp +time=2 +tries=1 github.com >/dev/null &&
    ! as_vscode /usr/bin/dig +time=2 +tries=1 @1.1.1.1 github.com >/dev/null
}

ipv6_locked() {
  as_root /bin/sh -c '[ ! -e /proc/net/if_inet6 ] || /usr/sbin/ip6tables -S OUTPUT' >"$scratch" || return 1
  [ ! -s "$scratch" ] || grep -q '^-P OUTPUT DROP' "$scratch"
}

no_new_privs() {
  as_vscode /usr/bin/grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
}

# `sudo -l` succeeds if any command at all is allowed.
sudo_unavailable() {
  as_vscode /usr/bin/test -x /usr/bin/sudo && ! as_vscode /usr/bin/sudo -n -l
}

lock_files_protected() {
  # shellcheck disable=SC2016  # expands in the container
  as_vscode /bin/sh -c '
    for f in /etc/squid/squid.conf /etc/squid/allowed-domains.acl /usr/local/sbin/devc-lock \
      /etc/claude-code/managed-settings.json /usr/local/lib/devc/bash-guard.py \
      /usr/local/bin/agy /usr/local/lib/devc/antigravity-settings.json \
      /etc/antigravity/admin_settings.json; do
      [ -e "$f" ] && [ ! -w "$f" ] && [ ! -w "${f%/*}" ] || exit 1
    done'
}

permission_mode_set() {
  as_vscode /usr/local/bin/python3 -I -c '
import json
permissions = json.load(open("/etc/claude-code/managed-settings.json"))["permissions"]
assert permissions["defaultMode"] == "auto"
assert permissions["disableBypassPermissionsMode"] == "disable"'
}

# The managed copy of the Bash guard runs, and tells the two commands apart.
managed_guard_works() {
  # shellcheck disable=SC2016  # expands in the container
  as_vscode /bin/sh -c '
    decide() {
      echo "{\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"$1\"}}" |
        /usr/local/bin/python3 -I /usr/local/lib/devc/bash-guard.py
    }
    denied=$(decide "sudo true") && allowed=$(decide "echo ok") || exit 1
    case $denied in *\"deny\"*) [ -z "$allowed" ] ;; *) exit 1 ;; esac'
}

# No directory that vscode can write to may come before the system directories,
# because root uses the same PATH.
root_path_safe() {
  # shellcheck disable=SC2016  # expands in the container
  as_vscode /bin/sh -c '
    IFS=:
    for d in $PATH; do
      [ ! -w "$d" ] || exit 1
      [ "$d" != /usr/bin ] || exit 0
    done
    exit 1'
}

config_read_only() {
  local dir
  dir=$(docker inspect -f '{{range .Mounts}}{{if not .RW}}{{println .Destination}}{{end}}{{end}}' "$container" |
    grep '/\.devcontainer$') || return 1
  as_vscode /usr/bin/test -e "$dir/devcontainer.json" || return 1
  # shellcheck disable=SC2016  # expands in the container
  ! as_vscode /bin/sh -c ': >>"$1/devcontainer.json"' sh "$dir"
}

antigravity_starts() {
  as_vscode /usr/local/bin/agy --version | grep -q "^[0-9]"
}

run_checks() {
  check "allowed host works" curl_as vscode -x "$proxy" --fail https://api.github.com/zen
  check "Gemini API reachable" curl_as vscode -x "$proxy" https://generativelanguage.googleapis.com/
  check "other host refused" proxy_refuses https://example.com/
  check "raw IP address refused" proxy_refuses https://140.82.112.3/
  check "plain HTTP refused" proxy_refuses http://github.com/
  check "TLS server name checked" server_name_checked
  check "direct connection refused" direct_refused
  check "DNS refused" dns_refused
  check "IPv6 locked" ipv6_locked
  check "no-new-privileges set" no_new_privs
  check "sudo unavailable" sudo_unavailable
  check "lock and policy files not writable" lock_files_protected
  check "auto mode set, bypass mode off" permission_mode_set
  check "managed Bash guard works" managed_guard_works
  check "Antigravity starts" antigravity_starts
  check "root's PATH not writable" root_path_safe
  check ".devcontainer read-only" config_read_only
}

wait_for_proxy() {
  local i=0
  while [ $i -lt 30 ]; do
    as_vscode /bin/bash -c 'exec 3<>/dev/tcp/127.0.0.1/3128' && return 0
    sleep 1
    i=$((i + 1))
  done
  return 1
}

scratch=$(mktemp)
trap 'rm -f "$scratch"' EXIT

run_checks
if [ "$restart" -eq 1 ]; then
  echo "--- restarting $container"
  if docker restart "$container" >/dev/null; then
    check "proxy up after restart" wait_for_proxy
    run_checks
  else
    bad "container restarts"
  fi
fi

if [ "$failures" -gt 0 ]; then
  echo "$failures check(s) failed; see 'docker logs $container' and .devcontainer/README.md" >&2
  exit 1
fi
echo "All checks passed"
