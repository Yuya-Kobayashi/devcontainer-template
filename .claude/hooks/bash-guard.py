#!/usr/bin/env python3
"""PreToolUse hook: stop common mistakes in shell commands before they run.

This prevents mistakes; it is not a security boundary, because it only sees the
text of a command. The egress firewall and the scope of the GitHub token are the
real limits. It checks:

  1. GitHub scope. `gh` and `git` may only name repositories whose *owner* is
     allowed: the owner of the `origin` remote (github.com only) plus
     $BASH_GUARD_ALLOWED_OWNERS (comma-separated). If neither gives an owner,
     every command that names a repository explicitly is denied.
  2. Creating, deleting, transferring, renaming, archiving or forking a
     repository, through `gh repo` or `gh api`, whoever owns it.
  3. Printing the GitHub token (`gh auth token`, `echo $GH_TOKEN` and equivalents)
     or the Gemini API key.
  4. `sudo`, always.
  5. Reading credential files (see CREDENTIALS).
  6. Moving the main checkout off `main` with `git checkout`/`git switch`:
     branch work belongs in a worktree (AGENTS.md -> "When to use a worktree").

The command is split the way a shell would split it, so rules see real argument
lists: quoting and line continuations do not hide a command, and text that is
only data (a commit message, a here-document, a grep pattern) does not trigger
a rule. Command substitutions, `bash -c`, `eval` and pipes into a shell are
followed.

A denial is printed as a PreToolUse decision with exit code 0. Any other failure
exits non-zero, which blocks the command when the hook entry has
`"onFailure": "block"`. For that reason this file must run on Python 3.9, the
system version on macOS. It also runs from a root-owned copy outside the
repository, so it finds the project through $CLAUDE_PROJECT_DIR and never
through its own path.

Antigravity runs the same file (.devcontainer/antigravity-hooks.json). Its calls look different and
need a different answer. It lets a command run if a hook fails, so the hook entry
there turns a failure into a denial.
"""
from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote

HOME = os.path.expanduser("~")
PROJECT_DIR = ""  # set in main()
FROM_ANTIGRAVITY = False  # set in main()
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASS|CREDENTIAL|AUTH|_PAT$|KEY$", re.I)


