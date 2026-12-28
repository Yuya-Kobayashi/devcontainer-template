#!/usr/bin/env python3
"""Test which commits and changes codex-review.py sends to Codex, and that it never
reports code as reviewed that nobody looked at.

Runs the real hook in temporary repositories with a stub `codex` and a stub `gh` that
records the commit statuses. Run with plain python3, from any directory:

    python3 .claude/hooks/tests/test_codex_review_delta.py [path/to/codex-review.py]
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(sys.argv[1] if len(sys.argv) > 1 else
            Path(__file__).resolve().parents[1] / "codex-review.py").resolve()
CODEX = """#!/bin/sh
while [ "$1" != -o ]; do shift; done
echo "No issues found." > "$2"
"""
GH = """#!/bin/sh
for a in "$@"; do case "$a" in state=*) echo "${a#state=}" >> "$STATUSES";; esac; done
"""
TRUNK = "refs/remotes/origin/main"
GREEN_WITHOUT_REVIEW = (None, "success")


class Repo:
    """A repository on `branch`, one commit after `main` and `origin/main`."""

    def __init__(self, temp: Path):
        self.temp, self.path, self.bin = temp, temp / "repo", temp / "bin"
        self.bin.mkdir()
        self.stub("codex", CODEX)
        self.stub("gh", GH)
        (temp / "auth.json").write_text("{}")
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(temp),
            "CODEX_HOME": str(temp), "CODEX_REVIEW_TMP": str(temp / "clones"),
            "CODEX_REVIEW_LOG": str(temp / "log.jsonl"),
            "CODEX_REVIEW_DIR": str(temp / "reviews"),
            "CODEX_REVIEW_STATE": str(temp / "state.json"),
            "STATUSES": str(temp / "statuses"), "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
               for what, value in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/example/repo.git")
        self.trunk = self.commit("shared.py", "notes.md")
        self.git("update-ref", TRUNK, self.trunk)
        self.git("checkout", "-q", "-b", "branch")

    def stub(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, env=self.env, check=True,
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def commit(self, *names):
        for name in names:
            (self.path / name).write_text(f"{name} = 1\n" * 5)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", " ".join(names) or "staged")
        return self.git("rev-parse", "HEAD")

    def hook(self, *args, stdin="") -> list:
        """The review records that one run of the hook adds to the log."""
        log = Path(self.env["CODEX_REVIEW_LOG"])
        old = len(log.read_text().splitlines()) if log.exists() else 0
        run = subprocess.run([sys.executable, str(HOOK), *args], cwd=self.path, env=self.env,
                             input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
        assert run.returncode == 0 and not run.stderr, run.stderr
        lines = log.read_text().splitlines()[old:] if log.exists() else []
        return [r for r in map(json.loads, lines) if r["event"] == "review"]

    def push(self):
        """What a push does: (base of the review, last commit status). The base is None
        without a review, and the status of the record if Codex did not run."""
        records = self.hook("--pre-push")
        statuses = Path(self.env["STATUSES"])
        status = statuses.read_text().split()[-1] if statuses.exists() else None
        statuses.unlink(missing_ok=True)
        if not records:
            return None, status
        return records[-1].get("base", records[-1]["status"]), status

    def stop(self) -> bool:
        """Whether the Stop hook starts a review."""
        return bool(self.hook(stdin=json.dumps({"cwd": str(self.path)})))

    def break_git(self, condition):
        """A `git` that fails when the shell `condition` holds."""
        self.stub("git", f'#!/bin/sh\nif {condition}; then exit 128; fi\n'
                         f'exec "{shutil.which("git")}" "$@"\n')

    def mend_git(self):
        (self.bin / "git").unlink()


def reviewed(base):
    return base[:12], "success"


NOT_REVIEWED = ("no_output", "failure")


# --- As before ---------------------------------------------------------------------

def ordinary_push(repo):
    first = repo.commit("own.py")
    assert repo.push() == reviewed(repo.trunk)
    repo.commit("more.py")
    assert repo.push() == reviewed(first)


def no_new_commits(repo):
    assert repo.push() == GREEN_WITHOUT_REVIEW
    repo.commit("own.py")
    repo.push()
    assert repo.push() == GREEN_WITHOUT_REVIEW


def data_only(repo):
    repo.commit("data.json")
    assert repo.push() == GREEN_WITHOUT_REVIEW
    (repo.path / "more.json").write_text("{}\n")
    assert not repo.stop()


def amend(repo):
    repo.commit("own.py")
    repo.push()
    (repo.path / "own.py").write_text("changed = 1\n")
    repo.git("commit", "-q", "-a", "--amend", "-m", "amended")
    assert repo.push() == reviewed(repo.trunk)


def last_reviewed_commit_is_gone(repo):
    repo.commit("own.py")
    Path(repo.env["CODEX_REVIEW_STATE"]).write_text(
        json.dumps({os.path.realpath(repo.path): "a" * 40}))
    assert repo.push() == reviewed(repo.trunk)


def comparison_with_the_last_reviewed_commit_fails(repo):
    repo.commit("own.py")
    repo.push()
    repo.commit("more.py")
    repo.break_git('[ "$2" = --is-ancestor ]')
    assert repo.push() == reviewed(repo.trunk)


def stale_local_main(repo):
    old = repo.trunk
    landed = repo.commit("landed.py")
    repo.git("update-ref", TRUNK, landed)
    repo.commit("own.py")
    assert repo.git("rev-parse", "main") == old
    assert repo.push() == reviewed(landed)


def without_a_remote_the_local_main_is_trunk(repo):
    repo.git("update-ref", "-d", TRUNK)
    repo.commit("own.py")
    assert repo.push() == reviewed(repo.trunk)


# --- What is on trunk --------------------------------------------------------------

def merged_only_into_the_local_main(repo):
    repo.commit("sibling.py")
    repo.git("branch", "-f", "main")
    assert repo.push() == reviewed(repo.trunk)


def branch_called_origin_main(repo):
    repo.commit("own.py")
    repo.git("branch", "origin/main")
    assert repo.push() == reviewed(repo.trunk)


def tag_called_origin_main(repo):
    repo.commit("own.py")
    repo.git("tag", "origin/main")
    assert repo.push() == reviewed(repo.trunk)


# --- Renames -----------------------------------------------------------------------

def pushed_rename_of_code_to_data(repo):
    repo.git("mv", "shared.py", "shared.txt")
    repo.commit()
    assert repo.push() == reviewed(repo.trunk)


def staged_rename_of_code_to_data(repo):
    repo.git("mv", "shared.py", "shared.txt")
    assert repo.stop()


def rename_of_data(repo):
    repo.git("mv", "notes.md", "notes.txt")
    assert not repo.stop()
    repo.commit()
    assert repo.push() == GREEN_WITHOUT_REVIEW


# --- Git can't say what is on trunk ------------------------------------------------

def tries_again(repo):
    assert [repo.push(), repo.push()] == [NOT_REVIEWED] * 2


def trunk_lookup_fails(repo):
    """The local `main` already holds the commit, so falling back to it would be green."""
    repo.commit("own.py")
    repo.git("branch", "-f", "main")
    repo.break_git(f'[ "$1" = for-each-ref ] && [ "$3" = {TRUNK} ]')
    tries_again(repo)
    repo.mend_git()
    assert repo.push() == reviewed(repo.trunk)


def merge_base_fails(repo):
    repo.commit("own.py")
    repo.break_git('[ "$1" = merge-base ]')
    tries_again(repo)
    repo.mend_git()
    assert repo.push() == reviewed(repo.trunk)


def broken_origin_main(repo):
    repo.commit("own.py")
    repo.git("branch", "-f", "main")
    ref = repo.path / ".git" / TRUNK
    for text in ("a" * 40, "garbage", "ref: refs/remotes/origin/gone"):
        ref.write_text(text + "\n")
        tries_again(repo)


def no_common_commit(repo):
    repo.commit("own.py")
    repo.git("update-ref", TRUNK, repo.git("commit-tree", "-m", "x", "HEAD^{tree}"))
    tries_again(repo)


def no_main_at_all(repo):
    repo.commit("own.py")
    repo.git("update-ref", "-d", TRUNK)
    repo.git("branch", "-q", "-D", "main")
    tries_again(repo)


CASES = [
    ordinary_push, no_new_commits, data_only, amend, last_reviewed_commit_is_gone,
    comparison_with_the_last_reviewed_commit_fails, stale_local_main,
    without_a_remote_the_local_main_is_trunk, merged_only_into_the_local_main,
    branch_called_origin_main, tag_called_origin_main, pushed_rename_of_code_to_data,
    staged_rename_of_code_to_data, rename_of_data, trunk_lookup_fails, merge_base_fails,
    broken_origin_main, no_common_commit, no_main_at_all,
]


def main() -> int:
    failed = 0
    for case in CASES:
        with tempfile.TemporaryDirectory(prefix="codex-review-test-") as name:
            try:
                case(Repo(Path(name).resolve()))
            except AssertionError as error:
                failed += 1
                line = error.__traceback__
                while line.tb_next:
                    line = line.tb_next
                print(f"FAIL {case.__name__}, line {line.tb_lineno} {error}")
    print(f"{len(CASES) - failed} of {len(CASES)} passed (Python {sys.version.split()[0]}, {HOOK})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
