# devcontainer

A locked-down dev container for working with **Claude Code**, **Codex** and
**Antigravity** under an egress allowlist firewall. This is the project-agnostic baseline; extend it
per project (see "Customize per project").

## What's inside

- **Python 3.12** on Debian 13 (`mcr.microsoft.com/devcontainers/python`, pinned
  by digest in the `Dockerfile`).
- **Claude Code** (CLI, via the native installer in `post-create.sh`, so it
  tracks latest instead of freezing at image-build) + **gh**.
- **Codex CLI**, installed into the persisted `CODEX_HOME`; it powers the
  automated reviewer Stop hook (`.claude/hooks/codex-review.py`).
- **Antigravity** (`agy`), Google's coding agent, for a second opinion. Optional: it
  needs a [Gemini API key](#gemini-api-key).
- **ripgrep, fd, jq** and the **Squid + iptables firewall**.

The container's own files:

| File | Purpose |
|------|---------|
| `Dockerfile` | Packages, volume directories, proxy configuration |
| `allowed-domains.acl` | Hosts the container may reach |
| `squid.conf` | Proxy rules |
| `devc-lock/` | Local Feature: loads the firewall and starts the proxy on every start, removes `sudo` |
| `post-create.sh` | Installs the agents and git hooks as `vscode`, once per container |
| `check.sh` | Tests the lock from the host |
| `managed-settings.json` | Claude Code policy, installed root-owned in `/etc/claude-code/`: the permission mode, the credential rules and the Bash guard |
| `antigravity/` | Start script and root-owned rules for Antigravity |
| `antigravity-hooks.json` | Makes Antigravity run the Bash guard before each command |

## Security model

- **Network.** The only way out is a local Squid proxy (`127.0.0.1:3128`). It
  allows HTTPS to the hosts in [`allowed-domains.acl`](allowed-domains.acl) and
  checks both the requested host and the server name inside the TLS connection.
  It decrypts nothing. `iptables` refuses everything else: direct connections,
  plain HTTP, private addresses, and DNS from anyone but the proxy.
- **Every start.** The lock is applied as root whenever the container starts,
  including `docker restart`. If it cannot be applied, the container stops.
- **Privileges.** `vscode` has no `sudo` and no process can gain privileges.
  Root keeps only the capabilities that the lock needs.
- **`.devcontainer/` is read-only** inside the container, because the host builds
  and runs what is in it. The copy in a git worktree stays editable.

### Claude's permissions

The deny rules and the Bash guard prevent mistakes. They are not a security
boundary: they only see the text of a command. The boundary is the lock above
and the scope of the [GitHub token](#github-token).

- **Permission mode.** In the container, every session starts in
  [auto mode](https://code.claude.com/docs/en/permission-modes.md), `claude -p`
  too, so unattended runs need no flag. Bypass mode is off: the flags that ask for
  it silently give auto mode. `--permission-mode plan` still works. In a
  `claude -p` run, an action that auto mode blocks is not run and Claude carries on,
  also after many blocks, so check that an unattended run did all its steps. A
  root-owned file in the image sets this. To change it, edit `managed-settings.json`
  on the host and rebuild the container.
- **Deny rules** in `.claude/settings.json` cover `~/.ssh`, `~/.aws`, the gh config,
  `~/.netrc`, the Claude and Codex login files, the Gemini API key, and `/etc`. The
  rest of `~/.claude` stays readable, because memory and saved tool output are there.
- **Bash guard** (`.claude/hooks/bash-guard.py`), for commands run by the Bash and
  Monitor tools. It denies reading those credentials, searching or copying a whole
  folder that holds one, such as `~` or `~/.config`, printing the GitHub token or
  the Gemini API key, `sudo`, moving the main checkout off `main`, and creating, deleting,
  transferring, renaming, archiving or forking a repository with `gh`. `gh` and
  `git` may name only repositories of the `origin` owner and of the owners in
  `$BASH_GUARD_ALLOWED_OWNERS` (comma-separated). If `origin` is not on github.com
  and the variable is empty, they may not name any.

The image holds root-owned copies of the credential rules and the guard
(`managed-settings.json`), so a session in the container cannot switch them off by
editing the workspace. On the host only the project's own copies apply.

If the guard itself fails, the command is blocked. After changing it, run
`python3 .claude/hooks/tests/test_bash_guard.py` and rebuild the container.

### Antigravity's permissions

Antigravity's own auto mode needs a sandbox that cannot start in this container, so
`agy` works from a list of allowed commands instead:

- **Without asking** it can read files in the workspace and run the read-only
  commands in `antigravity/settings.json`. In an interactive session it asks before
  anything else. In an `agy -p` run, anything else ends the run without an answer,
  and `agy` still exits with 0.
- **Denied** are the same credential files as for Claude, and the Bash guard checks
  its commands too: `post-create.sh` copies `antigravity-hooks.json` to
  `~/.gemini/config/hooks.json`, which counts for every project. It also refuses the options of allowed
  commands that write a file or start a program. Paths in `settings.json` must be
  absolute: Antigravity does not expand `~`.
- **`--dangerously-skip-permissions`** approves file edits, but no commands outside
  the list. `antigravity/admin_settings.json` sets this, and turns off plugins, MCP
  servers and remote control.

Like Claude's rules, these prevent mistakes and are not a security boundary. They are
root-owned in the image: edit them on the host and rebuild the container. Only the
entry that starts the Bash guard is not root-owned.

### What the sandbox does not cover

The workspace is shared with the host. The container can change files there that
the host later acts on, so review changes to these before you run `git`, Claude
or a rebuild on the host:

- `.git/config` and the git hooks. `post-create.sh` itself installs a `pre-push`
  hook in the shared `.git/hooks`, which also runs when you push from the host.
- `.claude/` (settings, hooks) and editor files such as `.vscode/`.
- `.devcontainer/` changes that arrive through a branch or a merge.

Allowed hosts are reachable in full: the lock cannot tell your GitHub repository
from someone else's.

### Check it

Run this on the host while the container is up:

```bash
.devcontainer/check.sh            # a few seconds
.devcontainer/check.sh --restart  # restart and check again; ends running sessions
```

## Credentials

| Tool         | Volume                                        | Scope |
|--------------|-----------------------------------------------|-------|
| Claude Code  | `claude-config-${devcontainerId}`             | **Per project** (unique per repo) |
| Codex        | `codex-config-${devcontainerId}`              | **Per project** (unique per repo) |
| Antigravity  | `gemini-config-${devcontainerId}`             | **Per project** (unique per repo) |
| GitHub (`gh`)| `gh-config-${devcontainerId}`                 | **Per project** (unique per repo) |

Every volume is keyed to `${devcontainerId}` (unique per workspace), so each
repo cloned from this template gets its **own** Claude, Codex, Gemini, and GitHub
state. Authenticate each tool once per repo — `claude login`, `codex login`,
`gh auth login`, and a [Gemini API key](#gemini-api-key) for Antigravity — after
which it persists. All four volumes survive container rebuilds of that same project.

`~/.gitconfig` is not on a volume. `post-create.sh` connects git to the `gh` login
again after each rebuild. Set your commit name and email without `--global`, so
that they go into the repository's `.git/config`, which is on the host:
`git config user.name "…"` and `git config user.email "…"`.

> Concurrency: because no config volume is shared, you can run multiple of these
> containers **at the same time** without them clobbering each other. (Claude
> rewrites `~/.claude.json` atomically, so a shared volume would be
> last-write-wins on per-project state — keying per project avoids that.)
>
> Prefer to log in just once and share auth across repos instead? Switch the
> Claude/Codex `source=` lines in `devcontainer.json` back to fixed names
> (`claude-config-shared`, `codex-config-shared`) — but then avoid running two
> containers concurrently.

### GitHub token

Give the container a fine-grained personal access token (GitHub → Settings →
Developer settings) instead of a browser login, which can reach every repository
you can:

- **Repository access:** only this repository.
- **Expiration:** set a date.
- **Permissions:** read and write for Contents, Issues and Pull requests. Give no
  write access to Actions or Workflows, so the token cannot edit or rerun
  workflows. GitHub then rejects pushes that change `.github/workflows/`; push
  those yourself.

The Codex review hook also posts its result as a commit status if the token can
write Commit statuses, and skips that otherwise.

### Gemini API key

Antigravity works with an API key only. A Google login would need several more open
hosts, so a Google AI subscription cannot be used here. The key is billed per use.

1. In [Google AI Studio](https://aistudio.google.com/apikey), create a key in a new,
   empty Google Cloud project, so that it cannot reach anything else you run on
   Google Cloud. Restrict it to the Gemini API and set a budget alert.
2. Store it from a terminal in the container. The input stays hidden:

   ```bash
   read -rs KEY; (umask 077; printf %s "$KEY" > ~/.gemini/api-key); unset KEY
   ```

3. Try it: `agy -p "What is this repository for?"`

`agy` passes the key to Antigravity and the commands that it runs, not to Claude,
Codex or your shell. To remove it, delete `~/.gemini/api-key`, and the key
itself in AI Studio.

## Adding an allowed domain

Edit [`allowed-domains.acl`](allowed-domains.acl) (a leading dot = host + all
subdomains), then either rebuild, or load it into the running container. There is
no `sudo` inside, so do this from the host, in the repo root:

```bash
C=$(docker ps -q --filter "label=devcontainer.local_folder=$PWD")
docker exec -i -u root "$C" /usr/bin/tee /etc/squid/allowed-domains.acl \
  < .devcontainer/allowed-domains.acl > /dev/null
docker exec -u root "$C" /usr/local/sbin/devc-lock
```

An entry that is not a host name is reported, and stops the container at its next
start.

## Troubleshooting

**A download fails with a certificate or TLS error.** That is how a blocked host
looks: `self-signed certificate`, not a 403. Do not turn off certificate checks;
look at the proxy log from the host:

```bash
C=$(docker ps -q --filter "label=devcontainer.local_folder=$PWD")
docker exec -u root "$C" /usr/bin/tail -f /var/log/squid/access.log
```

`TCP_DENIED` means the host is not on the allowlist. `terminate` means the server
name in `sni=` is not.

**The container stops right after starting.** The lock failed. The reason is in
its log:

```bash
docker ps -a --filter "label=devcontainer.local_folder=$PWD"
docker logs <container>
```

Fix the file on the host, then rebuild.

**`git pull` or `git checkout` fails with "Read-only file system".** The change
touches `.devcontainer/`. Update the main checkout on the host, then rebuild.

## Customize per project

- **System packages** → add at the marker in the `apt-get install` list in
  [`Dockerfile`](Dockerfile).
- **Network endpoints** → add FQDNs under the marker in `allowed-domains.acl`.
- **VS Code extensions** in the container → allow `marketplace.visualstudio.com`
  and `.gallerycdn.vsassets.io`.
- **Exposed ports** → uncomment/set `appPort` in `devcontainer.json`. The lock
  does not affect published ports; the server has to listen on `0.0.0.0`.
- **Memory limit** → uncomment `--memory` in `devcontainer.json`.
- **Extra volumes** (e.g. a model cache) → add a `mounts` entry in
  `devcontainer.json` and its directory to the `install -d` list in the
  `Dockerfile`, so that a new volume belongs to `vscode`. To repair a volume that
  was created without it, run on the host:
  `docker run --rm -v <volume>:/v debian:trixie-slim chown -R 1000:1000 /v`

## Validating mid-run push delivery

Phone push requires the Claude app's Remote Control connection — pair it once
and delivery works from any session on this machine. To validate away-mode
delivery (the case a scheduled/background run actually depends on), fire a
headless push probe from a context with no active terminal attached, e.g. a
cron job or another shell that isn't watching the session:

```bash
claude -p "Call the PushNotification tool with message 'away-mode probe'" \
  --allowedTools PushNotification
```

Confirm the push arrives on the phone. Running the same probe from an active
terminal is not a valid test — the tool intentionally reports "not sent" there
(you're already watching, so there's nothing to page you about).