def redact(text: str) -> str:
    """Remove credentials from a message. Words are expanded by the time a rule
    sees them, so they can hold the value of a variable such as $GH_TOKEN."""
    text = re.sub(r"://\S*@", "://***@", text)
    secrets = [value for name, value in os.environ.items()
               if len(value) >= 8 and SECRET_NAME.search(name)]
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def deny(reason: str) -> None:
    reason = f"bash-guard: {redact(reason)}"
    print(json.dumps({"decision": "deny", "reason": reason} if FROM_ANTIGRAVITY else {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


# --- Splitting a command line into simple commands ---------------------------

# Stands for text that only the shell can produce, such as `$(...)`.
UNKNOWN = "\ufffc"

ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=(.*)", re.S)
VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
REDIRECT = re.compile(r"<<<|<<-?|<\(|>\(|&>>?|<&|<>|>>|>&|>\||[<>]")
TILDE = re.compile(r"~[\w.-]*")
PLAIN = re.compile(r"[^ \t\n\\'\"`$;&|<>()~]+")
PLAIN_QUOTED = re.compile(r"[^\"\\$`]+")
KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done",
            "esac", "coproc", "!", "{", "}"}
# Commands that run another command: (options that take a value, number of
# arguments before the command).
WRAPPERS = {
    "builtin": ("", 0), "command": ("", 0), "env": ("uC", 0), "exec": ("a", 0),
    "nice": ("n", 0), "nohup": ("", 0), "setsid": ("", 0), "stdbuf": ("ioe", 0),
    "time": ("fo", 0), "timeout": ("ks", 1), "xargs": ("adEIJLnPRSs", 0),
}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
FINDERS = {"find", "fd", "fdfind"}
EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir", "-x", "-X", "--exec",
              "--exec-batch"}


class Command:
    """One simple command with quotes and known variables resolved."""

    def __init__(self, cwd: str, env: dict, piped_from: Command | None = None):
        self.cwd, self.env, self.piped_from = cwd, env, piped_from
        self.words: list[str] = []      # every word, wrappers included
        self.argv: list[str] = []       # the command that runs in the end
        self.assigned: dict = {}        # NAME=value prefixes
        self.redirects: list[str] = []  # files named by `<` and `>`
        self.stdin: list[str] = []      # here-documents and here-strings
        self.feeds_xargs = False        # xargs starts a reader with this output

    @property
    def name(self) -> str:
        return os.path.basename(self.argv[0]) if self.argv else ""

    def input_texts(self) -> list[str]:
        """Text this command reads on stdin, as far as the command line shows."""
        texts = list(self.stdin)
        source = self.piped_from
        while source:
            if source.name in ("echo", "printf"):
                texts.append(" ".join(source.argv[1:]).replace("\\n", "\n"))
            texts += source.stdin
            source = source.piped_from
        return texts


class Parser:
    """Appends every simple command in `text` to `out`, substitutions included."""

    # A command line with `for` loops is parsed once per combination of values (see
    # main). None leaves loop variables unresolved, like any unknown variable.
    loop_pass: int | None = 0  # which combination to use
    combinations = 1           # combinations of the loops seen so far in this pass

    def __init__(self, text: str, cwd: str, env: dict, out: list):
        self.s, self.i = text, 0
        self.cwd, self.env, self.out = cwd, env, out
        self.heredocs: list = []  # announced on this line, body still to come
        self.previous, self.pushed = cwd, []  # for `cd -` and `popd`

    def parse(self, closer: str = "") -> None:
        """Read commands up to `closer`, or to the end of the text."""
        s = self.s
        cmd = Command(self.cwd, self.env)

        def finish(piped: bool = False) -> None:
            nonlocal cmd
            if cmd.words or cmd.redirects or cmd.stdin or piped:
                self.close(cmd)
                last = self.out[-1] if piped and self.out else None
                cmd = Command(self.cwd, self.env, last)

        while self.i < len(s):
            c = s[self.i]
            if c in " \t":
                self.i += 1
            elif s.startswith("\\\n", self.i):
                self.i += 2
            elif c == "\n":
                self.i += 1
                self.read_heredocs()
                finish()
            elif c == "#":
                end = s.find("\n", self.i)
                self.i = len(s) if end < 0 else end
            elif c == ";":
                self.i += 1
                finish()
            elif c == "|":
                double = s.startswith("||", self.i)
                self.i += 2 if double or s.startswith("|&", self.i) else 1
                finish(piped=not double)
            elif c == "&" and not s.startswith("&>", self.i):
                self.i += 1
                finish()
            elif c == "(":
                finish()
                self.i += 1
                self.subshell()
            elif c == ")":
                self.i += 1
                finish()
                if closer:
                    return
            elif c in "<>&":
                self.redirect(cmd)
            else:
                word, quoted = self.word()
                fd = word.isdigit() and not quoted and s[self.i:self.i + 1] in ("<", ">")
                if not fd:
                    cmd.words.append(word)
        finish()

    def subshell(self) -> None:
        """Parse up to `)`; `cd` and assignments inside do not leak out."""
        saved = self.cwd, self.env, self.previous, list(self.pushed)
        self.parse(")")
        self.cwd, self.env, self.previous, self.pushed = saved

    def nested(self, text: str) -> Parser:
        return Parser(text, self.cwd, self.env, self.out)

    def redirect(self, cmd: Command) -> None:
        s = self.s
        op = REDIRECT.match(s, self.i).group()
        self.i += len(op)
        if op in ("<(", ">("):
            self.subshell()
            cmd.words.append(UNKNOWN)
            return
        while s[self.i:self.i + 1] in (" ", "\t"):
            self.i += 1
        word, quoted = self.word()
        if op in ("<<", "<<-"):
            self.heredocs.append((cmd, word, quoted, op == "<<-"))
        elif op == "<<<":
            cmd.stdin.append(word)
            cmd.words.append(word)
        elif word and not (op.endswith("&") and (word.isdigit() or word == "-")):
            cmd.redirects.append(word)

    def read_heredocs(self) -> None:
        for cmd, delimiter, quoted, strip_tabs in self.heredocs:
            start, lines = self.i, []
            while self.i < len(self.s):
                end = self.s.find("\n", self.i)
                end = len(self.s) if end < 0 else end
                line = self.s[self.i:end]
                self.i = min(end + 1, len(self.s))
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    body = "\n".join(lines)
                    cmd.stdin.append(body if quoted else self.nested(body).quoted_text(""))
                    break
                lines.append(line)
            else:
                # No end marker, or `<<` was a shift in `$((1<<2))`: check the
                # lines as commands.
                self.i = start
        self.heredocs = []

    def word(self) -> tuple[str, bool]:
        """The next word, and whether any of it was quoted."""
        s, out, quoted = self.s, [], False
        while self.i < len(s):
            c = s[self.i]
            if c in " \t\n;&|<>()":
                break
            if c == "\\":
                if s[self.i + 1:self.i + 2] != "\n":
                    out.append(s[self.i + 1:self.i + 2])
                    quoted = True
                self.i += 2
            elif c == "'":
                end = s.find("'", self.i + 1)
                end = len(s) if end < 0 else end
                out.append(s[self.i + 1:end])
                self.i, quoted = end + 1, True
            elif c == '"':
                self.i += 1
                out.append(self.quoted_text('"'))
                quoted = True
            elif c == "$" and s.startswith("$'", self.i):
                end = self.i + 2
                while end < len(s) and s[end] != "'":
                    end += 2 if s[end] == "\\" else 1
                text = s[self.i + 2:end]
                out.append(re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), text))
                self.i, quoted = end + 1, True
            elif c in "$`":
                out.append(self.expansion())
            elif c == "~":
                tilde = TILDE.match(s, self.i).group()
                at_start = not out or out[-1].endswith(("=", ":", "@"))
                out.append(os.path.expanduser(tilde) if at_start else tilde)
                self.i += len(tilde)
            else:
                plain = PLAIN.match(s, self.i).group()
                out.append(plain)
                self.i += len(plain)
        return "".join(out), quoted

    def quoted_text(self, closer: str) -> str:
        """Text up to `closer` (or the end), expanded as in double quotes."""
        s, out = self.s, []
        while self.i < len(s):
            c = s[self.i]
            if c == '"':
                self.i += 1
                if closer:
                    break
                out.append(c)
            elif c == "\\":
                following = s[self.i + 1:self.i + 2]
                if following != "\n":
                    out.append(following if following in '$`"\\' else c + following)
                self.i += 2
            elif c in "$`":
                out.append(self.expansion())
            else:
                plain = PLAIN_QUOTED.match(s, self.i).group()
                out.append(plain)
                self.i += len(plain)
        return "".join(out)

    def expansion(self) -> str:
        """Resolve the `$` or backtick at the current position."""
        s, start = self.s, self.i
        if s[start] == "`":
            end = start + 1
            while end < len(s) and s[end] != "`":
                end += 2 if s[end] == "\\" else 1
            self.i = end + 1
            self.nested(re.sub(r"\\([\\`$])", r"\1", s[start + 1:end])).parse()
            return UNKNOWN
        if s.startswith("$(", start):
            self.i = start + 2
            self.subshell()
            return UNKNOWN
        variable = VARIABLE.match(s, start)
        if variable:
            self.i = variable.end()
            name = variable[1] or variable[2]
            return self.env.get(name, os.environ.get(name, f"${name}"))
        self.i += 1
        return "" if s.startswith('$"', start) else "$"

    def close(self, cmd: Command) -> None:
        """Work out what `cmd` runs and what it changes for later commands."""
        argv = list(cmd.words)
        if argv[:1] == ["function"]:
            argv = argv[2:]
        while argv and (argv[0] in KEYWORDS or ASSIGNMENT.match(argv[0])):
            assignment = ASSIGNMENT.match(argv.pop(0))
            if assignment:
                cmd.assigned[assignment[1]] = assignment[2]
        if not argv:
            self.env = {**self.env, **cmd.assigned}
        while argv and os.path.basename(argv[0]) in WRAPPERS:
            name = os.path.basename(argv[0])
            if name == "command" and argv[1:2] in (["-v"], ["-V"]):
                break  # only looks the command up
            with_value, skip = WRAPPERS[name]
            i = 1
            while i < len(argv) and (argv[i].startswith("-") or ASSIGNMENT.match(argv[i])):
                assignment = ASSIGNMENT.match(argv[i])
                if assignment:
                    cmd.assigned[assignment[1]] = assignment[2]
                i += 2 if len(argv[i]) == 2 and argv[i][1] in with_value else 1
            argv = argv[i + skip:]
        cmd.argv = argv
        if cmd.name in ("export", "declare", "local", "readonly", "typeset"):
            found = [ASSIGNMENT.match(word) for word in argv[1:]]
            self.env = {**self.env, **{m[1]: m[2] for m in found if m}}
        elif cmd.name == "read":
            self.env = {**self.env, **{w: UNKNOWN for w in argv[1:] if w.isidentifier()}}
        elif cmd.name == "for" and argv[2:3] == ["in"] and len(argv) > 3:
            values, value = argv[3:], f"${argv[1]}"
            if Parser.loop_pass is not None:
                value = values[Parser.loop_pass // Parser.combinations % len(values)]
            Parser.combinations *= len(values)
            self.env = {**self.env, argv[1]: value}
        elif cmd.name in ("cd", "pushd", "popd"):
            left = self.cwd
            if cmd.name == "popd":
                self.cwd = self.pushed.pop() if self.pushed else left
            elif "-" in argv:
                self.cwd = self.previous
            else:
                target = next((w for w in argv[1:] if not w.startswith("-")), HOME)
                self.cwd = os.path.join(left, target)
            if cmd.name == "pushd":
                self.pushed.append(left)
            self.previous = left
        if cmd.words or cmd.redirects or cmd.stdin:
            self.out.append(cmd)


def shell_script(cmd: Command) -> list[str]:
    """The command text a shell runs: `-c TEXT`, or stdin when no file is named."""
    args, has_c = iter(cmd.argv[1:]), False
    for arg in args:
        if arg[:1] in ("-", "+") and len(arg) > 1:
            has_c = has_c or bool(re.match(r"-[A-Za-z]*c", arg))
            if re.match(r"[-+][A-Za-z]*[oO]$", arg):
                next(args, None)  # `-o pipefail`
        else:
            return [arg] if has_c else []
    return cmd.input_texts()


def parse_commands(text: str, cwd: str) -> list[Command]:
    commands: list[Command] = []
    Parser(text, cwd, {}, commands).parse()
    for cmd in commands:  # grows while it is walked
        if cmd.name in SHELLS:
            scripts = shell_script(cmd)
        elif cmd.name == "eval":
            scripts = [" ".join(cmd.argv[1:])]
        else:
            scripts = []
        for script in scripts:
            Parser(script, cmd.cwd, cmd.env, commands).parse()
        if cmd.name in FINDERS:
            for i, word in enumerate(cmd.argv):
                if word in EXEC_FLAGS:
                    inner = Command(cmd.cwd, cmd.env)
                    for part in cmd.argv[i + 1:]:
                        if part in (";", "+"):
                            break
                        inner.words.append(part)
                    Parser("", cmd.cwd, cmd.env, commands).close(inner)
    return commands


# --- GitHub ------------------------------------------------------------------

# A github.com repository URL (https, ssh or scp style), anchored at the start.
GITHUB_URL = re.compile(
    r"(?:(?:https?|git|ssh|git\+ssh)://(?:[^/@]*@)?(?:www\.|ssh\.)?github\.com(?::\d+)?/+"
    r"|(?:[^/@:]+@)?(?:ssh\.)?github\.com:/*)([^/\s:@]+)/[^/\s]+", re.I)
# The owner in any github.com URL inside a git argument, for example in
# `-c url.<url>.insteadOf=x`.
GITHUB_OWNER_IN_WORD = re.compile(
    r"(?<![\w.-])(?:www\.|ssh\.)?github\.com(?::\d+/|[:/])/*([^/\s:@]+)/", re.I)

BLOCKED_REPO_VERBS = {"archive", "create", "delete", "fork", "new", "rename", "transfer"}
# `gh` subcommands whose first argument is a repository.
REPO_ARGUMENT = {("repo", verb) for verb in
                 ("clone", "edit", "set-default", "sync", "unarchive", "view")}
REPO_ARGUMENT |= {(group, "install") for group in ("extension", "extensions", "ext")}

# Options that take a value, so that the value is not read as an argument. The
# short ones are limited to those that are not also a common switch.
GH_SHORT, GH_LONG = "BFHLRSXblqt", {
    "add-topic", "base", "body", "body-file", "branch", "comment", "default-branch",
    "description", "head", "homepage", "jq", "json", "label", "limit", "method",
    "milestone", "pin", "remove-topic", "repo", "search", "source", "state",
    "template", "title", "upstream-remote-name", "visibility"}
API_SHORT, API_LONG = "FHXfpqt", {
    "cache", "field", "header", "hostname", "input", "jq", "method", "preview",
    "raw-field", "template"}

REPO_MUTATIONS = re.compile(
    r"\b(?:create|cloneTemplate|delete|transfer|archive|fork|update)Repository\s*\(")

_allowed_owners: set | None = None


def allowed_owners() -> set:
    """Lowercase owners that commands may name. Resolved once, on first use."""
    global _allowed_owners
    if _allowed_owners is None:
        extra = os.environ.get("BASH_GUARD_ALLOWED_OWNERS", "").split(",")
        _allowed_owners = {owner.strip().lower() for owner in extra if owner.strip()}
        origin = GITHUB_URL.match(git_output(PROJECT_DIR, "remote", "get-url", "origin"))
        if origin:
            _allowed_owners.add(origin[1].lower())
    return _allowed_owners


def git_output(directory: str, *args: str) -> str:
    """Output of a local git command, or "" when it fails."""
    try:
        run = subprocess.run(["git", "-C", directory, *args], capture_output=True,
                             text=True, timeout=5)
        return run.stdout.strip() if run.returncode == 0 else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def require_owner(what: str, owner: str | None) -> None:
    """Deny unless `owner` is allowed. None, a placeholder for the current
    repository (`{owner}`, `:owner`) and command output are left alone."""
    if not owner or owner[0] in ":{" or UNKNOWN in owner:
        return
    if owner.lower() in allowed_owners():
        return
    if not allowed_owners():
        deny(f"{what} names a repository, but no owner is allowed: `origin` is not a "
             "github.com remote. Set $BASH_GUARD_ALLOWED_OWNERS.")
    if owner.startswith("$"):
        deny(f"{what}: cannot tell who owns the repository because {owner} is not set "
             "here. Write the owner out, or use {owner}/{repo} with `gh api`.")
    deny(f"{what}: owner {owner!r} is not in the allowed set "
         f"[{', '.join(sorted(allowed_owners()))}]. If it is yours, add it to "
         "$BASH_GUARD_ALLOWED_OWNERS.")


def repo_owner(spec: str) -> str | None:
    """The owner in `[HOST/]OWNER/REPO` or a repository URL; None if there is none.
    For a host other than github.com it returns the host, which is never allowed."""
    if "://" in spec or re.match(r"[^/]*@", spec):
        url = GITHUB_URL.match(spec)
        return url[1] if url else spec
    parts = spec.strip("/").split("/")
    if spec.startswith("$"):
        return parts[0]  # an unset variable, which require_owner denies
    if len(parts) > 2 and "." in parts[0]:
        host = parts.pop(0)
        if host.lower() not in ("github.com", "www.github.com"):
            return host
    return parts[0] if len(parts) > 1 else None


def split_flags(args: list, short: str, long: set) -> tuple[list, list]:
    """Split arguments as gh's flag parser does: (arguments, [(flag, value)]).
    `short` and `long` name the flags that take a value."""
    words, flags, rest = [], [], iter(args)
    for arg in rest:
        if arg == "--":
            words += rest
        elif arg.startswith("--"):
            name, equals, value = arg[2:].partition("=")
            if not equals and name in long:
                value = next(rest, "")
            flags.append((name, value))
        elif arg.startswith("-") and len(arg) > 1:
            for i, letter in enumerate(arg[1:], 2):
                if letter in short:
                    value = arg[i + 1:] if arg[i:i + 1] == "=" else arg[i:]
                    flags.append((letter, value or next(rest, "")))
                    break
                flags.append((letter, ""))
        else:
            words.append(arg)
    return words, flags


def check_gh(cmd: Command) -> None:
    words, flags = split_flags(cmd.argv[1:], GH_SHORT, GH_LONG)
    group, verb = (words + ["", ""])[:2]
    if group == "repo":
        words, flags = split_flags(cmd.argv[1:], GH_SHORT + "dhsu", GH_LONG)
    if ("help", "") in flags:
        return
    default_repo = {**os.environ, **cmd.env, **cmd.assigned}.get("GH_REPO", "")
    if group == "api":
        if re.search(r"\{owner\}|:owner\b", " ".join(cmd.argv)):
            require_owner(f"`gh api` with GH_REPO={default_repo}", repo_owner(default_repo))
        check_gh_api(cmd)
        return
    if group == "auth" and (verb in ("token", "git-credential") or (
            verb == "status" and {"t", "show-token"} & {flag for flag, _ in flags})):
        deny("this prints the GitHub token. Use `gh auth status` to check the login.")
    if group == "repo" and verb in BLOCKED_REPO_VERBS:
        deny(f"`gh repo {verb}` is blocked: creating, deleting, transferring, renaming, "
             "archiving and forking repositories is left to the user.")

    named = [value for flag, value in flags if flag in ("R", "repo")]
    if (group, verb) in REPO_ARGUMENT:
        named += words[2:3]
    elif group in ("issue", "pr") and re.match("https?://", "".join(words[2:3])):
        named.append(words[2])
    if not any(named) and group not in ("auth", "config"):
        named = [default_repo]
    if (group, verb) == ("repo", "sync"):  # a second repository, not an override
        named += [value for flag, value in flags if flag in ("s", "source")]
    for value in named:
        for spec in value.split(","):
            if not re.search(r"\s", spec):
                require_owner(f"`gh {group} {verb}` on {spec}", repo_owner(spec))


def check_gh_api(cmd: Command) -> None:
    words, flags = split_flags(cmd.argv[1:], API_SHORT, API_LONG)
    fields = [value.partition("=")[::2] for flag, value in flags
              if flag in ("f", "F", "field", "raw-field")]
    body = any(flag == "input" for flag, _ in flags)
    methods = [value.upper() for flag, value in flags if flag in ("X", "method")]
    method = methods[-1] if methods else "POST" if fields or body else "GET"

    endpoint = next(iter(words[words.index("api") + 1:]), "") if "api" in words else ""
    endpoint = re.sub(r"^https?://[^/]+", "", endpoint, flags=re.I)
    path = posixpath.normpath("/" + unquote(re.split(r"[?#]", endpoint)[0]))
    parts = [part for part in path.split("/") if part]
    kind = parts[0].lower() if parts else ""

    if kind == "graphql":
        for text in cmd.input_texts():  # `--input -` or `-F query=@-`
            try:
                request = json.loads(text)
            except ValueError:
                request = {"query": text}
            if isinstance(request, dict):
                variables = request.get("variables")
                fields.append(("query", str(request.get("query"))))
                fields += [(key, str(value)) for key, value in
                           (variables.items() if isinstance(variables, dict) else ())]
        query = " ".join(value for key, value in fields if key == "query")
        code = re.sub(r'"(?:\\.|[^"\\])*"', '""', query)
        if any(map(REPO_MUTATIONS.search, [code, *cmd.input_texts()])):
            deny("this GraphQL mutation can create, rename or archive a repository. "
                 "Use `gh repo edit` for other settings.")
        query = re.sub(r'("(?:\\.|[^"\\])*")|#[^\n]*', lambda m: m[1] or " ", query)  # comments
        owners = re.findall(r'\brepository\s*\([^)]*?\bowner\s*:\s*"([^"]+)"', query)
        if re.search(r"\brepository\s*\(", query):
            names = {"owner", *re.findall(r"\bowner\s*:\s*\$(\w+)", query)}
            owners += [value for key, value in fields if key in names]
        for owner in owners:
            require_owner("this GraphQL query", owner)
        return

    if kind == "repos" and len(parts) > 1:
        require_owner(f"`gh api {'/'.join(parts[:3])}`", parts[1])
    if method in ("GET", "HEAD"):
        return
    if parts[:2] == ["user", "repos"] or (kind == "orgs" and parts[2:] == ["repos"]):
        deny("creating repositories is left to the user.")
    if kind not in ("repos", "repositories"):
        return
    # One segment may stand for "owner/repo" when it comes from a variable or a
    # command; then `repos/X/labels` is a collection and not a repository.
    combined = len(parts) == 3 and (UNKNOWN in parts[1] or parts[1].startswith("$"))
    is_repo = len(parts) <= (3 if kind == "repos" else 2)
    if len(parts) <= 4 and parts[-1] in ("transfer", "forks", "generate"):
        deny(f"`{parts[-1]}` through `gh api` is blocked: transferring, forking and "
             "creating repositories is left to the user.")
    if is_repo and method not in ("POST", "PATCH", "PUT"):
        deny("deleting repositories is left to the user.")
    if is_repo and not (combined and method != "PATCH"):
        changes = {key for key, value in fields if key != "archived" or value != "false"}
        if body or changes & {"name", "archived"}:
            deny("this can rename or archive the repository, which is left to the user. "
                 "Pass other settings one by one with -f/-F, or use `gh repo edit`.")


# --- git ---------------------------------------------------------------------

GIT_VALUE_OPTIONS = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}
URL_COMMANDS = {"clone", "config", "fetch", "ls-remote", "pull", "push", "remote", "submodule"}
WORKTREE_HINT = (
    "The main checkout stays on main; do branch work in a worktree:\n"
    "  git worktree add .worktrees/<project>/<slug> -b <project>/<slug> main\n"
    "  cd .worktrees/<project>/<slug>\n"
    "See AGENTS.md -> 'When to use a worktree'.")


