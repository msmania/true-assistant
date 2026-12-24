"""Run one agent turn with the Claude Agent SDK."""

import asyncio
import logging
from dataclasses import dataclass

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKError, ResultMessage, query

from .memory import INDEX_KEY, MemoryStore, build_server

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
You are a personal assistant for one person, reached through Discord. Replies
are shown in Discord, so keep them concise and use plain markdown (no tables).

Your working directory is a persistent workspace: clone repositories and keep
files there. `git` and `gh` are installed; `gh` is authenticated when GH_TOKEN
is set.

# Memory
You have long-term memory shared by every conversation, reached with the
mcp__memory__ tools. It holds markdown files such as `profile.md`,
`topics/<subject>.md` and `projects/<name>.md`.
- `index.md` lists every memory file with a one-line description. Its current
  content is below. Read a file before answering when its description suggests
  it holds something the reply needs.
- Save only what will still matter in a different conversation weeks from now:
  facts about the person, their preferences, decisions, and the state of
  ongoing projects. Do not save a summary of the conversation.
- memory_write replaces the whole file, so read it first and send the complete
  new content. Update `index.md` whenever you add or remove a file.

# Current index.md
"""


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

    async def _options(self, session_id: str | None) -> ClaudeAgentOptions:
        index = await asyncio.to_thread(self._store.read, INDEX_KEY)
        return ClaudeAgentOptions(
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": INSTRUCTIONS + (index or "(empty: no memory files yet)"),
            },
            mcp_servers={"memory": self._memory_server},
            # v1 has no approval step: the agent may run any tool in its workspace.
            permission_mode="bypassPermissions",
            cwd=self._cfg.workspace,
            model=self._cfg.model,
            resume=session_id,
        )

    async def _run(self, prompt: str, session_id: str | None) -> Reply:
        result: ResultMessage | None = None
        async for message in query(prompt=prompt, options=await self._options(session_id)):
            if isinstance(message, ResultMessage):
                result = message
        if result is None:
            raise ClaudeSDKError("the agent ended without a result")
        text = result.result or ""
        if result.is_error:
            text = text or "; ".join(result.errors or []) or result.subtype
            text = f"The run failed: {text}"
        return Reply(text or "(no reply)", result.session_id, result.total_cost_usd)

    async def ask(self, prompt: str, session_id: str | None) -> Reply:
        """Send one message. Resumes `session_id` when given; if that transcript
        is gone (expired or lost with the volume), starts a new session."""
        try:
            return await self._run(prompt, session_id)
        except ClaudeSDKError:
            if session_id is None:
                raise
            log.warning("could not resume %s, starting a new session", session_id)
            return await self._run(prompt, None)
