"""Discord front end.

- A DM with the bot is one long conversation. `!new` starts a fresh one;
  `!compact` (or `/compact`) replaces its history with a summary; `!delete`
  (or the Close Thread button) deletes its saved transcript.
- In a server, mentioning the bot opens a thread; every message from an
  allowed user in that thread continues the same conversation.
"""

import asyncio
import logging
import re
from collections import defaultdict

import discord

from . import config, jobs
from .agent import Agent
from .approvals import APPROVAL_TIMEOUT
from .memory import MemoryStore
from .sessions import Session, SessionMap, delete_session_data

log = logging.getLogger(__name__)
DISCORD_LIMIT = 2000
COMPACT = "/compact"  # the SDK's own command: replace the history with a summary
# Offer the Compact button once a thread is at least this many tokens.
COMPACT_BUTTON_TOKENS = 50_000
READ_ONLY_NOTE = "This bot is in read-only mode, so that is switched off."


FENCE = re.compile(r"^ {0,3}(```[\w+#.-]{0,20})[^`\n]*$", re.MULTILINE)
CLOSE = "\n```"


def _open_fence(text: str) -> re.Match | None:
    """The line that starts a code block still open at the end of text."""
    fence = None
    for m in FENCE.finditer(text):
        if fence is None:
            fence = m
        elif m[1] == "```":
            fence = None
    return fence


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split text into chunks Discord accepts, preferring line breaks.

    A code block moves to the next chunk whole when it fits there. Otherwise it
    is closed and reopened, since Discord shows half a block as plain text.
    """
    chunks = []
    while len(text) > limit:
        start = FENCE.match(text)
        floor = start.end() + 1 if start else 0  # past a reopened fence, so every pass moves on
        for room in (limit, limit - len(CLOSE)):
            cut = text.rfind("\n", floor, room)
            if cut <= 0:
                cut = room
            fence = _open_fence(text[:cut])
            if not fence:
                break
        if fence and fence.start() > 0:
            end = text.find(CLOSE, fence.end())
            fits = end != -1 and end + len(CLOSE) - fence.start() <= limit
            if fits or cut <= fence.end():
                cut, fence = fence.start(), None
        if fence:
            chunks.append(text[:cut] + CLOSE)
            text = f"{fence[1]}\n{text[cut:].removeprefix(chr(10))}"
        else:
            chunks.append(text[:cut].rstrip("\n"))
            text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return [c for c in chunks if c.strip()]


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


class ReplyView(discord.ui.View):
    """The buttons under a reply. They have no timeout and fixed ids, so
    buttons on old messages keep working after the bot restarts."""

    def __init__(self, bot: "Bot", offer_compact: bool = True):
        super().__init__(timeout=None)
        self._bot = bot
        if not offer_compact:
            self.remove_item(self.compact)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id in self._bot.allowed_user_ids

    @discord.ui.button(label="Compact", style=discord.ButtonStyle.secondary, custom_id="compact")
    async def compact(self, interaction: discord.Interaction, button: discord.ui.Button):
        # One use per button; Close Thread stays.
        await interaction.response.edit_message(view=ReplyView(self._bot, offer_compact=False))
        await self._bot.turn(interaction.channel, COMPACT)

    @discord.ui.button(label="Close Thread", style=discord.ButtonStyle.secondary, custom_id="close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Close this conversation and permanently delete its saved transcript? "
            "Discord messages, workspace files and long-term memory are kept.",
            view=ConfirmCloseView(self._bot),
            ephemeral=True,
        )


class JobView(ReplyView):
    """The buttons under a background job's post: Close Thread, and Stop Job
    while the job is running. The job is read from the post itself, so the
    button keeps working after the bot restarts."""

    JOB_ID = re.compile(r"[Jj]ob `([0-9a-f]+)`")

    def __init__(self, bot: "Bot", stoppable: bool = True):
        super().__init__(bot, offer_compact=False)
        if not stoppable:
            self.remove_item(self.stop_job)

    @discord.ui.button(label="Stop Job", style=discord.ButtonStyle.danger, custom_id="stop_job")
    async def stop_job(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._bot.read_only:
            await interaction.response.send_message(READ_ONLY_NOTE, ephemeral=True)
            return
        found = self.JOB_ID.search(interaction.message.content or "")
        job = found and self._bot.stop_job(interaction.channel.id, found.group(1))
        # Either way this post's button is spent; Close Thread stays.
        await interaction.response.edit_message(view=JobView(self._bot, stoppable=False))
        if job:
            note = f"Stopped job `{job.id}` ({job.description}) after {job.runs} check(s)."
        else:
            note = "That job is not running any more."
        await interaction.followup.send(note)


class ConfirmCloseView(discord.ui.View):
    """Asks before deleting. Only the person who pressed Close Thread sees it."""

    def __init__(self, bot: "Bot"):
        super().__init__(timeout=APPROVAL_TIMEOUT)
        self._bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id in self._bot.allowed_user_ids

    @discord.ui.button(label="Delete and close", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            content="Closing, once any reply in progress has finished.", view=None
        )
        await self._bot.close_conversation(interaction.channel)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Not closed.", view=None)


class Bot(discord.Client):
    def __init__(self, cfg: config.Config):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self._cfg = cfg
        self._agent = Agent(cfg, MemoryStore.from_config(cfg))
        self._sessions = SessionMap(cfg.sessions_file, cfg.read_only)
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._jobs = jobs.JobManager(cfg, self._post_to, self._job_check, self._job_wake)
        if not cfg.read_only:  # read-only mode offers no job tools
            self._agent.job_server = lambda channel_id: jobs.build_server(
                self._jobs, channel_id, self._post_to
            )

    @property
    def read_only(self) -> bool:
        return self._cfg.read_only

    @property
    def allowed_user_ids(self):
        return self._cfg.allowed_user_ids

    async def setup_hook(self):
        self.add_view(ReplyView(self))
        self.add_view(JobView(self))
        if not self.read_only:  # saved jobs stay as they are, and do not run
            self._job_task = asyncio.create_task(self._run_jobs())

    async def _run_jobs(self):
        await self.wait_until_ready()
        await self._jobs.run_forever()

    # ---- what background jobs need from Discord ----------------------------

    async def _channel(self, channel_id: int):
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

    async def _post_to(self, channel_id: int, text: str, stoppable: bool = True):
        """Post a background job's message, with its buttons under it."""
        channel = await self._channel(channel_id)
        chunks = split_message(text)
        for i, chunk in enumerate(chunks):
            if i == len(chunks) - 1:
                await channel.send(chunk, view=JobView(self, stoppable))
            else:
                await channel.send(chunk)

    def stop_job(self, channel_id: int, job_id: str):
        return self._jobs.stop_by_person(channel_id, job_id)

    async def _job_check(self, channel_id: int, prompt: str) -> tuple[str, float | None]:
        """One check of a prompt job: a fresh session, outside the conversation's lock."""
        channel = await self._channel(channel_id)
        reply = await self._agent.ask(
            prompt, None, self._approver(channel), model=self._cfg.job_model
        )
        return reply.text, reply.total_usd  # a fresh session: its total is this check's cost

    async def _job_wake(self, channel_id: int, prompt: str):
        await self.turn(await self._channel(channel_id), prompt)

    async def on_ready(self):
        log.info("logged in as %s, version %s", self.user, self._cfg.version)
        if self.read_only:
            log.warning(
                "READ-ONLY MODE: model=%s; memory, files, GitHub, jobs and saved "
                "conversations will not be changed", self._cfg.model or "default",
            )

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
        if prompt == "!delete":
            await self.close_conversation(channel)
            return
        if prompt == "!compact":
            prompt = COMPACT
        elif prompt and not self.read_only:
            # Let the session see what its background jobs reported meanwhile.
            prompt = self._jobs.take_unseen(channel.id) + prompt
        if prompt:
            await self.turn(channel, prompt)

    async def close_conversation(self, channel):
        """Delete this conversation's session data and archive its thread."""
        if self.read_only:
            await channel.send(READ_ONLY_NOTE)
            return
        async with self._locks[channel.id]:  # a running turn still writes to the session
            stopped = self._jobs.stop_channel(channel.id)
            if stopped:
                await channel.send(f"Stopped {stopped} background job(s) of this conversation.")
            session = self._sessions.get(channel.id)
            if session is None:
                note = "There was no saved conversation to delete."
            else:
                try:
                    await asyncio.to_thread(delete_session_data, session.id)
                except (OSError, ValueError) as e:
                    # Keep the map entry, so that closing can be tried again.
                    log.exception("could not delete session %s", session.id)
                    await channel.send(f"Could not delete the transcript: `{type(e).__name__}: {e}`"[:DISCORD_LIMIT])
                    return
                self._sessions.clear(channel.id)
                log.info("channel=%s session=%s deleted", channel.id, session.id)
                note = "Closed, and deleted the saved transcript."
            await channel.send(f"{note} A new message here starts a fresh conversation.")
            if isinstance(channel, discord.Thread):
                try:
                    await channel.edit(archived=True)
                except discord.HTTPException:
                    log.warning("could not archive thread %s", channel.id, exc_info=True)

    async def turn(self, channel, prompt: str):
        """Run one agent turn for this conversation and post the reply."""
        async with self._locks[channel.id]:  # one turn at a time per conversation
            session = self._sessions.get(channel.id)
            if prompt == COMPACT and session is None:
                await channel.send("There is no conversation here to compact yet.")
                return
            try:
                async with channel.typing():
                    reply = await self._agent.ask(
                        prompt, session, self._approver(channel), channel_id=channel.id,
                        fork=self._sessions.must_fork(session),
                    )
            except Exception as e:
                log.exception("agent run failed")
                await channel.send(f"Something went wrong: `{type(e).__name__}: {e}`"[:DISCORD_LIMIT])
                return
            if prompt == COMPACT and reply.compacted is None and not reply.is_error:
                # The SDK sent no compaction event; report what is known.
                reply.compacted = (session.context_tokens, None)
            if reply.session_id:
                size = reply.context_tokens
                if size is None and not reply.compacted and session:
                    size = session.context_tokens
                self._sessions.set(channel.id, Session(reply.session_id, reply.total_usd, size))
            log.info(
                "channel=%s session=%s cost=$%s total=$%s context=%s compacted=%s",
                channel.id, reply.session_id, reply.cost_usd, reply.total_usd,
                reply.context_tokens, reply.compacted,
            )
            text = reply.text
            if reply.compacted:
                # /compact itself has no reply text; a turn that compacted on
                # its own gets the note after its answer.
                text = reply.compaction_note if prompt == COMPACT else f"{text}\n\n{reply.compaction_note}"
            chunks = split_message(text)
            footer = reply.footer
            if self.read_only:  # make a test reply impossible to mistake for a real one
                mark = f"read-only · {self._cfg.model or 'default model'}"
                footer = f"{footer} · {mark}" if footer else f"-# {mark}"
            if footer:
                if len(chunks[-1]) + len(footer) + 1 <= DISCORD_LIMIT:
                    chunks[-1] += "\n" + footer
                else:
                    chunks.append(footer)
            offer_compact = (reply.context_tokens or 0) >= COMPACT_BUTTON_TOKENS
            for i, chunk in enumerate(chunks):
                if i == len(chunks) - 1:
                    await channel.send(chunk, view=ReplyView(self, offer_compact))
                else:
                    await channel.send(chunk)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    Bot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