def split_git(cmd: Command) -> tuple[str, str, list[str]]:
    """The directory (with `-C`), the subcommand and its arguments."""
    args, tree, i = cmd.argv[1:], cmd.cwd, 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            tree = os.path.join(tree, args[i + 1])
        i += 2 if args[i] in GIT_VALUE_OPTIONS else 1
    return tree, (args[i] if i < len(args) else ""), args[i + 1:]


def check_git(cmd: Command) -> None:
    args = cmd.argv[1:]
    tree, sub, rest = split_git(cmd)

    if sub in URL_COMMANDS:
        # All arguments, because `-c` can carry a URL too. A remote name, a local
        # path or another host is not checked.
        for word in args:
            for owner in GITHUB_OWNER_IN_WORD.findall(word):
                require_owner(f"`git {sub}`", owner)
            if Parser.loop_pass is None and word.startswith("$"):
                deny(f"`git {sub}` with {word}: the loops have too many combinations to "
                     "check. Split the command into smaller loops.")
    if sub in ("checkout", "switch") and is_main_checkout(tree):
        check_branch_change(sub, rest, tree)


def common_git_dir(directory: str) -> tuple[str, str]:
    """(git dir, git dir shared by all worktrees) for `directory`, or ("", "")."""
    lines = git_output(directory, "rev-parse", "--git-dir", "--git-common-dir").splitlines()
    if len(lines) != 2:
        return "", ""
    own, shared = (os.path.realpath(os.path.join(directory, line)) for line in lines)
    return own, shared


