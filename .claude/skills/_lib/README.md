# Shared cache vs. corpus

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
