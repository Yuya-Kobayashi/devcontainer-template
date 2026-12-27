# devcontainer-template

A starter repository for projects driven by **Claude Code**, **Codex** and
optionally Google's **Antigravity** inside a locked-down dev container. Clone it, rename, and start building — the container,
egress firewall, agent permissions, and automated Codex review are already wired
up.

## Prerequisites

- **A Docker engine that allows added Linux capabilities.** The firewall needs
  `NET_ADMIN` (set in `.devcontainer/devcontainer.json` → `runArgs`), and the
  container stops if the firewall cannot be loaded. [OrbStack](https://orbstack.dev),
  Docker Desktop, and Colima all work; fully rootless Docker generally does not.
- **One way to open the container** — either:
  - **VS Code** with the **Dev Containers** extension (`ms-vscode-remote.remote-containers`), or
  - the **Dev Containers CLI**: `npm install -g @devcontainers/cli` (needs Node ≥ 22.12).
- **Nothing else on the host.** Claude Code, Codex, Antigravity, `gh`, `uv`, and the
  firewall are all installed *inside* the container; you don't install them on your machine.

## Start a new project from this template

```bash
# On GitHub: "Use this template" → create your new repo, then clone it.
# Or, to start from a local copy:
git clone https://github.com/Yuya-Kobayashi/devcontainer-template my-project
cd my-project
rm -rf .git && git init        # detach from the template's history
gh repo create my-project --private --source=. --remote=origin   # your new repo
```

## Run & operate the container

### Spin it up

**VS Code:** open the folder, then run **Dev Containers: Reopen in Container**
from the Command Palette (`F1`). VS Code builds the image and drops you into a
shell in the container.

**CLI:** from the repo root,

```bash
devcontainer up --workspace-folder .          # build + start (first run: a few minutes)
devcontainer exec --workspace-folder . zsh    # open a shell inside it
```

Every **start** first applies the Squid + iptables lock; if that fails, the
container stops. The **first** create then runs `.devcontainer/post-create.sh`,
which installs Codex, Claude Code and Antigravity, installs `uv` + `pre-commit`,
and wires up the git pre-push Codex-review hook. There is no `sudo`
inside the container.

To test the lock, run `.devcontainer/check.sh` on the host.

### Day-to-day

| Action | VS Code | CLI |
|--------|---------|-----|
| Open another shell | new integrated terminal | `devcontainer exec --workspace-folder . zsh` |
| Rebuild after editing `.devcontainer/*` (on the host) | **Dev Containers: Rebuild Container** | `devcontainer up --workspace-folder . --remove-existing-container` |
| Stop / restart | reopen folder locally, or close VS Code | `docker stop <container>` / `docker start <container>` (the lock is applied again) |

Docker gives the container a random name. To find it, run this in the repo root:

```bash
docker ps -a --filter "label=devcontainer.local_folder=$PWD"
```

`.devcontainer/` is read-only inside the container. Pull changes to it into the
main checkout on the host, then rebuild.

### What persists

Claude, Codex, Gemini, and `gh` auth live in **named volumes** keyed per project (see the
[credentials table](.devcontainer/README.md#credentials)), so they **survive
rebuilds** — you authenticate once per repo, not once per rebuild. The CLI tools
themselves live in the non-persisted `~/.local`, so a rebuild reinstalls the
latest. Removing the *container* keeps the volumes; removing the *volumes*
(`docker volume rm …-${devcontainerId}`) is what clears saved logins.

### Running several at once

Because every config volume is keyed to `${devcontainerId}` (unique per
workspace), you can run **multiple template-derived containers concurrently**
without their Claude/Codex/Gemini/`gh` state clobbering each other.

## First-run setup inside the container

```bash
claude        # authenticate Claude Code
codex login   # authenticate Codex
gh auth login --with-token   # paste a GitHub token, then Ctrl-D
```

Use a GitHub token that reaches only this repository: see
**[GitHub token](.devcontainer/README.md#github-token)**. To use Antigravity (`agy`),
add a **[Gemini API key](.devcontainer/README.md#gemini-api-key)**. All logins are per
project: do this once in each repo. See the
**[credentials table](.devcontainer/README.md#credentials)**.

## What's in here

| Path | What it is |
|------|------------|
| `.devcontainer/` | The container, Squid+iptables egress firewall, and lifecycle scripts. See its [README](.devcontainer/README.md). |
| `.claude/settings.json` | Allowed commands, denied credential files, and the two hooks below. The [permission mode](.devcontainer/README.md#claudes-permissions) is set in the image, not here. |
| `.claude/agents/` | The agents that `AGENTS.md` delegates to, plus `orchestrator`: start it with `claude --agent orchestrator` for a main session that plans and delegates but cannot edit or run commands. |
| `.claude/hooks/bash-guard.py` | Stops mistakes in shell commands: other owners' repositories, creating or deleting repositories, credential reads, `sudo`, moving the main checkout off `main`. |
| `.claude/hooks/codex-review.py` | Codex reviews uncommitted changes on Stop and pushed commits on pre-push. Outside the container it runs in Codex's read-only sandbox. |
| `.agents/` | Antigravity: a read-only `reviewer` agent, and the entry that runs `bash-guard.py` before its commands. |
| `.claude/hooks/tests/` | Tests for the hooks and settings; each file runs with plain `python3`. |
| `.githooks/pre-push` | Fires the pushed-commit Codex review (installed by post-create). |
| `AGENTS.md` / `CLAUDE.md` | Agent guide and conventions — trim per project. |

## Customizing per project

Add system packages to `.devcontainer/Dockerfile`, network endpoints to
`.devcontainer/allowed-domains.acl`, and project build/test/run notes to
`AGENTS.md`, together with your rules for planning and tracking work, such as
issues and milestones. The template prescribes none. See
`.devcontainer/README.md` → "Customize per project".