def is_main_checkout(directory: str) -> bool:
    """True when `directory` is in this project's main working tree. Any of its
    subdirectories counts; linked worktrees and other repositories do not."""
    own, shared = common_git_dir(directory)
    return bool(own) and own == shared == common_git_dir(PROJECT_DIR)[1]


def check_branch_change(sub: str, args: list, tree: str) -> None:
    """Deny a checkout/switch that would move the main checkout off `main`.
    `git checkout main` and restoring files stay allowed."""
    options = args[:args.index("--")] if "--" in args else args
    long = {arg.split("=", 1)[0] for arg in options if arg.startswith("--")}
    short = {letter for arg in options if re.match(r"-[A-Za-z]", arg) for letter in arg[1:]}
    leaves = ({"--orphan", "--detach", "--create", "--force-create", "--track"} & long
              or short & set("bBdt" if sub == "checkout" else "cCdt"))
    if not leaves:
        target = next((arg for arg in args if arg == "-" or not arg.startswith("-")), "")
        if "--" in args or target in ("", "main", "master", "HEAD"):
            return  # restores files, or stays on main
        if sub == "checkout" and target != "-" and not git_output(
                tree, "rev-parse", "--verify", "--quiet", f"refs/heads/{target}"):
            return  # not a branch, so this restores a file
    deny(f"`git {' '.join([sub, *args])}` would move the main checkout off main. {WORKTREE_HINT}")


