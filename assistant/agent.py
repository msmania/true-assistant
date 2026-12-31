"""Run one agent turn with the Claude Agent SDK."""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    ResultMessage,
    SystemMessage,
    query,
)

from .approvals import Approver, build_hooks
from . import drive, readonly
from .memory import INDEX_KEY, MemoryStore, build_server
from .sessions import Session

log = logging.getLogger(__name__)

CONTEXT = (Path(__file__).parent / "context.md").read_text()

# The SDK ends the turn when one message is larger than this. Its default of
# 1 MB is too small for a tool result that holds an image, which is sent as text.
MAX_MESSAGE_BYTES = 20 * 1024 * 1024


@dataclass
class Reply:
    text: str
    session_id: str | None
    cost_usd: float | None  # this reply alone
    total_usd: float | None = None  # the whole session so far
    context_tokens: int | None = None
    context_window: int | None = None
    # Set when the thread was compacted during this turn: its size in tokens
    # before and after, either of which may be unknown.
    compacted: tuple[int | None, int | None] | None = None
    is_error: bool = False

    @property
    def compaction_note(self) -> str:
        if self.compacted is None:
            return ""
        before, after = self.compacted
        if before and after:
            return f"Compacted the conversation: ctx {_short(before)} → {_short(after)}."
        if after:
            return f"Compacted the conversation: ctx is now {_short(after)}."
        was = f" (it was ctx {_short(before)})" if before else ""
        return f"Compacted the conversation{was}. Its new size shows on the next reply."

    @property
    def footer(self) -> str:
        """One small line for Discord: this reply's cost, the thread's
        total cost, and the thread's size."""
        parts = []
        if self.cost_usd is not None:
            parts.append(_money(self.cost_usd))
        if self.total_usd is not None:
            parts.append(f"total {_money(self.total_usd)}")
        if self.context_tokens:
            size = f"ctx {_short(self.context_tokens)}"
            if self.context_window:
                size += f"/{_short(self.context_window)}"
            parts.append(size)
        return "-# " + " · ".join(parts) if parts else ""


def _money(usd: float) -> str:
    return f"${usd:.2f}" if usd >= 0.995 else f"{usd * 100:.1f}¢"


def _short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.3g}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def _context_tokens(usage: dict | None) -> int | None:
    """Tokens in one API request: everything sent plus the reply it produced."""
    if not usage:
        return None
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    return sum(usage.get(k) or 0 for k in keys) or None


def _reply_cost(total: float | None, resumed: Session | None) -> float | None:
    """Cost of one reply. The SDK's total_cost_usd covers the whole session,
    including the turns before a resume, so take off what was already spent."""
    if total is None or resumed is None:
        return total
    if resumed.total_usd is None:
        return None  # earlier spending is unknown, so the difference is too
    if total < resumed.total_usd:
        return total  # the SDK did not carry the earlier total over
    return total - resumed.total_usd


class Agent:
    def __init__(self, cfg, store: MemoryStore):
        self._cfg = cfg
        self._store = store
        self._servers = {"memory": build_server(store, cfg.read_only)}
        if cfg.google_service_account:
            downloads = None if cfg.read_only else cfg.workspace / "drive"
            files = drive.Drive.from_key(cfg.google_service_account, downloads)
            self._servers["drive"] = drive.build_server(files)
        # Set by the Discord side: builds the job tools for one conversation.
        self.job_server = None
        cfg.workspace.mkdir(parents=True, exist_ok=True)

    async def _options(
        self, session_id: str | None, approve: Approver,
        channel_id: int | None = None, model: str | None = None, fork: bool = False,
    ) -> ClaudeAgentOptions:
        index = await asyncio.to_thread(self._store.read, INDEX_KEY)
        servers = dict(self._servers)
        if channel_id is not None and self.job_server:
            servers["jobs"] = self.job_server(channel_id)
        return ClaudeAgentOptions(
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": (
                    f"{CONTEXT}\n# Version\n"
                    f"You are running commit {self._cfg.version} of "
                    "https://github.com/msmania/true-assistant.\n"
                    f"\n# Current index.md\n{index or '(empty: no memory files yet)'}"
                    + (f"\n\n# Read-only mode\n{readonly.REASON}" if self._cfg.read_only else "")
                ),
            },
            mcp_servers=servers,
            # No permission prompts inside the workspace; remote writes are held
            # by the PreToolUse hook until the person approves them.
            permission_mode="bypassPermissions",
            hooks=build_hooks(approve, self._cfg.allow_pr_creation, self._cfg.read_only),
            cwd=self._cfg.workspace,
            model=model or self._cfg.model,
            resume=session_id,
            # Read-only mode continues a saved conversation in a copy, so the
            # saved transcript is left as it was.
            fork_session=fork and session_id is not None,
            max_buffer_size=MAX_MESSAGE_BYTES,
        )

    async def _run(
        self, prompt: str, session: Session | None, approve: Approver,
        channel_id: int | None = None, model: str | None = None, fork: bool = False,
    ) -> Reply:
        result: ResultMessage | None = None
        context: int | None = None
        compacted: tuple[int | None, int | None] | None = None
        options = await self._options(
            session.id if session else None, approve, channel_id, model, fork
        )
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                result = message
            elif isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                # The last main-thread request shows how large the thread is now.
                context = _context_tokens(message.usage) or context
            elif isinstance(message, SystemMessage) and message.subtype == "compact_boundary":
                meta = message.data.get("compact_metadata") or message.data.get("compactMetadata") or {}
                before = meta.get("pre_tokens") or meta.get("preTokens") or (
                    session.context_tokens if session else None
                )
                after = meta.get("post_tokens") or meta.get("postTokens")
                compacted = (before, after)
                context = after  # later requests in this turn overwrite it
        if result is None:
            raise ClaudeSDKError("the agent ended without a result")
        text = result.result or ""
        if result.is_error:
            text = text or "; ".join(result.errors or []) or result.subtype
            text = f"The run failed: {text}"
        windows = [m.get("contextWindow") or 0 for m in (result.model_usage or {}).values()]
        return Reply(
            text or "(no reply)",
            result.session_id,
            _reply_cost(result.total_cost_usd, session),
            result.total_cost_usd,
            context,
            max(windows, default=0) or None,
            compacted,
            result.is_error,
        )

    async def ask(
        self, prompt: str, session: Session | None, approve: Approver,
        channel_id: int | None = None, model: str | None = None, fork: bool = False,
    ) -> Reply:
        """Send one message. Resumes `session` when given; if that transcript
        is gone (expired or lost with the volume), starts a new session.
        `channel_id` gives the turn the job tools for that conversation."""
        try:
            return await self._run(prompt, session, approve, channel_id, model, fork)
        except ClaudeSDKError:
            if session is None:
                raise
            log.warning("could not resume %s, starting a new session", session.id)
            return await self._run(prompt, None, approve, channel_id, model)
