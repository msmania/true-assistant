"""Background jobs: recurring checks that run while the conversation stays free.

A job belongs to one conversation and is one of three kinds:

- message: the bot posts a fixed text, i.e. a reminder. No model call.
- command: the bot runs a shell command on a timer. No model call.
- prompt:  each check is a fresh, short agent session given the job's
           instructions and the previous check's report.

Any kind can run once at a given local time, or repeat at any interval, optionally from a given local start time (so
"every Monday at 9:00" is a start on a Monday and a one-week interval), until a
deadline or, if asked for, until it is stopped.

Every check is posted to the conversation. When a repeating job finishes, the
conversation's own session is resumed once with the result. Jobs are kept in a
file on the volume, so they survive a restart.
"""

import asyncio
import json
import logging
import math
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from claude_agent_sdk import create_sdk_mcp_server, tool

from .agent import _money
from .approvals import gate

log = logging.getLogger(__name__)

TICK_SECONDS = 15  # how often the scheduler looks for due jobs
COMMAND_TIMEOUT = 120  # seconds one command check may run
MAX_OUTPUT = 1500  # characters of a check's output that are kept and posted
MAX_FAILURES = 3  # consecutive failed checks before a job is stopped
DEFAULT_CHECKS = 10  # a job given no deadline gets time for about this many checks
DAY = 24 * 60  # minutes
RETRY_MINUTES = 5  # when a one-time job could not be run or posted
KINDS = {
    "message": "a reminder, no model call",
    "command": "a shell command, no model call",
    "prompt": "a model-run check",
}
DONE_MARK = "JOB_DONE"  # a prompt job ends its report with this line to finish