# --- Credentials -------------------------------------------------------------

# Files, and directories with everything in them. Under ~/.claude, ~/.codex and
# ~/.gemini only the credential files are listed: memory and saved tool output live
# there too, and the agents have to be able to read those.
CREDENTIALS = ["/etc/sudoers", "/etc/sudoers.d", "/etc/shadow"]
# Directories that hold a credential file among other things. Naming a file or
# folder inside them is fine; copying or searching all of them is not, and neither is
# writing a whole folder into them. For the folders above, see holds_credentials.
CREDENTIAL_PARENTS = []
for _home in sorted({HOME, os.path.realpath(HOME)}):
    CREDENTIALS += [f"{_home}/{_path}" for _path in (".ssh", ".aws", ".config/gh", ".netrc")]
for _variable, _default, _files in (
        ("CLAUDE_CONFIG_DIR", ".claude", (".credentials.json", ".claude.json")),
        ("CODEX_HOME", ".codex", ("auth.json",)),
        ("", ".gemini", ("api-key", "antigravity-cli/antigravity-oauth-token"))):  # no variable
    for _parent in sorted({f"{HOME}/{_default}", f"{os.path.realpath(HOME)}/{_default}",
                           os.path.normpath(os.environ.get(_variable) or f"{HOME}/{_default}")}):
        CREDENTIAL_PARENTS.append(_parent)
        CREDENTIALS += [f"{_parent}/{_file}" for _file in _files]

