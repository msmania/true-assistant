"""Discord front end.

- A DM with the bot is one long conversation. `!new` starts a fresh one.
- In a server, mentioning the bot opens a thread; every message from an
  allowed user in that thread continues the same conversation.
"""

import asyncio
import logging
from collections import defaultdict

import discord

from . import config
from .agent import Agent
from .approvals import APPROVAL_TIMEOUT
from .memory import MemoryStore
from .sessions import Session, SessionMap

log = logging.getLogger(__name__)
DISCORD_LIMIT = 2000


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split text into chunks Discord accepts, preferring line breaks."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


class ApprovalView(discord.ui.View):
    """Approve / Deny buttons that only an allowed user can press."""

    def __init__(self, allowed_user_ids):
        super().__init__(timeout=APPROVAL_TIMEOUT)
        self._allowed = allowed_user_ids
        self.approved: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id in self._allowed

    async def _decide(self, interaction: discord.Interaction, approved: bool):
        self.approved = approved
        verdict = "Approved" if approved else "Denied"
        await interaction.response.edit_message(
            content=f"{interaction.message.content}\n**{verdict}**", view=None
        )
        self.stop()

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, True)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger)
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, False)


class Bot(discord.Client):
    def __init__(self, cfg: config.Config):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self._cfg = cfg
        self._agent = Agent(cfg, MemoryStore.from_config(cfg))
        self._sessions = SessionMap(cfg.sessions_file)
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def on_ready(self):
        log.info("logged in as %s, version %s", self.user, self._cfg.version)

    async def _target(self, message: discord.Message):
        """Return the channel to answer in, or None to ignore the message."""
        channel = message.channel
        if isinstance(channel, discord.DMChannel):
            return channel
        if isinstance(channel, discord.Thread):
            return channel if channel.owner_id == self.user.id else None
        if self.user in message.mentions:
            name = message.clean_content.replace(f"@{self.user.display_name}", "").strip()
            return await message.create_thread(name=name[:80] or "Conversation")
        return None

    def _approver(self, channel):
        async def approve(label: str, detail: str) -> bool:
            view = ApprovalView(self._cfg.allowed_user_ids)
            shown = detail if len(detail) <= 1500 else detail[:1500] + "\n… (truncated)"
            shown = shown.replace("```", "'''")
            message = await channel.send(
                f"**Approval needed: {label}**\n```\n{shown}\n```", view=view
            )
            await view.wait()
            if view.approved is None:
                await message.edit(content=f"{message.content}\n**Timed out, not run**", view=None)
            log.info("approval label=%r approved=%s", label, view.approved)
            return bool(view.approved)

        return approve

    async def on_message(self, message: discord.Message):
        if message.author.bot or message.author.id not in self._cfg.allowed_user_ids:
            return
        channel = await self._target(message)
        if channel is None:
            return
        prompt = message.content.replace(self.user.mention, "").strip()
        for a in message.attachments:
            prompt += f"\n[attachment: {a.filename} {a.url}]"
        if prompt == "!new":
            self._sessions.clear(channel.id)
            await channel.send("Started a new conversation.")
            return
        if not prompt:
            return

        async with self._locks[channel.id]:  # one turn at a time per conversation
            try:
                async with channel.typing():
                    reply = await self._agent.ask(
                        prompt, self._sessions.get(channel.id), self._approver(channel)
                    )
            except Exception as e:
                log.exception("agent run failed")
                await channel.send(f"Something went wrong: `{type(e).__name__}: {e}`"[:DISCORD_LIMIT])
                return
            if reply.session_id:
                self._sessions.set(channel.id, Session(reply.session_id, reply.total_usd))
            log.info(
                "channel=%s session=%s cost=$%s total=$%s context=%s",
                channel.id, reply.session_id, reply.cost_usd, reply.total_usd, reply.context_tokens,
            )
            chunks = split_message(reply.text)
            if reply.footer:
                if len(chunks[-1]) + len(reply.footer) + 1 <= DISCORD_LIMIT:
                    chunks[-1] += "\n" + reply.footer
                else:
                    chunks.append(reply.footer)
            for chunk in chunks:
                await channel.send(chunk)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    Bot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
