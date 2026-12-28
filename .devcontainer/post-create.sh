#!/usr/bin/env bash
set -euo pipefail

# Runs as vscode, without sudo: anything that needs root belongs in the
# Dockerfile or in devc-lock/.

# The image creates these directories owned by vscode, and new volumes inherit
# that. Stop here if one is not writable, rather than fail obscurely later.
for dir in "$HOME/.claude" "$HOME/.codex" "$HOME/.gemini" "$HOME/.config/gh" "$HOME/.cache"; do
  if [ ! -w "$dir" ]; then
    echo "error: $dir is not writable by $(id -un); see 'Extra volumes' in .devcontainer/README.md" >&2
    exit 1
  fi
done

# gh's login is on a named volume, but the setting that lets git use it is in
# ~/.gitconfig, which a rebuild wipes. Put it back, or fetch and push fail.
# --force also sets it while gh is logged out, so a later login is enough.
gh auth setup-git --hostname github.com --force ||
  echo "warning: 'gh auth setup-git' failed, so git fetch and push may not work." >&2

# Claude Code keeps auth + project state in ~/.claude.json, which it rewrites
# atomically (temp file + rename) — that clobbers any symlink shim into a real
# file in the non-persisted home dir, losing state on rebuild. Instead point
# CLAUDE_CONFIG_DIR (set in devcontainer.json) at the persisted .claude volume
# so Claude writes .claude.json directly onto the volume; nothing to do here.

# The container entrypoint starts the egress proxy (devc-lock/lock.sh), but the
# devcontainer CLI does not wait for the entrypoint to finish.
for attempt in $(seq 1 30); do
  if (exec 3<>/dev/tcp/127.0.0.1/3128) 2>/dev/null; then
    break
  fi
  if [ "$attempt" -eq 30 ]; then
    echo "error: the egress proxy is not running; see 'docker logs' for this container" >&2
    exit 1
  fi
  sleep 1
done

# Install Codex CLI into the user's persisted CODEX_HOME (~/.codex). Codex powers
# the automated reviewer Stop hook (.claude/hooks/codex-review.py). The standalone
# installer keeps package metadata under CODEX_HOME, so install after the ~/.codex
# named volume is mounted instead of baking it into the image. The installer +
# binary are fetched from chatgpt.com, which the egress allowlist permits.
mkdir -p "$HOME/.local/bin"
if ! command -v codex >/dev/null 2>&1; then
  install_codex() {
    release="$1"
    for attempt in 1 2 3; do
      installer_path="$(mktemp)"
      curl -fsSL https://chatgpt.com/codex/install.sh -o "$installer_path"
      if CODEX_NON_INTERACTIVE=1 CODEX_INSTALL_DIR="$HOME/.local/bin" sh "$installer_path" --release "$release"; then
        rm -f "$installer_path"
        return 0
      fi
      rm -f "$installer_path"

      if [ "$attempt" -lt 3 ]; then
        sleep $((attempt * 5))
      fi
    done
    return 1
  }

  codex_release="${CODEX_RELEASE:-latest}"
  if ! install_codex "$codex_release"; then
    fallback_release="0.180.0"
    if [ "$codex_release" = "$fallback_release" ]; then
      exit 1
    fi

    echo "warning: Codex CLI install failed for '$codex_release'; retrying with $fallback_release" >&2
    install_codex "$fallback_release"
  fi
fi

# Install Claude Code via the native installer. The npm global method (and the
# claude-code devcontainer feature that used it) is deprecated and froze the CLI
# at image-build time, leaving the container behind the host. The native
# installer drops the binary in ~/.local/bin — first on PATH — and ~/.local is
# not a persisted volume, so reinstall on every create to pull the latest. The
# background auto-updater is left enabled so long-lived containers keep current
# too; both the install script and the updater reach claude.ai, which is in the
# egress allowlist (allowed-domains.acl).
if [ ! -x "$HOME/.local/bin/claude" ]; then
  for attempt in 1 2 3; do
    if curl -fsSL https://claude.ai/install.sh | bash; then
      break
    fi
    if [ "$attempt" -lt 3 ]; then
      sleep $((attempt * 5))
    fi
  done
  # A failed install means *no* claude at all. Fail the create loudly (like the
  # Codex block above) instead of letting the container come up silently missing
  # its primary tool.
  if [ ! -x "$HOME/.local/bin/claude" ]; then
    echo "error: Claude Code native install failed after 3 attempts" \
         "(claude.ai unreachable or missing from the egress allowlist?);" \
         "aborting container create" >&2
    exit 1
  fi
fi