READ_COMMANDS = {
    "cat", "less", "more", "head", "tail", "bat", "view", "cp", "mv", "ln", "rsync",
    "scp", "tar", "zip", "grep", "egrep", "fgrep", "rg", "ag", "ack", "find", "fd",
    "fdfind", "ls", "xxd", "hexdump", "od", "strings", "openssl", "sed", "awk", "gawk",
    "mawk", "nawk", "dd", "nl", "tac", "cut", "paste", "tee", "base64", "zcat", "jq",
    "yq", "sort", "uniq", "diff", "cmp", "curl", "blame", "wc",
}
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
# These name a file without showing what is in it.
PATH_ONLY = {"test", "[", "[[", "stat", "chmod", "chown", "mkdir", "touch", "rm"}
NAMES_ONLY = PATH_ONLY | {"ls", "echo", "basename", "dirname", "du"}
INTERPRETER = re.compile(r"(?:python[\d.]*|perl|ruby|node)$")


def canonical(path: str) -> str:
    """Resolve `.`, `..` and repeated slashes. normpath keeps a leading `//`."""
    return re.sub(r"^//+", "/", os.path.normpath(path))


def glob_matches(name: str, pattern: str) -> bool:
    if name == pattern or not re.search(r"[*?[]", pattern):
        return name == pattern
    # As in a shell, `*` does not match a leading dot.
    return fnmatch.fnmatchcase(name, pattern.replace("[^", "[!")) and (name[:1] != "." or pattern[:1] == ".")


def is_credential(path: str) -> bool:
    """True for a path (or glob) that is, or lies below, a CREDENTIALS entry, for the
    environment of a process, which can hold a token, and for the links in /proc that
    lead to all other files."""
    parts = path.split("/")
    if parts[1:2] == ["proc"] and any(glob_matches(name, part) for part in parts[3:]
                                  for name in ("environ", "root", "cwd")):
        return True
    for entry in CREDENTIALS:
        wanted = entry.split("/")
        if len(parts) >= len(wanted) and all(map(glob_matches, wanted, parts)):
            return True
    return False


def holds_credentials(path: str) -> bool:
    """True for a folder (or glob) that has a credential somewhere below it. In /proc
    these are the folders above the entries that is_credential names."""
    glob = r"[^/]*[*?[][^/]*"
    if re.match(rf"/proc(?:/(?:self|thread-self|\d+|{glob})(?:/(?:task|{glob})(?:/[^/]+)?)?)?$",
                path):
        return True
    parts = path.rstrip("/").split("/")
    return any(len(parts) < len(wanted) and all(map(glob_matches, wanted, parts))
               for wanted in (entry.split("/") for entry in CREDENTIALS))


def expand_braces(word: str) -> list[str]:
    """`a{b,c}` -> `ab`, `ac`. Quoted braces too: the quotes are gone by now."""
    if len(word) > 2000:  # a text, not a path
        return [word]
    done, todo = [], [word]
    while todo and len(done) + len(todo) < 100:
        text = todo.pop()
        for braces in re.finditer(r"\{([^{}]*)\}", text):
            if "," in braces[1]:
                todo += [text[:braces.start()] + part + text[braces.end():]
                         for part in braces[1].split(",")]
                break
        else:
            done.append(text)
    return [word] if done == [word] else [os.path.expanduser(text) for text in done + todo]


def candidate_paths(word: str, cwd: str) -> list[str]:
    """Paths a word can stand for: itself, `--file=PATH`, `-f/PATH`, `@PATH`, `{A,B}`."""
    forms = set()
    for text in expand_braces(word):
        forms |= {text, text.partition("=")[2]}
        attached = re.match(r"-[A-Za-z]+(\.{0,2}/.*)", text, re.S)
        if attached:
            forms.add(attached[1])
    return [canonical(os.path.join(cwd, form.lstrip("@"))) for form in forms if form]


