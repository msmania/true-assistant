"""Hold remote write actions until the person approves them in Discord.

The agent may read anything. Commands that change something outside the
workspace are matched here and wait for a decision. This catches the ordinary
way of doing these things; it is not a sandbox, so a narrowly scoped GH_TOKEN
is still the hard limit on what the agent can reach.
"""

import re
from collections.abc import Awaitable, Callable

from claude_agent_sdk import HookMatcher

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


def gate(tool_name: str, tool_input: dict) -> tuple[str, str] | None:
    """Return (label, detail) when this tool call must wait for approval."""
    if tool_name in GATED_TOOLS:
        return GATED_TOOLS[tool_name], str(tool_input)
    if tool_name == "Bash":
        command = tool_input.get("command", "")
        for label, pattern in GATED_COMMANDS:
            if pattern.search(command):
                return label, command
    return None


def build_hooks(approve: Approver) -> dict:
    async def pre_tool_use(hook_input, tool_use_id, context):
        hit = gate(hook_input["tool_name"], hook_input.get("tool_input") or {})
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