# Install Antigravity's latest release, checked against the SHA-256 that GitHub
# lists for the file. /usr/local/bin/agy starts it. The container is usable
# without it, so a failure is only a warning.
install_antigravity() (
  set -e
  case "$(uname -m)" in
    aarch64|arm64) file=agy_cli_linux_arm64.tar.gz ;;
    x86_64) file=agy_cli_linux_x64.tar.gz ;;
    *) echo "error: no Antigravity release for $(uname -m)" >&2; exit 1 ;;
  esac
  dir="$(mktemp -d)"
  trap 'rm -rf "$dir"' EXIT
  curl -fsSL --retry 3 -m 60 -o "$dir/release.json" \
    https://api.github.com/repos/google-antigravity/antigravity-cli/releases/latest
  url="$(jq -er --arg file "$file" \
    '.assets[] | select(.name == $file) | .browser_download_url' "$dir/release.json")"
  sum="$(jq -er --arg file "$file" \
    '.assets[] | select(.name == $file) | .digest | capture("^sha256:(?<sum>[0-9a-f]{64})$").sum' "$dir/release.json")"
  curl -fsSL --retry 3 --retry-max-time 300 -m 900 -o "$dir/$file" "$url"
  echo "$sum  $dir/$file" | sha256sum --check --quiet
  tar -xzf "$dir/$file" -C "$dir" antigravity
  install -D -m 0755 "$dir/antigravity" "$HOME/.local/share/antigravity/antigravity"
)
if [ ! -x "$HOME/.local/share/antigravity/antigravity" ]; then
  # Not `if ! install_antigravity`: bash ignores `set -e` inside a condition.
  set +e
  install_antigravity
  installed=$?
  set -e
  if [ "$installed" -ne 0 ]; then
    echo "warning: Antigravity could not be installed, so 'agy' does not work." >&2
  fi
fi

# Antigravity reads this file in every project. It runs the Bash guard before each command.
install -D -m 0644 .devcontainer/antigravity-hooks.json "$HOME/.gemini/config/hooks.json"

# `uv` gives skills/tooling fast, isolated Python environments; pre-commit runs
# the repo's hooks if a .pre-commit-config.yaml is present. ~/.local is not a
# persisted volume, so this reinstalls on each create — same as claude/codex.
pip install --user --upgrade pip pre-commit uv

if [ -f .pre-commit-config.yaml ]; then
  pre-commit install
fi

# Install the committed git hooks (currently .githooks/pre-push: the Codex review
# that catches subagent-authored PRs before they leave the machine — see
# .claude/hooks/codex-review.py --pre-push). We drop a thin shim into the active
# hooks dir rather than set core.hooksPath=.githooks, so the pre-commit
# framework's own hooks keep working if .pre-commit-config.yaml is ever added
# (a relative hooksPath would shadow them). The shim execs the committed hook, so
# edits to .githooks/ take effect without re-running this script.
#
# Migrate off the former relative-hooksPath mechanism: a stale `core.hooksPath
# = .githooks` would make Git ignore the shim we install below.
if [ "$(git config --get core.hooksPath || true)" = ".githooks" ]; then
  git config --unset core.hooksPath
fi
# Install into the active hooks dir: an explicit absolute core.hooksPath when one
# is set (some setups point it at .git/hooks), else the shared .git/hooks default
# — both are used by every linked worktree, so one install covers them all.
hooks_dir="$(git config --get core.hooksPath || true)"
case "$hooks_dir" in
  /*) : ;;  # absolute hooksPath -> install there
  *)  hooks_dir="$(git rev-parse --git-common-dir)/hooks" ;;  # unset/relative -> default
esac
mkdir -p "$hooks_dir"
for hook in pre-push; do
  [ -f ".githooks/$hook" ] || continue
  dest="$hooks_dir/$hook"
  if [ -e "$dest" ] && ! grep -q 'devc:githooks-shim' "$dest" 2>/dev/null; then
    echo "warning: $dest already exists and isn't our shim; leaving it in place" >&2
    continue
  fi
  cat > "$dest" <<'SHIM'
#!/usr/bin/env bash
# devc:githooks-shim — auto-generated by .devcontainer/post-create.sh.
# Delegates to the committed .githooks/<name> of whichever worktree is pushing,
# so the hook logic always tracks the checkout (and survives .githooks edits).
root="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
name="$(basename "$0")"
[ -x "$root/.githooks/$name" ] || exit 0
exec "$root/.githooks/$name" "$@"
SHIM
  chmod +x "$dest"
done

# Warn if the gh token is sitting in plaintext on disk. Headless devcontainers
# have no system keyring, so `gh auth login` defaults to plaintext storage in
# ~/.config/gh/hosts.yml — which now persists across rebuilds via the
# gh-config-* named volume. Surface this so the user can opt into GH_TOKEN
# or a credential helper if the tradeoff isn't acceptable.
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  if grep -qE '^[[:space:]]+oauth_token:' "$HOME/.config/gh/hosts.yml" 2>/dev/null; then
    echo "warning: gh auth token stored in plaintext at ~/.config/gh/hosts.yml" >&2
    echo "         (persisted via the gh-config-* volume across container rebuilds)" >&2
  fi
fi