def next_from(start_at: str, timezone: str, every_minutes: float, after: float) -> float:
    """The first run strictly after `after`, for a job that starts at the local time
    `start_at` and repeats every `every_minutes`.

    Counted from the start, so it does not drift. Intervals of whole days are
    counted on the calendar, so daylight saving time does not move the clock time.
    """
    start, zone = datetime.fromisoformat(start_at), ZoneInfo(timezone)
    first = start.replace(tzinfo=zone).timestamp()
    if first > after:
        return first
    if every_minutes % DAY:
        step = every_minutes * 60
        return first + (math.floor((after - first) / step) + 1) * step
    days = int(every_minutes // DAY)
    n = (datetime.fromtimestamp(after, zone).date() - start.date()).days // days
    while True:
        run = (start + timedelta(days=n * days)).replace(tzinfo=zone).timestamp()
        if run > after:
            return run
        n += 1


def _interval(minutes: float) -> str:
    for size, unit in ((7 * DAY, "week"), (DAY, "day"), (60, "hour")):
        if minutes >= size and minutes % size == 0:
            n = int(minutes // size)
            return f"every {unit}" if n == 1 else f"every {n} {unit}s"
    return f"every {minutes:g} min"


@dataclass
class Job:
    id: str
    channel_id: int
    kind: str  # one of KINDS
    description: str
    body: str  # the text to post, the shell command, or the instructions for each check
    every_minutes: float  # 0: run once, at start_at
    deadline: float | None  # epoch seconds; None: runs until stopped
    done_pattern: str = ""  # command jobs: finish when the output matches
    next_run: float = 0.0
    runs: int = 0
    failures: int = 0
    last_report: str = ""
    unseen: bool = False  # last_report not yet shown to the conversation's session
    total_usd: float = 0.0  # API cost of this job's checks so far (prompt jobs)
    start_at: str = ""  # local time the schedule counts from; empty: from the last check
    timezone: str = ""  # the IANA time zone of start_at

    @property
    def once(self) -> bool:
        return not self.every_minutes

    def next_after(self, now: float) -> float:
        if self.once:  # only asked for when its one run failed
            return now + RETRY_MINUTES * 60
        if self.start_at:
            return next_from(self.start_at, self.timezone, self.every_minutes, now)
        return now + self.every_minutes * 60

    def is_last(self, now: float) -> bool:
        """Whether no further check fits before the deadline."""
        return self.deadline is not None and self.next_after(now) > self.deadline

    def schedule(self) -> str:
        if self.once:
            return f"once at {self.start_at.replace('T', ' ')} {self.timezone}"
        text = _interval(self.every_minutes)
        if self.start_at:
            text += f" from {self.start_at.replace('T', ' ')} {self.timezone}"
        return text

    def footer(self, cost_usd: float | None, ending: str = "") -> str:
        """The small line under each check: what it cost and when the next one is."""
        if self.kind != "prompt":
            parts = [f"{self.kind} job", "no API cost"]
        else:
            parts = ["prompt job"]
            if cost_usd is not None:
                parts += [_money(cost_usd), f"job total {_money(self.total_usd)}"]
        if ending:
            parts.append(ending)
        else:
            style = "t" if self.every_minutes < DAY else "f"  # with the date if on another day
            parts.append(f"next check <t:{int(self.next_after(time.time()))}:{style}>")
        return "-# " + " · ".join(parts)

    def announcement(self) -> str:
        """What is posted when the job is created: its kind and exactly what runs."""
        schedule = self.schedule()
        until = f"until <t:{int(self.deadline)}:f> at the latest" if self.deadline else "with no deadline, until stopped"
        when = f"{schedule[0].upper()}{schedule[1:]}" + ("." if self.once else f", {until}.")
        if self.once:
            when += f" That is <t:{int(self.next_run)}:f>."
        elif self.start_at:
            when += f" First check <t:{int(self.next_run)}:f>."
        lines = [
            f"**Background job `{self.id}` started: {self.description}**",
            f"Kind: **{self.kind} job** ({KINDS[self.kind]})",
            when,
            {"message": "Text:", "command": "Command:", "prompt": "Instructions:"}[self.kind],
            f"```\n{_fence(self.body[:1200])}\n```",
        ]
        if self.done_pattern:
            lines.append(f"Finishes when the output matches `{self.done_pattern}`.")
        elif self.kind == "command" and self.deadline:
            lines.append("No finish pattern: it runs until the deadline or until stopped.")
        return "\n".join(lines)


def _fence(text: str) -> str:
    return text.replace("```", "'''")


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_OUTPUT else "… (earlier output cut)\n" + text[-MAX_OUTPUT:]


class JobStore:
    def __init__(self, path: Path):
        self._path = path
        self.jobs: dict[str, Job] = {}
        if path.exists():
            self.jobs = {j["id"]: Job(**j) for j in json.loads(path.read_text())}

    def save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(j) for j in self.jobs.values()], indent=1))
        os.replace(tmp, self._path)

    def for_channel(self, channel_id: int) -> list[Job]:
        return [j for j in self.jobs.values() if j.channel_id == channel_id]


class JobError(ValueError):
    pass


# Callbacks the Discord side provides.
# (channel_id, text, stoppable): stoppable is False once the job has ended.
Post = Callable[[int, str, bool], Awaitable[None]]
# (channel_id, prompt) -> (report text, API cost of the check if known)
RunPrompt = Callable[[int, str], Awaitable[tuple[str, float | None]]]
Wake = Callable[[int, str], Awaitable[None]]  # (channel_id, prompt): resume the session


