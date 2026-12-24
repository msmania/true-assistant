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
from .memory import MemoryStore
from .sessions import SessionMap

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
        log.info("logged in as %s", self.user)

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
                    reply = await self._agent.ask(prompt, self._sessions.get(channel.id))
            except Exception as e:
                log.exception("agent run failed")
                await channel.send(f"Something went wrong: `{type(e).__name__}: {e}`"[:DISCORD_LIMIT])
                return
            if reply.session_id:
                self._sessions.set(channel.id, reply.session_id)
            log.info("channel=%s session=%s cost=$%s", channel.id, reply.session_id, reply.cost_usd)
            for chunk in split_message(reply.text):
                await channel.send(chunk)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    Bot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
