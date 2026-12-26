"""Background jobs: recurring checks that run while the conversation stays free.

A job belongs to one conversation and is one of two kinds:

- command: the bot runs a shell command on a timer. No model call.
- prompt:  each check is a fresh, short agent session given the job's
           instructions and the previous check's report.

Either kind runs every N minutes until a deadline, or daily at a clock time in a
time zone until it is stopped.

Every check is posted to the conversation. When a job finishes, the
conversation's own session is resumed once with the result. Jobs are kept in a
file on the volume, so they survive a restart.
"""

import asyncio
import json
import logging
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
DONE_MARK = "JOB_DONE"  # a prompt job ends its report with this line to finish


def next_daily(at: str, timezone: str, after: float) -> float:
    """The first time strictly after `after` when the clock in `timezone` shows `at`.

    Worked out from the calendar each time, so it neither drifts nor moves by an
    hour when daylight saving time starts or ends.
    """
    zone = ZoneInfo(timezone)
    hour, minute = map(int, at.split(":"))
    day = datetime.fromtimestamp(after, zone).date()
    while True:
        run = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp()
        if run > after:
            return run
        day += timedelta(days=1)


@dataclass
class Job:
    id: str
    channel_id: int
    kind: str  # "command" or "prompt"
    description: str
    body: str  # the shell command, or the instructions for each check
    every_minutes: float  # 0 for a daily job
    deadline: float  # epoch seconds; unused (0) for a daily job
    done_pattern: str = ""  # command jobs: finish when the output matches
    next_run: float = 0.0
    runs: int = 0
    failures: int = 0
    last_report: str = ""
    unseen: bool = False  # last_report not yet shown to the conversation's session
    total_usd: float = 0.0  # API cost of this job's checks so far (prompt jobs)
    daily_at: str = ""  # "HH:MM" for a daily job, otherwise empty
    timezone: str = ""  # daily jobs: the IANA time zone of daily_at

    def next_after(self, now: float) -> float:
        if self.daily_at:
            return next_daily(self.daily_at, self.timezone, now)
        return now + self.every_minutes * 60

    def schedule(self) -> str:
        if self.daily_at:
            return f"daily at {self.daily_at} {self.timezone}"
        return f"every {self.every_minutes:g} min"

    def footer(self, cost_usd: float | None, ending: str = "") -> str:
        """The small line under each check: what it cost and when the next one is."""
        if self.kind == "command":
            parts = ["command job", "no API cost"]
        else:
            parts = ["prompt job"]
            if cost_usd is not None:
                parts += [_money(cost_usd), f"job total {_money(self.total_usd)}"]
        if ending:
            parts.append(ending)
        else:
            style = "f" if self.daily_at else "t"  # a daily job's next check is on another day
            parts.append(f"next check <t:{int(self.next_after(time.time()))}:{style}>")
        return "-# " + " · ".join(parts)

    def announcement(self) -> str:
        """What is posted when the job is created: its kind and exactly what runs."""
        if self.daily_at:
            when = f"Daily at {self.daily_at} ({self.timezone}) until stopped. First check <t:{int(self.next_run)}:f>."
        else:
            when = f"Every {self.every_minutes:g} min, until <t:{int(self.deadline)}:f> at the latest."
        lines = [
            f"**Background job `{self.id}` started: {self.description}**",
            f"Kind: **{self.kind} job** "
            + ("(a shell command, no model call)" if self.kind == "command" else "(a model-run check)"),
            when,
            f"{'Command' if self.kind == 'command' else 'Instructions'}:",
            f"```\n{_fence(self.body[:1200])}\n```",
        ]
        if self.done_pattern:
            lines.append(f"Finishes when the output matches `{self.done_pattern}`.")
        elif self.kind == "command" and not self.daily_at:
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
               done_pattern: str = "", daily_at: str = "", timezone: str = "") -> Job:
        cfg = self._cfg
        if kind not in ("command", "prompt"):
            raise JobError("kind must be 'command' or 'prompt'")
        if not body.strip() or not description.strip():
            raise JobError("description and body are required")
        now = time.time()
        every = float(every_minutes or 0)
        if daily_at:
            if every or deadline_hours or done_pattern:
                raise JobError("a daily job runs until stopped: it takes no every_minutes, "
                               "deadline_hours or done_pattern")
            if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", daily_at):
                raise JobError("daily_at must be a 24-hour time such as '20:00'")
            try:
                next_run, deadline = next_daily(daily_at, timezone, now), 0.0
            except (KeyError, ValueError, OSError):  # what ZoneInfo raises for a bad name
                raise JobError("timezone must be an IANA name such as 'Asia/Tokyo'") from None
        else:
            if timezone:
                raise JobError("timezone is only for daily_at")
            if every < cfg.job_min_interval_minutes:
                raise JobError(f"every_minutes must be at least {cfg.job_min_interval_minutes:g}")
            hours = float(deadline_hours or cfg.job_default_deadline_hours)
            if not 0 < hours <= cfg.job_max_deadline_hours:
                raise JobError(f"deadline_hours must be at most {cfg.job_max_deadline_hours:g}")
            next_run, deadline = now, now + hours * 3600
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
            raise JobError(f"done_pattern is for command jobs; a prompt job ends with {DONE_MARK}")
        job = Job(secrets.token_hex(2), channel_id, kind, description.strip(), body.strip(),
                  every, deadline, done_pattern, next_run=next_run,
                  daily_at=daily_at, timezone=timezone)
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
        else:
            report, cost = await self._run_prompt(job.channel_id, prompt_for(job))
            job.total_usd += cost or 0
            ok = True
            done = not job.daily_at and DONE_MARK in report.splitlines()
            report = "\n".join(l for l in report.splitlines() if l.strip() != DONE_MARK).strip()
        if job.id not in self._store.jobs:
            return  # stopped while this check was running
        job.failures = 0 if ok else job.failures + 1
        job.last_report, job.unseen = _clip(report), True

        how = ""
        if done:
            how = "finished"
        elif job.failures >= MAX_FAILURES:
            how = f"stopped after {MAX_FAILURES} failed checks in a row"
        elif not job.daily_at and time.time() >= job.deadline:
            how = "stopped at its deadline without finishing"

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
    if job.daily_at:
        ending = "This job runs every day until the person stops it."
    else:
        ending = (
            "If the job's goal has been reached, or it cannot usefully continue, end your "
            f"reply with a line containing only {DONE_MARK}."
        )
    return (
        f"You are running check {job.runs} of background job {job.id}: {job.description}.\n"
        "This is a separate short session, not the main conversation. Do only this check.\n\n"
        f"Instructions for each check:\n{job.body}\n\n"
        f"Report from the previous check:\n{job.last_report or '(this is the first check)'}\n\n"
        "Reply with a short report of what you found, for posting in the conversation. "
        + ending
    )