class JobManager:
    def __init__(self, cfg, post: Post, run_prompt: RunPrompt, wake: Wake):
        self._cfg = cfg
        self._store = JobStore(cfg.jobs_file)
        self._post, self._run_prompt, self._wake = post, run_prompt, wake
        self._running: set[str] = set()
        # Things the conversation's session should hear with the next message.
        self._notes: dict[int, list[str]] = {}
        self._tasks: set[asyncio.Task] = set()

    # ---- used by the tools -------------------------------------------------

    def create(self, channel_id: int, kind: str, description: str, body: str,
               every_minutes: float = 0, deadline_hours: float | None = None,
               done_pattern: str = "", start_at: str = "", timezone: str = "",
               no_deadline: bool = False) -> Job:
        cfg = self._cfg
        if kind not in KINDS:
            raise JobError(f"kind must be one of {', '.join(KINDS)}")
        if not body.strip() or not description.strip():
            raise JobError("description and body are required")
        now = time.time()
        every = float(every_minutes or 0)
        once = every == 0
        if once and not start_at:
            raise JobError("give every_minutes to repeat, or start_at and timezone to run once")
        if not once and every < cfg.job_min_interval_minutes:
            raise JobError(f"every_minutes must be at least {cfg.job_min_interval_minutes:g}")
        next_run = now
        if start_at or timezone:
            try:
                start = datetime.fromisoformat(start_at)
                if start.tzinfo:
                    raise ValueError("start_at has its own offset")
                if once:
                    next_run = start.replace(tzinfo=ZoneInfo(timezone)).timestamp()
                else:
                    # A start in the past is fine: the job joins its schedule at the next run.
                    next_run = next_from(start_at, timezone, every, now)
            except (KeyError, ValueError, OSError, OverflowError):  # KeyError: unknown zone
                raise JobError("start_at must be a local time such as '2026-12-28T09:00', and "
                               "timezone an IANA name such as 'Asia/Tokyo'") from None
            if next_run <= now:
                raise JobError(f"{start_at} {timezone} is already past; a one-time job needs a future time")
        if once:
            deadline = None
        elif no_deadline:
            if deadline_hours:
                raise JobError("give deadline_hours or no_deadline, not both")
            deadline = None
        else:
            hours = float(deadline_hours or max(cfg.job_default_deadline_hours, DEFAULT_CHECKS * every / 60))
            if hours <= 0:
                raise JobError("deadline_hours must be positive")
            deadline = next_run + hours * 3600
        if len(self._store.jobs) >= cfg.job_max_active:
            raise JobError(f"{cfg.job_max_active} jobs are already active; stop one first")
        if kind == "command":
            if gate("Bash", {"command": body}) is not None:
                raise JobError(
                    "a command job must be read-only; this command would need approval "
                    "(git push or a GitHub write). Do that in a normal turn instead."
                )
            try:
                re.compile(done_pattern)
            except re.error as e:
                raise JobError(f"done_pattern is not a valid regular expression: {e}") from None
        elif done_pattern:
            raise JobError("done_pattern is for command jobs")
        job = Job(secrets.token_hex(2), channel_id, kind, description.strip(), body.strip(),
                  every, deadline, done_pattern, next_run=next_run,
                  start_at=start_at, timezone=timezone)
        self._store.jobs[job.id] = job
        self._store.save()
        log.info("job %s created kind=%s schedule=%r channel=%s", job.id, kind, job.schedule(), channel_id)
        return job

    def list(self, channel_id: int) -> list[Job]:
        return self._store.for_channel(channel_id)

    def stop(self, job_id: str) -> Job | None:
        job = self._store.jobs.pop(job_id, None)
        if job:
            self._store.save()
            log.info("job %s stopped", job_id)
        return job

    def stop_by_person(self, channel_id: int, job_id: str) -> Job | None:
        """Stop a job from its Stop Job button, and remember to tell the session."""
        job = self._store.jobs.get(job_id)
        if job is None or job.channel_id != channel_id:
            return None
        self.stop(job_id)
        self._notes.setdefault(channel_id, []).append(
            f"The person stopped background job {job.id} ({job.description}) "
            f"with its Stop Job button, after {job.runs} check(s)."
        )
        return job

    def stop_channel(self, channel_id: int) -> int:
        """Stop every job of a conversation, e.g. when it is closed."""
        jobs = self._store.for_channel(channel_id)
        for job in jobs:
            self._store.jobs.pop(job.id, None)
        if jobs:
            self._store.save()
        return len(jobs)

    def take_unseen(self, channel_id: int) -> str:
        """What the conversation's session has not seen yet: each job's latest
        report and any job the person stopped. Goes in front of the person's
        next message."""
        jobs = [j for j in self._store.for_channel(channel_id) if j.unseen]
        notes = self._notes.pop(channel_id, [])
        if not jobs and not notes:
            return ""
        for job in jobs:
            job.unseen = False
        if jobs:
            self._store.save()
        lines = [f"- job {j.id} ({j.description}), check {j.runs}:\n{j.last_report}" for j in jobs]
        lines += [f"- {n}" for n in notes]
        return ("[Background jobs in this conversation, since your last turn. The person "
                "has seen all of this.]\n" + "\n".join(lines) + "\n\n")

    # ---- scheduler ---------------------------------------------------------

    async def run_forever(self):
        log.info("job scheduler started with %d saved job(s)", len(self._store.jobs))
        while True:
            now = time.time()
            for job in list(self._store.jobs.values()):
                if job.next_run <= now and job.id not in self._running:
                    self._running.add(job.id)
                    task = asyncio.create_task(self._check(job))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            await asyncio.sleep(TICK_SECONDS)

    async def _check(self, job: Job):
        try:
            await self._check_once(job)
        except Exception:
            log.exception("job %s check crashed", job.id)
            job.failures += 1
            if job.once and job.runs >= MAX_FAILURES:
                self.stop(job.id)
        finally:
            self._running.discard(job.id)
            if job.id in self._store.jobs:
                job.next_run = job.next_after(time.time())
                self._store.save()

    async def _check_once(self, job: Job):
        job.runs += 1
        cost: float | None = None
        if job.kind == "command":
            ok, report = await run_command(job.body, self._cfg.workspace)
            done = ok and bool(job.done_pattern) and re.search(job.done_pattern, report) is not None
        elif job.kind == "message":
            ok, report, done = True, job.body, False
        else:
            report, cost = await self._run_prompt(job.channel_id, prompt_for(job))
            job.total_usd += cost or 0
            ok = True
            done = DONE_MARK in report.splitlines()
            report = "\n".join(l for l in report.splitlines() if l.strip() != DONE_MARK).strip()
        if job.id not in self._store.jobs:
            return  # stopped while this check was running
        job.failures = 0 if ok else job.failures + 1
        job.last_report, job.unseen = _clip(report), True

        how = ""
        if done or job.once:
            how = "finished"
        elif job.failures >= MAX_FAILURES:
            how = f"stopped after {MAX_FAILURES} failed checks in a row"
        elif job.is_last(time.time()):
            how = "reached its deadline"

        head = f"**Job `{job.id}`** · check {job.runs} · {job.description}"
        if job.kind == "command":
            body = f"```\n{_fence(job.last_report) or '(no output)'}\n```"
        else:
            body = job.last_report or "(no report)"
        footer = job.footer(cost, "last check" if how else "")
        await self._post(job.channel_id, f"{head}\n{body}\n{footer}", not how)
        if how:
            await self._finish(job, how)

    async def _finish(self, job: Job, how: str):
        self._store.jobs.pop(job.id, None)
        self._store.save()
        log.info("job %s %s after %d checks", job.id, how, job.runs)
        if job.once:
            # Its one post says it all: no model turn, just tell the session later.
            self._notes.setdefault(job.channel_id, []).append(
                f"one-time job {job.id} ({job.description}) ran:\n{job.last_report}"
            )
            return
        await self._wake(
            job.channel_id,
            f"[Background job {job.id} ({job.description}) {how} after {job.runs} check(s). "
            f"Its last report, which the person has already seen, was:]\n{job.last_report}\n\n"
            "Tell the person the outcome in a sentence or two, and what, if anything, "
            "should happen next. Do not repeat the report.",
        )


