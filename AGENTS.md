# AGENTS.md

## Project

_Describe what this repo is: its goals, data sources, layout, and the
build/test/run/tooling conventions an agent needs. This placeholder ships with
the devcontainer template — replace it with the real thing and trim anything
below that doesn't apply._

`AGENTS.md` is the shared source of truth for Claude Code, Codex, and any other
coding agent working in this repo. `CLAUDE.md` is a short note plus an
`@AGENTS.md` import so Claude Code loads this file every session — keep the
content here, not duplicated there.

## Agent environment notes

Work happens inside the devcontainer (`.devcontainer/`): Python 3.12, an egress
allowlist firewall (local Squid proxy + iptables lockdown), and no `sudo`. Do not
bypass or broaden the firewall without explicit approval. If a needed endpoint is
blocked, add the narrowest domain entry to `.devcontainer/allowed-domains.acl` and
document why (see `.devcontainer/README.md`).

Keep credentials out of the repository. Claude state belongs in
`/home/vscode/.claude`, Codex state/auth in `$CODEX_HOME` (`/home/vscode/.codex`),
Antigravity state and the Gemini API key in `/home/vscode/.gemini`; all three are
persisted named volumes.

The `bash-guard.py` hook blocks shell commands that read credentials, print the
GitHub token or the Gemini API key, or use `sudo`. It prevents mistakes and is
not a security boundary: if it blocks something you need, ask the user instead of
working around it. `gh`/`git` may name only repos whose **owner** is allowed, for
reads too: the `origin` owner plus the comma-separated
`$BASH_GUARD_ALLOWED_OWNERS`. Creating, deleting, transferring, renaming,
archiving and forking repos is blocked for every owner, through `gh repo` and `gh
api` alike.

## Reaching the user mid-run (send-to-user)

Long or unattended runs (background agents, scheduled/headless `claude -p`
pipelines) must not sit on important results until the final message. The
native `PushNotification` tool is the delivery channel. This is a standing
instruction for any main model; do not wait to be asked:

- When you have content the user must see mid-run — a finished deliverable, a
  gate that needs their decision, a failure that blocks the run, a direct
  answer to something they asked earlier — write the full content where they
  will read it (the session transcript or an artifact file), then call
  `PushNotification` with a one-line pointer, under 200 characters, leading
  with what they'd act on ("render failed: 2 QA blocks" beats "task update").
- It is an attention channel, not a content channel: never push the
  deliverable itself, and never notify for routine progress or narration —
  unneeded notifications accumulate annoyance. A "not sent — terminal active"
  result is expected behavior (the user is watching; your output already
  reaches them), not an error.
- Plain shell scripts have no native push path. Pipeline scripts must not try
  to notify from bash — the Claude session driving the pipeline is the
  notifier: put the push points at the gates in the driver prompt.

## Workflow: from worktree to merged PR

Each change travels the same path — worktree + branch → PR → merge → cleanup —
and each agent works in isolation so several can run in parallel without stepping
on each other. How work is planned and tracked is up to the project: add its rules
here.

### When to use a worktree

The **main checkout stays on `main`** — several sessions may run against it at
once, so it must stay a clean `main` working tree. **Before you `Write`/`Edit`
any file**, create an isolated worktree under `.worktrees/` and `cd` into it:

```sh
# from the repo root, for a change with slug "my-change"
git worktree add .worktrees/<project>/my-change -b <project>/my-change main
cd .worktrees/<project>/my-change
```

`git worktree add … -b <branch> main` creates the branch *and* its directory in
one step — no separate `git checkout -b`. `.worktrees/` is gitignored.

This is enforced: the Bash guard (`.claude/hooks/bash-guard.py`) **denies** `git
checkout`/`git switch` that would move the main checkout off `main`. Returning it
to `main` (`git checkout main`), path restores (`git checkout -- <file>`), and any
branch op inside a `.worktrees/` tree are still allowed. Trivial *reads* in the
main checkout (`git status`, `ls`, reading a file) are fine.

### Branch naming & merging back

Branches use `<project>/<slug>`, both in kebab-case: `<project>` is the larger goal
or area that the change belongs to, and `<slug>` describes the change. The worktree
directory mirrors the branch name. Non-trivial work merges into `main` via a Pull
Request — never push directly to `main`:

1. Commit on the feature branch, then push and open the PR **by default — don't
   wait to be asked**: `git push -u origin <project>/<slug>`, then
   `gh pr create --base main --title "..." --body "..."`.
2. After merge, `git worktree remove .worktrees/<project>/<slug>` from the main
   checkout.

Two rules protect work already in flight:

- **Never force-push a branch whose PR may have merged.** Check
  `gh pr view --json state` first — an amend + force-push after merge strands
  the new commit on a branch no PR will ever merge.
- **Stacked PRs: retarget to `main` before merging.** Never merge a PR whose
  base is another feature branch; merge the base PR first, then retarget the
  dependent PR to `main` — otherwise it lands on a stale non-main base.

## Second opinion from Gemini

`agy` runs Google's Antigravity in the container. Use it when the user asks for it
or for a second opinion from another model: every call is billed to the user's
Gemini API key, and sends what it reads to Google.

```sh
agy --agent reviewer --print-timeout 10m -p "Review the changes in \`git diff main...HEAD\`."
```

The agent (`.agents/agents/reviewer.md`) can read and run a few read-only commands,
not edit. A command that is not allowed ends the run without an answer, and `agy`
still exits with 0, so check that there is one. Verify its findings before acting
on them. Never add `--dangerously-skip-permissions`.

## Shared cache vs. corpus

Never build the path of a shared or generated file by hand. Take the root from
`.claude/skills/_lib/repo_paths.py`: `cache_root()` for large data that can be downloaded or
built again, `corpus_root()` for output that a run commits, and `review_root()`
(`cache/review/` in the main checkout) for **everything a person should open**, never a
folder inside the worktree. How they work, with an example:
[`.claude/skills/_lib/README.md`](.claude/skills/_lib/README.md).

## Automated review

When a turn ends with uncommitted code changes, the **Codex Stop hook** reviews
them and feeds findings back for you to address (`.claude/hooks/codex-review.py`).
On `git push`, the **pre-push hook** runs an advisory Codex review of the pushed
commits, archived under `.claude/logs/codex-reviews/`. Both no-op silently when
Codex isn't installed/logged in.
