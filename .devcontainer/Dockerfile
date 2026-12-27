# Refresh the digest (multi-arch index): docker buildx imagetools inspect mcr.microsoft.com/devcontainers/python:3-3.12-trixie
FROM mcr.microsoft.com/devcontainers/python:3-3.12-trixie@sha256:4c12f5b63120240d923320ddc16fb8a386d4a5e35236f3d0b6e5c2c170355041

# Bake tooling and firewall deps into the image: the running container has no
# sudo and no access to the apt mirrors.
#
# This is the project-agnostic baseline. Add project-specific tools (ffmpeg,
# imagemagick, a language toolchain, ...) at the marker, and allowlist any new
# network endpoints they need in allowed-domains.acl.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ripgrep \
      fd-find \
      jq \
      curl \
      bind9-dnsutils \
      # --- Egress lock: keep these ---
      iptables \
      openssl \
      squid-openssl \
      # --- Project-specific packages: add yours below, one per line ---
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf "$(command -v fdfind)" /usr/local/bin/fd

# Directories for the config volumes and caches, owned by vscode: a new named
# volume takes over the ownership of the directory it is mounted on. Add a line
# for every volume you add to `mounts` in devcontainer.json.
RUN install -d -o vscode -g vscode \
      /home/vscode/.claude \
      /home/vscode/.codex \
      /home/vscode/.gemini \
      /home/vscode/.config \
      /home/vscode/.config/gh \
      /home/vscode/.cache

# post-create.sh installs Codex into ~/.local/bin; make it visible to shells
# that do not have that directory on PATH.
RUN ln -s /home/vscode/.local/bin/codex /usr/local/bin/codex

# Egress proxy: our config instead of the distro's, and the dummy certificate
# that squid.conf explains. devc-lock/ starts the proxy and loads the firewall.
COPY .devcontainer/squid.conf .devcontainer/allowed-domains.acl /etc/squid/
RUN chown root:root /etc/squid/squid.conf /etc/squid/allowed-domains.acl \
 && chmod 0644 /etc/squid/squid.conf /etc/squid/allowed-domains.acl \
 && openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
      -subj "/CN=blocked by the devcontainer allowlist" \
      -keyout /etc/squid/dummy.pem -out /tmp/dummy.crt \
 && cat /tmp/dummy.crt >> /etc/squid/dummy.pem \
 && rm /tmp/dummy.crt \
 && chmod 0600 /etc/squid/dummy.pem

# Let root read the proxy logs: it lacks the capability to override permissions.
RUN chown proxy:root /var/log/squid && chmod 2750 /var/log/squid

# Antigravity: its start script, and rules that a session cannot edit. The admin
# file limits what --dangerously-skip-permissions can approve.
COPY .devcontainer/antigravity/agy.sh /usr/local/bin/agy
COPY .devcontainer/antigravity/settings.json /usr/local/lib/devc/antigravity-settings.json
COPY .devcontainer/antigravity/admin_settings.json /etc/antigravity/admin_settings.json
RUN chown root:root /usr/local/bin/agy /etc/antigravity /etc/antigravity/admin_settings.json \
 && chmod 0755 /usr/local/bin/agy /etc/antigravity \
 && chmod 0644 /etc/antigravity/admin_settings.json /usr/local/lib/devc/antigravity-settings.json

# Claude Code policy that a session cannot edit: the credential rules and a
# root-owned copy of the Bash guard. Rebuild after changing either file. The last
# line fails the build if the guard does not run, because Claude Code would then
# block every command.
COPY .devcontainer/managed-settings.json /etc/claude-code/managed-settings.json
COPY .claude/hooks/bash-guard.py /usr/local/lib/devc/bash-guard.py
RUN chown -R root:root /etc/claude-code /usr/local/lib/devc \
 && chmod 0755 /etc/claude-code /usr/local/lib/devc \
 && chmod 0644 /etc/claude-code/managed-settings.json /usr/local/lib/devc/bash-guard.py \
 && echo '{"tool_name":"Bash","tool_input":{"command":"sudo true"}}' \
      | /usr/local/bin/python3 -I /usr/local/lib/devc/bash-guard.py | grep -q '"deny"'
