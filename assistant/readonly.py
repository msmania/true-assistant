"""Read-only mode (READ_ONLY=true): the bot answers, but changes nothing.

Meant for trying another model against the real memory and conversations.
In this mode only tools known to read are allowed; everything else is refused
before it runs. Shell commands are allowed only when every part of the command
line is on a short list of commands that cannot write.
"""

import re
import shlex

REASON = (
    "This assistant is running in read-only mode, so nothing can be changed: no "
    "memory writes, file edits, pushes, GitHub writes or background jobs. Do not "
    "look for another way to do it. Answer from what you can read, and say what "
    "you would have saved or changed."
)

# Tools that only read. Anything not listed is refused, so a tool added by a
# later SDK version is blocked until someone decides it is safe. Sub-agents
# (Task, Agent) are left out: their own tool calls might not pass this check.
SAFE_TOOLS = {
    "Read", "Glob", "Grep", "LS", "WebFetch", "WebSearch", "TodoWrite",
    "ToolSearch", "BashOutput", "TaskOutput", "ExitPlanMode",
    "mcp__memory__memory_list", "mcp__memory__memory_read",
    "mcp__drive__drive_search", "mcp__drive__drive_list", "mcp__drive__drive_read",
    "mcp__jobs__job_list",
}

# Shell commands that cannot write, whatever their arguments.
_SAFE_COMMANDS = {
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "pwd", "echo", "date", "stat", "file",
    "which", "sort", "uniq", "cut", "tr", "jq", "diff", "du", "df", "tree", "basename",
    "dirname", "realpath", "true", "cd", "whoami", "uname", "id",
}
_SAFE_GIT = {
    "status", "log", "diff", "show", "ls-files", "ls-tree", "rev-parse", "blame",
    "describe", "grep", "cat-file", "shortlog", "rev-list", "merge-base",
}
_SAFE_GH = {
    ("pr", "view"), ("pr", "list"), ("pr", "diff"), ("pr", "checks"), ("pr", "status"),
    ("issue", "view"), ("issue", "list"), ("issue", "status"),
    ("run", "view"), ("run", "list"), ("repo", "view"), ("repo", "list"),
    ("release", "view"), ("release", "list"), ("workflow", "view"), ("workflow", "list"),
    ("search", "repos"), ("search", "issues"), ("search", "prs"), ("search", "code"),
    ("auth", "status"),
}
_SEPARATORS = re.compile(r"&&|\|\||[;|\n]")
# Redirection, substitution, background, and anything else that could write or
# run a second command out of sight.
_UNSAFE_SYNTAX = re.compile(r"[><`&]|\$\(|\bxargs\b")


def _segment_is_safe(segment: str) -> bool:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return False
    if not tokens:
        return True
    cmd, args = tokens[0], tokens[1:]
    if cmd in _SAFE_COMMANDS:
        return True
    if cmd == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls") for a in args)
    if cmd == "git":
        while args[:1] == ["-C"]:
            args = args[2:]
        return bool(args) and args[0] in _SAFE_GIT and "--output" not in " ".join(args)
    if cmd == "gh":
        if tuple(args[:2]) in _SAFE_GH:
            return True
        # `gh api` reads unless it is given a method or fields.
        return args[:1] == ["api"] and not any(
            a in ("-X", "-f", "-F", "--field", "--raw-field", "--input") or a.startswith("--method")
            or a.startswith("-X")
            for a in args
        )
    return False


def is_read_only_command(command: str) -> bool:
    without_and = command.replace("&&", ";")
    if _UNSAFE_SYNTAX.search(without_and):
        return False
    return all(_segment_is_safe(s) for s in _SEPARATORS.split(command))


def deny_reason(tool_name: str, tool_input: dict) -> str | None:
    """Why this tool call is refused in read-only mode, or None to allow it."""
    if tool_name == "Bash":
        if is_read_only_command(tool_input.get("command", "")):
            return None
        return REASON + " Only simple reading commands (ls, cat, grep, git log, gh pr view, ...) run in this mode."
    return None if tool_name in SAFE_TOOLS else REASON