async def run_command(command: str, cwd: Path) -> tuple[bool, str]:
    """Run one command check. Returns (succeeded, combined output)."""
    proc = await asyncio.create_subprocess_shell(
        command, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), COMMAND_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return False, f"(the command did not finish within {COMMAND_TIMEOUT} seconds)"
    text = out.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        return False, f"{text}\n(exit code {proc.returncode})"
    return True, text


def prompt_for(job: Job) -> str:
    return (
        f"You are running check {job.runs} of background job {job.id}: {job.description}.\n"
        "This is a separate short session, not the main conversation. Do only this check.\n\n"
        f"Instructions for each check:\n{job.body}\n\n"
        f"Report from the previous check:\n{job.last_report or '(this is the first check)'}\n\n"
        "Reply with a short report of what you found, for posting in the conversation. "
        "If the job is watching for something and that has happened, or it cannot usefully "
        f"continue, end your reply with a line containing only {DONE_MARK}. That stops the job "
        "for good, so never do it for a recurring task, even when there is nothing to report."
    )


def _text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def build_server(manager: JobManager, channel_id: int, post: Post):
    """The job tools for one conversation's turn."""

    @tool(
        "job_start",
        "Start a background job in this conversation: something that runs later or repeatedly "
        "while the conversation stays free. kind 'message' posts the body as it is, for "
        "reminders, with no model call; kind 'command' runs a read-only shell command on a "
        "timer with no model call (use it whenever a command's output answers the "
        "question, e.g. `gh run view <id> --json status,conclusion`); kind 'prompt' runs "
        "a fresh short agent session per check (use it only when a check needs judgment). "
        "To run at a clock time, give start_at and timezone: 'every Monday at 9:00' is a "
        "start_at on a Monday at 09:00 with an interval of one week. To run only once, give "
        "start_at and leave out every_minutes. "
        "Every check's result is posted to the person. The bot posts the job's kind and "
        "exact command or instructions when it starts, so do not repeat them.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(KINDS)},
                "description": {"type": "string", "description": "A few words naming the job."},
                "body": {"type": "string", "description": "The text to post, the shell command, or the instructions for each check."},
                "every_minutes": {"type": "number", "description": "Minutes between checks, as long as needed: 1440 is a day, 10080 a week. Omit to run once."},
                "start_at": {
                    "type": "string",
                    "description": "Local date and time of the first check, e.g. '2026-12-28T09:00'; later "
                    "checks are counted from it. Omit to start now.",
                },
                "timezone": {
                    "type": "string",
                    "description": "Required with start_at: its IANA time zone, e.g. 'Asia/Tokyo'.",
                },
                "deadline_hours": {
                    "type": "number",
                    "description": "Stop this many hours after the first check. Omit for a default that "
                    f"leaves time for about {DEFAULT_CHECKS} checks.",
                },
                "no_deadline": {
                    "type": "boolean",
                    "description": "Run until stopped. Only when the person asked for that.",
                },
                "done_pattern": {
                    "type": "string",
                    "description": "Command jobs: a regular expression; the job finishes when a "
                    "check's output matches it, e.g. '\"status\": ?\"completed\"'.",
                },
            },
            "required": ["kind", "description", "body"],
        },
    )
    async def job_start(args):
        try:
            job = manager.create(
                channel_id, args["kind"], args["description"], args["body"],
                args.get("every_minutes") or 0, args.get("deadline_hours"), args.get("done_pattern") or "",
                args.get("start_at") or "", args.get("timezone") or "", bool(args.get("no_deadline")),
            )
        except JobError as e:
            return _text(str(e), True)
        await post(channel_id, job.announcement(), True)
        first = "at its start time" if job.start_at else f"within {TICK_SECONDS} seconds"
        return _text(
            f"Started {job.kind} job {job.id}, {job.schedule()}. The person has been shown "
            f"its kind and exact content. The first check runs {first}."
        )

    @tool("job_list", "List this conversation's background jobs.", {})
    async def job_list(args):
        jobs = manager.list(channel_id)
        rows = [
            f"- {j.id} [{j.kind}] {j.description}: {j.schedule()}, {j.runs} check(s) so far, "
            + (f"{max(0, (j.deadline - time.time()) / 3600):.1f} h left" if j.deadline else "not run yet" if j.once else "until stopped")
            for j in jobs
        ]
        return _text("\n".join(rows) or "(no background jobs in this conversation)")

    @tool("job_stop", "Stop one background job by its id.", {"job_id": str})
    async def job_stop(args):
        if not any(j.id == args["job_id"] for j in manager.list(channel_id)):
            return _text(f"no job {args['job_id']} in this conversation", True)
        job = manager.stop(args["job_id"])
        return _text(f"stopped job {job.id} after {job.runs} check(s)")

    return create_sdk_mcp_server("jobs", tools=[job_start, job_list, job_stop])
