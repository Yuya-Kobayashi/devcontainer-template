#!/usr/bin/env python3
"""Checks on the settings of Claude Code and Antigravity. Run with plain python3."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODE_KEYS = ("defaultMode", "disableBypassPermissionsMode")
# Only the container's managed settings choose the permission mode.
MODES = {".claude/settings.json": (None, None),
         ".devcontainer/managed-settings.json": ("auto", "disable")}


def main() -> int:
    problems = []
    file_rules = {}
    for name, modes in MODES.items():
        settings = json.loads((ROOT / name).read_text())
        permissions = settings["permissions"]
        denied = [rule for rule in permissions["deny"] if re.match(r"(Read|Edit)\(", rule)]
        file_rules[name] = set(denied)
        # One leading slash means "relative to the settings file", so such a rule
        # silently protects nothing. Absolute paths start with `//` or `~/`.
        problems += [f"{name}: {rule} is not an absolute path" for rule in denied
                     if not re.match(r"\w+\((//|~/)", rule)]
        for key, expected in zip(MODE_KEYS, modes):
            if permissions.get(key) != expected:
                problems.append(f"{name}: {key} is {permissions.get(key)!r}, not {expected!r}")
        guards = [hook for entry in settings["hooks"]["PreToolUse"] for hook in entry["hooks"]
                  if entry["matcher"] == "Bash" and "bash-guard.py" in hook["command"]]
        if [hook.get("onFailure") for hook in guards] != ["block"]:
            problems.append(f"{name}: needs one bash-guard hook with onFailure: block")
    if len(set(map(frozenset, file_rules.values()))) != 1:
        problems.append("the two files deny different paths")
    antigravity = json.loads((ROOT / ".devcontainer/antigravity/settings.json").read_text())
    protected = set(re.findall(r"read_file\((.*?)\)", " ".join(antigravity["permissions"]["deny"])))
    # Antigravity takes neither `~` nor `**`: it would silently protect nothing. A
    # file that it may not read, it may not write either.
    expected = {re.sub(r"^Read\(/?(.*?)(/\*\*)?\)$", r"\1", rule).replace("~", "/home/vscode")
                for rule in file_rules[".claude/settings.json"] if rule.startswith("Read(")}
    problems += [f"Antigravity may read {path}" for path in sorted(expected - protected)]
    print("\n".join(f"FAIL {problem}" for problem in problems) or "settings: all passed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