def reads_whole_tree(cmd: Command) -> bool:
    if cmd.name in ("rg", "ag", "ack", "tar", "zip", "rsync", "mv"):
        return True
    if cmd.name in FINDERS:
        return cmd.feeds_xargs or bool(EXEC_FLAGS & set(cmd.argv))
    if cmd.name == "git":  # these two also read folders outside a repository
        return split_git(cmd)[1] in ("diff", "grep")
    if cmd.name in ("grep", "egrep", "fgrep"):
        recursive = r"-[A-Za-z0-9]*[rR]|--(?:dereference-)?recursive$|(?:--directories=)?recurse$"
    elif cmd.name in ("cp", "scp", "diff"):
        recursive = r"-[A-Za-z0-9]*[rRa]|--(?:recursive|archive)$"
    else:
        return False
    return any(re.match(recursive, arg) for arg in cmd.argv[1:])


# Options whose value is the next word. It is not a folder that the command reads.
_SEARCH = {"-e", "-f", "-m", "-A", "-B", "-C", "--regexp", "--file", "--max-count",
           "--after-context", "--before-context", "--context"}
_GREP = _SEARCH | {"-d", "-D", "--directories", "--devices", "--include", "--exclude",
                   "--exclude-dir", "--exclude-from", "--binary-files", "--label",
                   "--group-separator"}
_RG = _SEARCH | {"-g", "-t", "-T", "-j", "-M", "-r", "-E", "-d", *(f"--{name}" for name in (
    "color colors context-separator dfa-size-limit encoding engine field-context-separator "
    "field-match-separator generate glob hostname-bin hyperlink-format iglob ignore-file "
    "max-columns max-depth maxdepth max-filesize path-separator pre pre-glob "
    "regex-size-limit replace sort sortr threads type type-add type-clear type-not").split())}
_FD = {"-c", "-C", "-d", "-e", "-E", "-j", "-o", "-S", "-t", *(f"--{name}" for name in (
    "and base-directory batch-size changed-before changed-within color exact-depth exclude "
    "extension format ignore-file max-buffer-time max-depth max-results min-depth newer older "
    "owner path-separator search-path size threads type").split())}
_COPY = {"-t", "-S", "--target-directory", "--suffix"}
VALUE_OPTIONS = {
    "grep": _GREP, "egrep": _GREP, "fgrep": _GREP, "rg": _RG, "ag": _SEARCH, "ack": _SEARCH,
    "git grep": _SEARCH | {"--threads", "--max-depth"},
    "git diff": {"-S", "-G", "-O"}, "cp": _COPY, "mv": _COPY,
    "scp": {"-c", "-F", "-i", "-J", "-l", "-o", "-P", "-S"},
    "rsync": {"-e", "-f", "--rsh", "--filter", "--include", "--exclude", "--include-from",
              "--exclude-from"},
    "tar": {"-C", "-f", "-T", "-X", "--directory", "--file", "--files-from", "--exclude"},
    "zip": {"-x", "-i"}, "diff": {"-x", "-X", "-I", "-U", "-C", "-W", "--exclude"},
}


def value_option(arg: str, known: set) -> tuple[str, str | None]:
    """The option in `arg` that takes a value, or "", and the value. None: the next word."""
    if arg.startswith("--"):
        option, equals, value = arg.partition("=")
        return (option, value if equals else None) if option in known else ("", "")
    for end, letter in enumerate(arg[1:], 2):
        if f"-{letter}" in known:
            return f"-{letter}", arg[end:] or None
    return "", ""


def finder_folders(cmd: Command) -> list[str]:
    """Every word of `find` or `fd` before the first `-exec`, because a start folder can
    also be the value of an option, and the current folder if no word is a start folder."""
    args = cmd.argv[1:]
    actions = [i for i, arg in enumerate(args) if arg in EXEC_FLAGS]
    if not cmd.feeds_xargs and all(os.path.basename(args[i + 1]) in NAMES_ONLY
                                   for i in actions if i + 1 < len(args)):
        return []
    args = args[:actions[0]] if actions else args
    if cmd.name == "find":
        named = [arg for arg in args if not re.match(r"-(?:[HLP-]|O\d*)$", arg)]
        implicit = not named or named[0][:1] in ("-", "(", "!")
    else:  # fd [PATTERN [FOLDER ...]]
        named, words = [], iter(args)
        for arg in words:
            if arg == "--":
                named += words
            elif arg[:1] != "-":
                named.append(arg)
            elif value_option(arg, _FD)[1] is None:
                next(words, "")
        implicit = len(named) < 2 and not any(
            arg.startswith(("--search-path", "--base-directory", "-C")) for arg in args)
    return [path for word in args + ["."] * implicit for path in candidate_paths(word, cmd.cwd)]


def read_folders(cmd: Command) -> list[str]:
    """What a command reads with everything below it, as far as its words show: no
    options and their values, no search pattern, and not the target of a copy."""
    if not reads_whole_tree(cmd):
        return []
    name, args, folder = cmd.name, cmd.argv[1:], cmd.cwd
    if name in FINDERS:
        return finder_folders(cmd)
    if name == "git":
        folder, sub, args = split_git(cmd)
        name = f"git {sub}"
    known, options, paths = VALUE_OPTIONS.get(name, set()), set(), []
    words = iter(args)
    for arg in words:
        if arg == "--":
            paths += [(word, folder) for word in words]
        elif arg == "-" or not arg.startswith("-"):
            paths.append((arg, folder))
        else:
            option, value = value_option(arg, known)
            value = next(words, "") if value is None else value
            options.add(option or arg)
            if name == "tar" and option in ("-C", "--directory"):
                folder = os.path.join(folder, value)
    if cmd.name in SEARCHERS or name == "git grep":
        if not options & {"-e", "-f", "--regexp", "--file", "--files"}:
            paths = paths[1:]
        # A search that names no file or folder reads the current one, or for some a pipe.
        elsewhere = (cmd.piped_from and name in ("rg", "ag", "ack")
                     or name == "git grep" and "--no-index" not in options
                     or options & {"--version", "--help"}
                     or name == "rg" and options & {"-V", "-h", "--type-list"})
        if not paths and not elsewhere:
            paths = [(".", folder)]
    elif name in ("cp", "mv", "scp", "rsync") and not options & {"-t", "--target-directory"}:
        paths = paths[:-1]
    return [path for word, start in paths for path in candidate_paths(word, start)]


