"""Hold remote write actions until the person approves them in Discord.

The agent may read anything. Commands that change something outside the
workspace are matched here and wait for a decision. This catches the ordinary
way of doing these things; it is not a sandbox, so a narrowly scoped GH_TOKEN
is still the hard limit on what the agent can reach.
"""

import re
import shlex
from collections.abc import Awaitable, Callable

from claude_agent_sdk import HookMatcher

from . import readonly

# Seconds to wait for a decision before treating it as "no".
APPROVAL_TIMEOUT = 15 * 60

# One entry per kind of gated shell command: (label shown to the person, pattern).
GATED_COMMANDS: list[tuple[str, re.Pattern]] = [
    # `git`, any global options (-C dir, -c key=value, --flag[=value]), then `push`.
    ("git push", re.compile(r"\bgit(?:\s+(?:-[Cc]\s+\S+|--?[\w-]+(?:=\S+)?))*\s+push\b")),
    (
        "GitHub write",
        re.compile(
            r"\bgh\s+(?:"
            r"pr\s+(?:create|merge|close|comment|edit|review|ready|reopen)"
            r"|issue\s+(?:create|close|comment|edit|delete|reopen|transfer)"
            r"|repo\s+(?:create|delete|edit|rename|archive|unarchive|fork|sync)"
            r"|release\s+(?:create|delete|edit|upload)"
            r"|workflow\s+(?:run|enable|disable)"
            r"|run\s+(?:rerun|cancel|delete)"
            r"|gist\s+(?:create|edit|delete)"
            r"|label\s+(?:create|edit|delete)"
            r"|secret\s+(?:set|delete)"
            r"|variable\s+(?:set|delete)"
            r")\b"
        ),
    ),
    (
        "GitHub API write",
        re.compile(
            r"\bgh\s+api\b[^|;&\n]*(?:"
            r"(?:-X|--method)[\s=]*(?!GET\b)[A-Za-z]+"
            r"|\s(?:-f|-F|--field|--raw-field|--input)\b"
            r")"
        ),
    ),
]

# Tools other than Bash that always wait, by exact tool name. Cloud-drive
# write tools go here when they are added.
GATED_TOOLS: dict[str, str] = {}

# approve(label, detail) -> True to run the action.
Approver = Callable[[str, str], Awaitable[bool]]


# With ALLOW_PR_CREATION on, these two run without asking, because neither can
# change a default branch: pushing one named feature branch, and opening a
# pull request. Everything else in GATED_COMMANDS still waits.
DEFAULT_BRANCHES = {"main", "master", "HEAD"}
_SAFE_PUSH_FLAGS = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--progress"}
_PLAIN_NAME = re.compile(r"[A-Za-z0-9._/-]+")
_SEPARATORS = re.compile(r"&&|\|\||[;|&\n]")


def _tokens(segment: str) -> list[str] | None:
    """Split one simple command into words; None if it uses shell expansion."""
    if "$" in segment or "`" in segment or "<(" in segment:
        return None
    try:
        return shlex.split(segment)
    except ValueError:
        return None


def _is_feature_branch_push(tokens: list[str]) -> bool:
    """True for `git [-C dir] push [-u] <remote> <branch>` to a non-default branch."""
    if not tokens or tokens[0] != "git":
        return False
    i = 1
    while i < len(tokens) and tokens[i] == "-C":
        i += 2
    if i >= len(tokens) or tokens[i] != "push":
        return False
    args = tokens[i + 1:]
    if any(a.startswith("-") and a not in _SAFE_PUSH_FLAGS for a in args):
        return False  # --force, --delete, --all, --mirror, --tags, ...
    names = [a for a in args if not a.startswith("-")]
    if len(names) != 2 or not all(_PLAIN_NAME.fullmatch(n) for n in names):
        return False  # no explicit branch, several refs, or a src:dst / +ref spec
    branch = names[1].removeprefix("refs/heads/")
    return branch not in DEFAULT_BRANCHES and not branch.startswith("refs/")


def _is_pr_creation(segment: str) -> bool:
    tokens = _tokens(segment)
    if tokens is None:
        return False
    return tokens[:3] == ["gh", "pr", "create"] or _is_feature_branch_push(tokens)


def gate(tool_name: str, tool_input: dict, allow_pr_creation: bool = False) -> tuple[str, str] | None:
    """Return (label, detail) when this tool call must wait for approval."""
    if tool_name in GATED_TOOLS:
        return GATED_TOOLS[tool_name], str(tool_input)
    if tool_name == "Bash":
        command = tool_input.get("command", "")
        # Judge each simple command on its own, so an allowed one cannot carry
        # a gated one past the check in the same line.
        for segment in _SEPARATORS.split(command):
            for label, pattern in GATED_COMMANDS:
                if pattern.search(segment):
                    if allow_pr_creation and _is_pr_creation(segment.strip()):
                        break
                    return label, command
    return None


def build_hooks(approve: Approver, allow_pr_creation: bool = False, read_only: bool = False) -> dict:
    async def pre_tool_use(hook_input, tool_use_id, context):
        if read_only:
            # Nothing is asked of the person: a write is simply refused.
            reason = readonly.deny_reason(hook_input["tool_name"], hook_input.get("tool_input") or {})
            if reason is None:
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        hit = gate(
            hook_input["tool_name"], hook_input.get("tool_input") or {}, allow_pr_creation
        )
        if hit is None:
            return {}
        approved = await approve(*hit)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow" if approved else "deny",
                "permissionDecisionReason": (
                    "Approved by the person in Discord."
                    if approved
                    else "The person did not approve this action. Do not retry it "
                    "or reach the same result another way; tell them what is "
                    "waiting and stop."
                ),
            }
        }

    # A hook that errors or times out blocks the action instead of allowing it.
    return {
        "PreToolUse": [
            HookMatcher(hooks=[pre_tool_use], timeout=APPROVAL_TIMEOUT + 60, on_failure="block")
        ]
    }
