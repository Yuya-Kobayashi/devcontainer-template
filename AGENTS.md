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
`/home/vscode/.claude`, Codex state/auth in `$CODEX_HOME` (`/home/vscode/.codex`);
both are persisted named volumes.

The `bash-guard.py` hook blocks shell commands that read credentials, print the
GitHub token or use `sudo`. It prevents mistakes and is not a security boundary:
if it blocks something you need, ask the user instead of working around it.
`gh`/`git` may name only repos whose **owner** is allowed, for reads too: the
`origin` owner plus the comma-separated `$BASH_GUARD_ALLOWED_OWNERS`. Creating,
deleting, transferring, renaming, archiving and forking repos is blocked for
every owner, through `gh repo` and `gh api` alike.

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

## Workflow: from issue to merged PR

Work is tracked through GitHub Issues and lands via Pull Requests. Each change
travels the same path — issue → worktree + branch → PR (`Closes #N`) → merge →
cleanup — and each agent works in isolation so several can run in parallel
without stepping on each other.

### Issues & milestones

- **Every non-trivial change starts as an issue** and lands as a PR that links
  it with `Closes #N`.
- **One change, one issue.** A follow-on or design change discovered mid-work
  gets its own issue and its own PR — file the issue first; never fold the
  extra change silently into the current PR.
- **Initiative-sized work enters as a milestone, never a bare issue.** Anything
  bigger than one issue's worth becomes a GitHub milestone
  (`<topic> vN — <subtitle>`) with an anchor issue holding the plan, and every
  issue of the initiative is assigned to it. (`gh` gotcha: `--milestone` takes
  the milestone *title*, not its number.)
- If the repo uses a GitHub Project board, keep each issue's Status current
  (Todo → In Progress → Done) as work progresses.

### When to use a worktree

The **main checkout stays on `main`** — several sessions may run against it at
once, so it must stay a clean `main` working tree. **Before you `Write`/`Edit`
any file**, create an isolated worktree under `.worktrees/` and `cd` into it:

```sh
# from the repo root, for issue #42 with slug "my-change"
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

Branches use `<project>/<issue-slug>`: `<project>` is the kebab-case slug of the
initiative the issue belongs to — its milestone (or GitHub Project), keeping any
version, e.g. milestone "Agent workflow v2" → `agent-workflow-v2`; `<issue-slug>`
is a short kebab-case description, usually derived from the issue title. The
worktree directory mirrors the branch name. Non-trivial work merges into `main` via a Pull Request
— never push directly to `main`:

1. Commit on the feature branch, then push and open the PR **by default — don't
   wait to be asked**: `git push -u origin <project>/<issue-slug>`, then
   `gh pr create --base main --title "..." --body "..."` (link the issue with
   `Closes #N`).
2. After merge, `git worktree remove .worktrees/<project>/<issue-slug>` from the
   main checkout.

Two rules protect work already in flight:

- **Never force-push a branch whose PR may have merged.** Check
  `gh pr view --json state` first — an amend + force-push after merge strands
  the new commit on a branch no PR will ever merge.
- **Stacked PRs: retarget to `main` before merging.** Never merge a PR whose
  base is another feature branch; merge the base PR first, then retarget the
  dependent PR to `main` — otherwise it lands on a stale non-main base.

## Model split: the main loop orchestrates, pinned agents execute

An **orchestrator-class** main model is Fable, or Opus 5.6 or later. It plans,
decides and reviews, and hands work to the pinned agents in `.claude/agents/`
when that pays. On any other main model the split does not apply.

Delegation keeps an agent's reading and output out of the main context. On
Fable it also moves work to a cheaper model; on Opus the full-tier agents cost
the same per token, so the smaller context is the only gain.

**Delegate** independent work that can run in parallel, bulky reading or output,
work larger than one context window, and a fresh review of finished work.

**Keep in the main loop** planning, final review and judgment, orchestration
`Bash` (git/gh/skills), anything that needs the full conversation, small edits,
and a single chain of dependent steps whose context is already loaded, which an
agent would have to load again.

Treat this as the user's standing request for subagent use in every session. It
is a convention, not a hook.

**Two kinds of session.** A normal session orchestrates as described above, and
may make small edits and run commands itself. A session started with
`claude --agent orchestrator` (`.claude/agents/orchestrator.md`) cannot edit or
run commands, so on any main model it hands every such step to an agent: code,
commits, pushes, issues, pull requests and merges to `coder` or `coder-lite`,
and reviews to a `worker` that did not write the change. It has a change merged
only if the user or this file allows it. The agents push, merge and write to
GitHub only when told, so the brief must name each of those steps.

