"""Claude Code hook: refuse a `git commit` on main, or where the branch is unclear.

Reads the tool call as JSON on stdin. Exit code 2 refuses it and shows Claude
the reason; 0 lets it through. It guards against slips, not against deliberate
evasion. Standard library only.
"""
import json
import os
import re
import shlex
import subprocess
import sys

_CD = {"cd", "chdir", "pushd", "sl", "set-location", "push-location"}
_VALUE_OPTIONS = {"-c", "--namespace", "--config-env", "--exec-path"}


def folder(base, path):
    """*path* as seen from *base*, or None when that can't be told."""
    if base is None or path == "-":
        return None
    if os.name == "nt":
        path = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:/", path)    # Git Bash's /c/...
    path = os.path.join(base, os.path.expanduser(path))
    return path if os.path.isdir(path) else None


def branch(where):
    if where is None:
        return ""
    run = subprocess.run(["git", "-C", where, "branch", "--show-current"],
                         capture_output=True, text=True, timeout=10)
    return run.stdout.strip() if run.returncode == 0 else ""


def problem(command, where):
    """Why *command*, run in the folder *where*, is refused, or None."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    lexer.commenters = lexer.escape = ""        # a Windows path keeps its backslashes
    parts = [[]]
    for token in lexer:
        if token.strip(";&|()\n"):
            parts[-1].append(token)
        else:
            parts += [[token], []] if ")" in token else [[]]
    moved = False
    for words in filter(None, parts):
        names = [re.split(r"[\\/]", word)[-1].lower() for word in words]
        if ")" in words[0] and moved:
            where = None                        # a cd in a subshell ends with it
        elif names[0] in _CD:
            moved = True
            paths = [word for word in words[1:] if word.lower() not in ("-path", "-literalpath")]
            where = folder(where, paths[0]) if len(paths) == 1 else None
        git = next((i for i, name in enumerate(names) if name in ("git", "git.exe")), None)
        for word in words[:git]:
            if re.search(r"\bgit\b.*\bcommit\b", word, re.S) and word != command:
                reason = problem(word, where)   # such as bash -c "git commit"
                if reason:
                    return reason
        if git is None:
            continue
        target, rest = where, words[git + 1:]
        if any(word.startswith(("GIT_DIR=", "GIT_WORK_TREE=")) for word in words[:git]):
            target = None
        while rest and rest[0].startswith("-"):
            option = rest.pop(0)
            if option == "-C":
                target = folder(target, rest.pop(0)) if rest else None
            elif option.startswith(("--git-dir", "--work-tree")):
                target = None
                if "=" not in option:
                    rest = rest[1:]
            elif option in _VALUE_OPTIONS:
                rest = rest[1:]
        if rest[:1] == ["commit"]:
            name = branch(target)
            if name == "main":
                return "Committing on main is not allowed. Use another branch."
            if not name:
                return ("Can't tell which branch this commits to. Run the commit on its "
                        "own, with git -C \"<folder>\" commit.")
        elif rest[:1] in (["checkout"], ["switch"]):
            where = None                        # the branch may change before the commit
    return None


def main():
    call = json.load(sys.stdin)
    command = str(call.get("tool_input", {}).get("command", ""))
    if not re.search(r"\bgit\b.*\bcommit\b", command, re.S):
        return 0
    try:
        reason = problem(command, call.get("cwd"))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        reason = f"Can't tell which branch this commits to ({error})."
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
