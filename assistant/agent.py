"""Run one agent turn with the Claude Agent SDK."""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKError, ResultMessage, query

from .approvals import Approver, build_hooks
from .memory import INDEX_KEY, MemoryStore, build_server

log = logging.getLogger(__name__)

CONTEXT = (Path(__file__).parent / "context.md").read_text()


@dataclass
class Reply:
    text: str
    session_id: str | None
    cost_usd: float | None


class Agent:
    def __init__(self, cfg, store: MemoryStore):
        self._cfg = cfg
        self._store = store
        self._memory_server = build_server(store)
        cfg.workspace.mkdir(parents=True, exist_ok=True)

    async def _options(self, session_id: str | None, approve: Approver) -> ClaudeAgentOptions:
        index = await asyncio.to_thread(self._store.read, INDEX_KEY)
        return ClaudeAgentOptions(
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": (
                    f"{CONTEXT}\n# Version\n"
                    f"You are running commit {self._cfg.version} of "
                    "https://github.com/msmania/true-assistant.\n"
                    f"\n# Current index.md\n{index or '(empty: no memory files yet)'}"
                ),
            },
            mcp_servers={"memory": self._memory_server},
            # No permission prompts inside the workspace; remote writes are held
            # by the PreToolUse hook until the person approves them.
            permission_mode="bypassPermissions",
            hooks=build_hooks(approve),
            cwd=self._cfg.workspace,
            model=self._cfg.model,
            resume=session_id,
        )

    async def _run(self, prompt: str, session_id: str | None, approve: Approver) -> Reply:
        result: ResultMessage | None = None
        async for message in query(prompt=prompt, options=await self._options(session_id, approve)):
            if isinstance(message, ResultMessage):
                result = message
        if result is None:
            raise ClaudeSDKError("the agent ended without a result")
        text = result.result or ""
        if result.is_error:
            text = text or "; ".join(result.errors or []) or result.subtype
            text = f"The run failed: {text}"
        return Reply(text or "(no reply)", result.session_id, result.total_cost_usd)

    async def ask(self, prompt: str, session_id: str | None, approve: Approver) -> Reply:
        """Send one message. Resumes `session_id` when given; if that transcript
        is gone (expired or lost with the volume), starts a new session."""
        try:
            return await self._run(prompt, session_id, approve)
        except ClaudeSDKError:
            if session_id is None:
                raise
            log.warning("could not resume %s, starting a new session", session_id)
            return await self._run(prompt, None, approve)