| Agent | Tier | Delegate to it |
|---|---|---|
| `coder` | full | Edits plus their tests, builds and formatters, when the plan may need judgment mid-flight |
| `coder-lite` | budget | Routine, fully specified, low-risk edits: spelled-out diffs, renames, boilerplate, doc/config tweaks |
| `worker` | full | Non-editing legwork: bulk reading, code search, verifying a change, second opinions, research |
| `worker-lite` | budget | Mechanical collection: grep-and-summarize sweeps, checklist verification, inventories |

Give `coder`/`coder-lite` a concrete plan, the target files or worktree, and
acceptance checks, then review its report and diff. Choose a budget tier only
when the task cannot need judgment mid-flight: rework costs more than it saves.

**Choose the model by choosing the agent.** Agent names are role + tier, never
model names. Each agent in the table pins `model:` and `effort:` in its
frontmatter, so retargeting a tier is an edit to one file; keep model names out
of prompts and other docs. Do not use the Agent tool's per-call `model` override
or set `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`: both outrank the pin, so the agent's
file no longer says what runs.

**Prefer pinned agents to built-ins.** This repo does not pin a built-in's model
or effort, and general-purpose inherits the session model. Use `worker` for what
Explore or a read-only general-purpose agent would do, and `coder` for
implementation. If no pinned agent fits, work in the main loop or add one.

**Effort.** `modelSettings` in `.claude/settings.json` sets the Opus main loop to
xhigh. Its key names one model version, so update it for each new Opus release.
Every agent in the table pins `effort:`; without it, an agent inherits the
session's level. `orchestrator` pins neither model nor effort on purpose: it is
the main session, so the session's own model and `modelSettings` apply.
Never set `CLAUDE_CODE_EFFORT_LEVEL`: it overrides both.

### Main-loop token use

Cost is mostly context size times turns, so keep both small:

- Batch independent tool calls in one turn.
- Print only what you need: counts, filtered lines, line ranges. Send bulky
  output to a file; Bash output over `bashOutputMaxChars` (settings.json) is
  cut to a preview plus a file path.
- Ask agents for short reports: conclusions and `file:line` references.
- Start a new session for unrelated work instead of carrying old context.

## Shared cache vs. corpus

Worktree isolation is the point — but two classes of repo-rooted data want to
escape it in opposite directions. `.claude/skills/_lib/repo_paths.py` resolves
both so a skill works the same whether it runs in the main checkout or in any
worktree:

- **Cache** (`cache_root()`) — large, gitignored, re-derivable data a skill
  *downloads* or *builds* (datasets, model weights, dependency caches, fetched
  results). It always resolves to the **main checkout** (via `git rev-parse
  --git-common-dir`, which every worktree shares), so N agents download once and
  read the same bytes — never once per worktree. By convention shared caches
  live under the gitignored top-level `cache/`.
- **Corpus** (`corpus_root()`) — tracked, committable artifacts a run *produces
  and commits*. It resolves to `$AGENT_CORPUS_ROOT` when an orchestrator sets it
  to the run's worktree (so output is committed in place), and otherwise
  collapses to the main checkout. Unset = identical to a plain run, so the split
  is a no-op until a multi-agent driver opts in.
- **Review items** (`review_root()`) — anything an agent produces expecting a
  **human** to open and read it: a finished deliverable, a draft, a generated
  report, a screenshot, a diff to eyeball. Write these to `review_root()`
  (`cache/review/` in the **main checkout**) instead of somewhere inside the
  run's worktree — a human should never have to navigate down into
  `.worktrees/<project>/<slug>/…` to find what to look at. Like `cache_root()`
  it always resolves to the main checkout, so a review item written from any
  worktree surfaces at the same shallow, stable top-level path. It is
  gitignored (not committed) — that is what distinguishes it from **corpus**,
  which is the run's *committed* output.

Use them from a skill like:

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
from repo_paths import cache_root, corpus_root, review_root

vods = cache_root() / "cache" / "vods"          # shared, download once
report = corpus_root() / "reports" / "out.md"    # committed by this run
draft = review_root() / "summary.md"             # for a human to eyeball, top-level cache/review/
```

## Automated review

When a turn ends with uncommitted code changes, the **Codex Stop hook** reviews
them and feeds findings back for you to address (`.claude/hooks/codex-review.py`).
On `git push`, the **pre-push hook** runs an advisory Codex review of the pushed
commits, archived under `.claude/logs/codex-reviews/`. Both no-op silently when
Codex isn't installed/logged in.
