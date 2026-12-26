#!/usr/bin/env python3
"""Test that codex-review.py turns Codex's sandbox off only in the devcontainer.

Runs a review against a temporary repository with a stub `codex` that records its
arguments. Run with plain python3, from any directory:

    python3 .claude/hooks/tests/test_codex_review_sandbox.py [path/to/codex-review.py]
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(sys.argv[1] if len(sys.argv) > 1 else
            Path(__file__).resolve().parents[1] / "codex-review.py").resolve()
BYPASS = "--dangerously-bypass-approvals-and-sandbox"
STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_LOG"
while [ "$1" != -o ]; do shift; done
echo "stub review" > "$2"
"""
RUN = """
import importlib.util, sys
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("codex_review", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.run_codex_review(sys.argv[2], ["--uncommitted"]))
"""


def codex_arguments(temp: Path, container: str) -> list:
    """The arguments codex gets when $DEVC_CONTAINER is `container` ("" = unset)."""
    log = temp / "arguments"
    env = {"PATH": f"{temp / 'bin'}:{os.environ['PATH']}", "HOME": str(temp),
           "STUB_LOG": str(log), "GIT_CONFIG_GLOBAL": os.devnull}
    if container:
        env["DEVC_CONTAINER"] = container
    run = subprocess.run([sys.executable, "-c", RUN, str(HOOK), str(temp / "repo")], env=env,
                         check=True, stdout=subprocess.PIPE, universal_newlines=True)
    assert run.stdout.strip() == "stub review", run.stdout
    return log.read_text().splitlines()


def main() -> int:
    failed = 0
    with tempfile.TemporaryDirectory(prefix="codex-review-test-") as name:
        temp = Path(name).resolve()
        (temp / "bin").mkdir()
        (temp / "bin/codex").write_text(STUB)
        (temp / "bin/codex").chmod(0o755)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "init", "-q", str(temp / "repo")], check=True)
        subprocess.run([*git, "-C", str(temp / "repo"), "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True)
        (temp / "repo/a.py").write_text("print(1)\n")

        for container, bypass in (("1", True), ("", False), ("0", False)):
            arguments = codex_arguments(temp, container)
            read_only = arguments[:4] == ["exec", "--sandbox", "read-only", "review"]
            if (BYPASS in arguments) != bypass or read_only == bypass:
                failed += 1
                print(f"FAIL DEVC_CONTAINER={container!r}: codex {' '.join(arguments)}")
    print(f"{3 - failed} of 3 passed (Python {sys.version.split()[0]}, {HOOK})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