def _text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def build_server(manager: JobManager, channel_id: int, post: Post):
    """The job tools for one conversation's turn."""

    @tool(
        "job_start",
        "Start a background job in this conversation: a recurring check that runs while "
        "the conversation stays free. kind 'command' runs a read-only shell command on a "
        "timer with no model call (use it whenever a command's output answers the "
        "question, e.g. `gh run view <id> --json status,conclusion`); kind 'prompt' runs "
        "a fresh short agent session per check (use it only when a check needs judgment). "
        "Give either every_minutes, for something to watch until it finishes, or daily_at "
        "with timezone, for a daily task that runs until stopped. "
        "Every check's result is posted to the person. The bot posts the job's kind and "
        "exact command or instructions when it starts, so do not repeat them.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["command", "prompt"]},
                "description": {"type": "string", "description": "A few words naming the job."},
                "body": {"type": "string", "description": "The shell command, or the instructions for each check."},
                "every_minutes": {"type": "number", "description": "Minutes between checks."},
                "daily_at": {
                    "type": "string",
                    "description": "Instead of every_minutes: run once a day at this 24-hour time, e.g. '20:00'.",
                },
                "timezone": {
                    "type": "string",
                    "description": "Required with daily_at: its IANA time zone, e.g. 'Asia/Tokyo'.",
                },
                "deadline_hours": {"type": "number", "description": "Stop after this many hours if not finished."},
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
                args.get("daily_at") or "", args.get("timezone") or "",
            )
        except JobError as e:
            return _text(str(e), True)
        await post(channel_id, job.announcement(), True)
        first = "at that time" if job.daily_at else f"within {TICK_SECONDS} seconds"
        return _text(
            f"Started {job.kind} job {job.id}, {job.schedule()}. The person has been shown "
            f"its kind and exact content. The first check runs {first}."
        )

    @tool("job_list", "List this conversation's background jobs.", {})
    async def job_list(args):
        jobs = manager.list(channel_id)
        rows = [
            f"- {j.id} [{j.kind}] {j.description}: {j.schedule()}, {j.runs} check(s) so far, "
            + (f"{max(0, (j.deadline - time.time()) / 3600):.1f} h left" if not j.daily_at else "until stopped")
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