def check_credentials(commands: list[Command]) -> None:
    def check(path: str) -> None:
        if is_credential(path):
            deny(f"{path} holds credentials; reading, copying or writing it is blocked.")

    def deny_tree(path: str) -> None:
        deny(f"{path} holds credentials among other files. Name the file or folder you need.")

    for cmd in commands:
        for target in cmd.redirects:
            for path in candidate_paths(target, cmd.cwd):
                check(path)

    # The path and the command that reads it can be apart (`F=path; cat $F`,
    # `echo path | xargs cat`), so one reader makes every word count.
    names = {os.path.basename(word) for cmd in commands for word in cmd.words}
    if not (names & READ_COMMANDS or any(map(INTERPRETER.match, names))):
        return
    for cmd in commands:
        by_xargs = any(os.path.basename(word) == "xargs" for word in cmd.words)
        source = cmd.piped_from if by_xargs else None
        while source and cmd.name not in NAMES_ONLY | {"", "xargs"}:
            source.feeds_xargs, source = True, source.piped_from
    for cmd in commands:
        if cmd.name in PATH_ONLY:
            continue
        words = list(cmd.words)
        if cmd.name in SEARCHERS and not any(
                re.match(r"-[A-Za-z0-9]*[ef]|--(?:regexp|file|files)(?:=|$)", arg)
                for arg in cmd.argv[1:]):
            args = iter(cmd.argv[1:])
            pattern = next((next(args, None) if arg == "--" else arg for arg in args
                            if arg == "--" or not arg.startswith("-")), None)
            if pattern is not None:
                words.remove(pattern)
        for word in words:
            for path in candidate_paths(word, cmd.cwd):
                check(path)
                if path in CREDENTIAL_PARENTS and cmd.name != "git" and reads_whole_tree(cmd):
                    deny_tree(path)
        for path in read_folders(cmd):
            check(path)
            if holds_credentials(path):
                deny_tree(path)
        # Code for an interpreter: look for paths inside the text as well.
        if any(INTERPRETER.match(os.path.basename(w)) or w == "xargs" for w in cmd.words):
            for text in [*cmd.words, *cmd.input_texts()]:
                for piece in re.findall(r"[^\s'\"`;|&()<>=,]+", text):
                    path = os.path.expanduser(os.path.expandvars(piece))
                    if path.startswith("/"):
                        check(canonical(path))


# --- Options that turn a read-only command into something else ----------------

def check_unapproved(cmd: Command) -> None:
    """Antigravity runs a list of read-only commands without asking (see
    .devcontainer/antigravity/settings.json) and knows nothing about their options."""
    options = {arg.partition("=")[0] for arg in cmd.argv[1:]}
    if cmd.name == "git" and "--output" in options:
        deny("`git --output` writes a file. Leave it out and read the output.")
    if cmd.name == "rg" and options & {"--pre", "--hostname-bin"}:
        deny("this option of `rg` starts another program. Leave it out.")


# --- Token output -------------------------------------------------------------

TOKEN_VARIABLES = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                   "GEMINI_API_KEY"}


def check_token_output(commands: list[Command]) -> None:
    """Deny printing a token variable, also through a pipe. Only commands that do
    not show their input may take it: `echo "$GH_TOKEN" | gh auth login --with-token`."""
    values = [value for value in map(os.environ.get, TOKEN_VARIABLES) if value]
    logins = (["gh", "auth", "login"], ["docker", "login"])
    consumed = [cmd.piped_from for cmd in commands if cmd.piped_from and (
        cmd.name == "wc" or any(cmd.argv[:len(login)] == login for login in logins))]
    for cmd in commands:
        if any(cmd is source for source in consumed):
            continue
        if (cmd.name in ("echo", "printf") and any(v in word for v in values for word in cmd.argv)
                or cmd.name == "printenv" and TOKEN_VARIABLES & set(cmd.argv)):
            deny("this prints an access token. Use `gh auth status` to check the GitHub login.")


# --- Entry point -------------------------------------------------------------

def main() -> None:
    global PROJECT_DIR, FROM_ANTIGRAVITY
    data = json.loads(sys.stdin.buffer.read())
    if "toolCall" in data:
        FROM_ANTIGRAVITY = True
        call = data["toolCall"]
        if call["name"] != "run_command":
            return
        data = {"tool_name": "Bash", "cwd": data.get("cwd"),
                "tool_input": {"command": call["args"]["CommandLine"]}}
    # A hook that matches Bash also gets commands started by the Monitor tool.
    # They arrive as a Bash call, or as Monitor if the matcher names it.
    if data.get("tool_name") not in ("Bash", "Monitor"):
        return
    text = (data.get("tool_input") or {}).get("command")
    if not isinstance(text, str):
        return
    cwd = data.get("cwd") or os.getcwd()
    PROJECT_DIR = os.environ.get("CLAUDE_PROJECT_DIR") or cwd

    check_commands(text, cwd)
    combinations = Parser.combinations
    # With too many to try, a rule that depends on a loop variable cannot tell what
    # it stands for, and denies.
    for loop_pass in range(1, combinations) if combinations <= 200 else [None]:
        Parser.loop_pass, Parser.combinations = loop_pass, 1
        check_commands(text, cwd)


def check_commands(text: str, cwd: str) -> None:
    commands = parse_commands(text, cwd)
    for cmd in commands:
        if cmd.name == "sudo":
            deny("sudo is not available to the agent. Ask the user to run this command.")
        elif cmd.name == "gh":
            check_gh(cmd)
        elif cmd.name == "git":
            check_git(cmd)
        if FROM_ANTIGRAVITY:
            check_unapproved(cmd)
    check_credentials(commands)
    check_token_output(commands)


if __name__ == "__main__":
    main()
