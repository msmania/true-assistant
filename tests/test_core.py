import asyncio

import pytest
from botocore.exceptions import ClientError

from assistant.bot import split_message
from assistant.memory import MemoryStore, build_server
from assistant.sessions import Session, SessionMap


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        import io
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        objects = self.objects

        class P:
            def paginate(self, Bucket):
                yield {"Contents": [{"Key": k} for k in objects]}

        return P()


def test_store_roundtrip():
    s = MemoryStore(FakeS3(), "b")
    assert s.read("index.md") is None
    s.write("topics/food.md", "tea — 日本語")
    s.write("index.md", "x")
    assert s.read("topics/food.md") == "tea — 日本語"
    assert s.list() == ["index.md", "topics/food.md"]
    s.delete("topics/food.md")
    assert s.list() == ["index.md"]


@pytest.mark.parametrize("key", ["../x.md", "/a.md", "a.txt", "a//b.md", "a b.md", ""])
def test_store_rejects_bad_keys(key):
    with pytest.raises(ValueError):
        MemoryStore(FakeS3(), "b").write(key, "x")


def test_tools():
    store = MemoryStore(FakeS3(), "b")
    server = build_server(store)
    assert server["type"] == "sdk"
    from assistant import memory
    # call handlers through the store-facing tool objects
    tools = {}
    orig = memory.create_sdk_mcp_server
    memory.create_sdk_mcp_server = lambda name, tools=None: tools
    try:
        tools = {t.name: t.handler for t in build_server(store)}
    finally:
        memory.create_sdk_mcp_server = orig
    run = asyncio.run
    assert "empty" in run(tools["memory_list"]({}))["content"][0]["text"]
    assert not run(tools["memory_write"]({"path": "a.md", "content": "hi"}))["is_error"]
    assert run(tools["memory_read"]({"path": "a.md"}))["content"][0]["text"] == "hi"
    assert run(tools["memory_read"]({"path": "b.md"}))["is_error"]
    assert run(tools["memory_write"]({"path": "../a.md", "content": "x"}))["is_error"]
    assert not run(tools["memory_append"]({"path": "a.md", "content": "more"}))["is_error"]
    assert not run(tools["memory_append"]({"path": "new.md", "content": "first"}))["is_error"]
    assert store.read("a.md") == "hi\nmore" and store.read("new.md") == "first"
    store.delete("new.md")
    assert not run(tools["memory_delete"]({"path": "a.md"}))["is_error"]
    assert store.list() == []


def test_session_map(tmp_path):
    p = tmp_path / "sessions.json"
    m = SessionMap(p)
    assert m.get(1) is None
    m.set(1, Session("abc", 0.5))
    assert SessionMap(p).get(1) == Session("abc", 0.5)
    m.clear(1)
    assert SessionMap(p).get(1) is None
    p.write_text('{"1": "old"}')  # the format before costs were recorded
    assert SessionMap(p).get(1) == Session("old", None)


def test_close_waits_for_the_turn_and_deletes_only_its_session(tmp_path, monkeypatch):
    from collections import defaultdict
    from assistant.bot import Bot
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    mine, other = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    project = tmp_path / "projects" / "-data-workspace"

    def files(sid):
        return [project / f"{sid}.jsonl", project / sid / "subagents", tmp_path / "session-env" / sid]

    for sid in (mine, other):
        transcript, *dirs = files(sid)
        for d in dirs:
            d.mkdir(parents=True)
        transcript.write_text("{}\n")

    class Channel:
        id = 1
        sent = []

        async def send(self, text):
            self.sent.append(text)

    bot = Bot.__new__(Bot)  # no Discord connection
    bot._sessions = SessionMap(tmp_path / "sessions.json")
    bot._sessions.set(2, Session(other))
    bot._locks = defaultdict(asyncio.Lock)
    bot._jobs = make_jobs(tmp_path)[0]
    bot._cfg = type("Cfg", (), {"read_only": False})()

    async def scenario():
        async with bot._locks[1]:  # a first turn, which saves its session at the end
            closing = asyncio.create_task(bot.close_conversation(Channel()))
            await asyncio.sleep(0.05)
            assert not closing.done() and files(mine)[0].exists()
            bot._sessions.set(1, Session(mine))
        await closing

    asyncio.run(scenario())
    assert bot._sessions.get(1) is None and bot._sessions.get(2) == Session(other)
    assert not any(f.exists() for f in files(mine))
    assert all(f.exists() for f in files(other))

    # An id that is not a UUID must never reach the recursive delete.
    bot._sessions.set(1, Session(".."))
    asyncio.run(bot.close_conversation(Channel()))
    assert all(f.exists() for f in files(other)) and "Could not delete" in Channel.sent[-1]


def test_split_message():
    assert split_message("hi") == ["hi"]
    assert split_message("") == []
    text = "\n".join(["x" * 50] * 100)
    chunks = split_message(text)
    assert all(len(c) <= 2000 for c in chunks)
    assert "\n".join(chunks) == text
    assert [len(c) for c in split_message("y" * 4500)] == [2000, 2000, 500]

    # A block that fits in one message is not cut; a longer one is closed and reopened.
    short = "```bash\n" + "\n".join(["# comment"] * 100) + "\n```"
    assert split_message("x" * 1500 + "\n" + short + "\nend") == ["x" * 1500, short + "\nend"]
    code = "\n".join(f"  line {i}" + "\n" * (i % 3) for i in range(500)) + "\n" + "z" * 5000
    chunks = split_message(f"intro\n```py\n{code}\n```\nafter")
    assert all(len(c) <= 2000 and c.count("```") == 2 for c in chunks)
    inside = [c.split("```py\n")[1].split("\n```")[0] for c in chunks]
    assert "".join(inside).replace("\n", "") == code.replace("\n", "")
    # A label too long for one message must not loop forever.
    assert all(len(c) <= 2000 for c in split_message("```" + "x" * 5000))


@pytest.mark.parametrize("command", [
    "git push",
    "git push -u origin feature",
    "cd repo && git -C . push --force origin main",
    "gh pr create --draft --title x",
    "gh pr merge 3 --squash",
    "gh issue comment 5 -b hi",
    "gh repo delete msmania/x --yes",
    "gh api -X POST repos/o/r/issues",
    "gh api --method=DELETE repos/o/r",
    "gh api repos/o/r/issues -f title=x",
    "gh secret set FOO",
])
def test_gate_holds_writes(command):
    from assistant.approvals import gate
    assert gate("Bash", {"command": command}) is not None


@pytest.mark.parametrize("command", [
    "git status", "git pull", "git fetch origin", "git commit -m 'push it later'",
    "git clone https://github.com/o/r", "git log --oneline", "git stash",
    "gh pr list", "gh pr view 3", "gh pr diff 3", "gh issue view 5", "gh repo view",
    "gh repo clone o/r", "gh api repos/o/r", "gh api -X GET repos/o/r", "gh run view 1 --log",
    "ls", "pytest -q",
])
def test_gate_lets_reads_through(command):
    from assistant.approvals import gate
    assert gate("Bash", {"command": command}) is None


def test_hook_decisions():
    from assistant.approvals import build_hooks
    seen = []

    def hook_for(answer):
        async def approve(label, detail):
            seen.append((label, detail))
            return answer
        return build_hooks(approve)["PreToolUse"][0].hooks[0]

    push = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    out = asyncio.run(hook_for(True)(push, "id", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    out = asyncio.run(hook_for(False)(push, "id", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert seen == [("git push", "git push")] * 2
    assert asyncio.run(hook_for(False)({"tool_name": "Read", "tool_input": {}}, "id", None)) == {}
    assert len(seen) == 2


def test_reply_footer():
    from assistant.agent import Reply, _context_tokens
    assert Reply("x", "s", 0.0421, 1.91, 38_200, 1_000_000).footer == "-# 4.2¢ · total $1.91 · ctx 38k/1M"
    assert Reply("x", "s", 1.5, 1.5, 250_000, 200_000).footer == "-# $1.50 · total $1.50 · ctx 250k/200k"
    assert Reply("x", "s", None, None, 900, None).footer == "-# ctx 900"
    assert Reply("x", "s", None).footer == ""
    usage = {"input_tokens": 10, "cache_read_input_tokens": 30_000, "cache_creation_input_tokens": 500, "output_tokens": 90}
    assert _context_tokens(usage) == 30_600
    assert _context_tokens(None) is None and _context_tokens({}) is None


def test_reply_cost_excludes_earlier_turns():
    from assistant.agent import _reply_cost
    assert _reply_cost(1.9076, Session("s", 1.8269)) == pytest.approx(0.0807)
    assert _reply_cost(0.08, None) == 0.08  # new session
    assert _reply_cost(1.91, Session("s", None)) is None  # session from before totals were saved
    assert _reply_cost(0.08, Session("s", 1.83)) == 0.08  # total restarted
    assert _reply_cost(None, Session("s", 1.83)) is None


@pytest.mark.parametrize("command", [
    "git -C /data/workspace/true-assistant push -u origin fix/reply-cost",
    "git -C /data/workspace/true-assistant push origin fix/reply-cost",
    "git push --set-upstream origin feature-1",
    "git push origin refs/heads/topic",
    'gh pr create --repo msmania/true-assistant --draft --base main --head fix/reply-cost --title "Show the reply\'s own cost" --body-file /tmp/pr.md',
    "cd repo && git push -u origin feat && gh pr create --draft --fill",
])
def test_pr_creation_allowed_when_enabled(command):
    from assistant.approvals import gate
    assert gate("Bash", {"command": command}, allow_pr_creation=True) is None
    assert gate("Bash", {"command": command}) is not None  # still gated by default


@pytest.mark.parametrize("command", [
    "git push",
    "git push origin",
    "git push origin main",
    "git push origin master",
    "git push origin HEAD",
    "git push origin refs/heads/main",
    "git push origin feat:main",
    "git push origin +feat",
    "git push --force origin feat",
    "git push -f origin feat",
    "git push --force-with-lease origin feat",
    "git push --delete origin feat",
    "git push origin feat main",
    "git push --all origin",
    "git push --tags origin feat",
    "git push origin $BRANCH",
    "git push origin $(git branch --show-current)",
    "git -c remote.origin.push=refs/heads/x:refs/heads/main push origin feat",
    "GIT_DIR=x git push origin feat",
    "gh pr merge 1 --squash",
    "gh pr create --fill && gh pr merge --auto",
    'gh pr create --title "$(gh pr merge 3)"',
    "gh pr create --fill; gh repo delete o/r --yes",
    "git push origin feat\ngh pr merge 2",
    "gh issue comment 5 -b hi",
])
def test_pr_creation_flag_keeps_other_writes_gated(command):
    from assistant.approvals import gate
    assert gate("Bash", {"command": command}, allow_pr_creation=True) is not None


def test_compaction_note_and_session_size(tmp_path):
    from assistant.agent import Reply
    from assistant.sessions import Session
    assert Reply("x", "s", None).compaction_note == ""
    assert Reply("x", "s", None, compacted=(182_000, 24_000)).compaction_note == (
        "Compacted the conversation: ctx 182k → 24k."
    )
    assert "now 24k" in Reply("x", "s", None, compacted=(None, 24_000)).compaction_note
    note = Reply("x", "s", None, compacted=(182_000, None)).compaction_note
    assert "was ctx 182k" in note and "next reply" in note
    assert "was" not in Reply("x", "s", None, compacted=(None, None)).compaction_note
    p = tmp_path / "sessions.json"
    p.write_text('{"1": "old-bare-id", "2": {"id": "b", "total_usd": 1.5}}')
    m = SessionMap(p)
    assert m.get(1) == Session("old-bare-id") and m.get(2).context_tokens is None
    m.set(2, Session("b", 2.0, 30_000))
    assert SessionMap(p).get(2).context_tokens == 30_000


class FakeDriveHTTP:
    """Answers the few Drive REST calls the tools make."""

    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))

        class R:
            status_code = 200
            text = ""
            content = b""

            def json(self):
                return self._json

        r = R()
        fid = url.rsplit("/files", 1)[1].strip("/")
        metas = {
            "doc1": {"id": "doc1", "name": "Plan", "mimeType": "application/vnd.google-apps.document",
                     "owners": [{"emailAddress": "a@example.com"}]},
            "txt1": {"id": "txt1", "name": "notes.txt", "mimeType": "text/plain", "size": "5"},
            "sheet1": {"id": "sheet1", "name": "Costs", "mimeType": "application/vnd.google-apps.spreadsheet"},
            "pdf1": {"id": "pdf1", "name": "a/b.pdf", "mimeType": "application/pdf", "size": "4"},
        }
        if fid == "":
            r._json = {"files": list(metas.values())}
        elif fid == "doc1/export":
            r.text = "# Plan\nbody"
        elif fid == "sheet1/export":
            r.content = self.workbook
        elif fid == "missing":
            r.status_code = 404
        elif params.get("alt") == "media":
            r.content = b"hello" if fid == "txt1" else b"%PDF"
        else:
            r._json = metas[fid]
        return r


def test_drive_reads_every_tab(tmp_path, monkeypatch):
    import datetime, io
    from openpyxl import Workbook
    from assistant import drive
    wb = Workbook()
    wb.active.title = "Log"
    for _ in range(100):
        wb.active.append(["a long first tab"])
    tab = wb.create_sheet("Portfolio")
    tab.append(["Date", "Note", "Total", None])
    tab.append([datetime.datetime(2026, 9, 1), "cash, stocks", 12.5])
    tab.cell(50, 1).number_format = "0.00"  # formatted but empty
    buf = io.BytesIO()
    wb.save(buf)
    http = FakeDriveHTTP()
    http.workbook = buf.getvalue()
    monkeypatch.setattr(drive, "MAX_TEXT", 400)
    out = drive.Drive(http, tmp_path).read("sheet1")
    assert "2 tab(s): Log, Portfolio" in out and "[cut: " in out
    assert out.endswith('## Tab: Portfolio\nDate,Note,Total\n2026-09-01,"cash, stocks",12.5\n')


def test_drive(tmp_path):
    from assistant.drive import Drive, DriveError, load_key
    http = FakeDriveHTTP()
    d = Drive(http, tmp_path / "drive")
    assert [f["id"] for f in d.search("it's")] == ["doc1", "txt1", "sheet1", "pdf1"]
    assert "it\\'s" in http.calls[-1][1]["q"] and "trashed = false" in http.calls[-1][1]["q"]
    d.list(None)
    assert "sharedWithMe" in http.calls[-1][1]["q"]
    d.list("folder9")
    assert "'folder9' in parents" in http.calls[-1][1]["q"]
    assert "exported as Markdown" in d.read("doc1") and "body" in d.read("doc1")
    assert d.read("txt1").endswith("hello")
    assert "Saved a copy" in d.read("pdf1") and (tmp_path / "drive" / "a_b.pdf").read_bytes() == b"%PDF"
    with pytest.raises(DriveError):
        d.read("missing")
    from assistant.drive import _row
    rows = [_row(f) for f in d.list(None)]
    assert "owner=a@example.com" in rows[0] and "owner=shared drive" in rows[1]
    assert "owner a@example.com" in d.read("doc1")
    import base64, json
    key = json.dumps({"type": "service_account", "private_key": "a\nb"})
    assert load_key(key) == load_key(base64.b64encode(key.encode()).decode()) == json.loads(key)


class JobCfg:
    job_min_interval_minutes = 1
    job_default_deadline_hours = 6
    job_max_active = 2
    job_model = None

    def __init__(self, path):
        self.workspace = path
        self.jobs_file = path / "jobs.json"


def make_jobs(tmp_path, report="all good"):
    """A JobManager whose Discord side just records what it was asked to do."""
    from assistant.jobs import JobManager
    seen = {"posts": [], "wakes": [], "prompts": []}

    async def post(channel_id, text, stoppable=True):
        seen["posts"].append((channel_id, text))
        seen.setdefault("stoppable", []).append(stoppable)

    async def run_prompt(channel_id, prompt):
        seen["prompts"].append(prompt)
        return report, 0.031

    async def wake(channel_id, prompt):
        seen["wakes"].append((channel_id, prompt))

    return JobManager(JobCfg(tmp_path), post, run_prompt, wake), seen


def test_job_limits(tmp_path):
    from assistant.jobs import JobError
    m, _ = make_jobs(tmp_path)
    for kwargs in (
        dict(kind="cron", every_minutes=5),
        dict(kind="command", every_minutes=0.5),          # under the minimum interval
        dict(kind="command", every_minutes=5, deadline_hours=-1),
        dict(kind="command", every_minutes=5, done_pattern="("),
        dict(kind="prompt", every_minutes=5, done_pattern="x"),
        dict(kind="command", every_minutes=5, body="git push origin main"),
        dict(kind="command", every_minutes=5, body="gh pr merge 3"),
    ):
        args = dict(description="d", body="echo hi") | kwargs
        with pytest.raises(JobError):
            m.create(1, **args)
    job = m.create(1, "command", "watch", "echo hi", 10)
    assert round((job.deadline - job.next_run) / 3600) == 6  # default deadline
    m.create(2, "prompt", "judge", "look at it", 30, 24)
    with pytest.raises(JobError):  # job_max_active = 2
        m.create(1, "command", "third", "echo hi", 10)
    from assistant.jobs import JobManager
    reloaded = JobManager(JobCfg(tmp_path), None, None, None)
    assert [j.id for j in reloaded.list(1)] == [job.id]  # survives a restart
    assert m.stop_channel(1) == 1 and m.list(1) == [] and len(m.list(2)) == 1


def test_job_schedule_keeps_its_clock_time():
    from datetime import datetime
    from assistant.jobs import next_from

    def check(start, zone, every, after, expected):
        got = next_from(start, zone, every, datetime.fromisoformat(after).timestamp())
        assert datetime.fromtimestamp(got).astimezone() == datetime.fromisoformat(expected)

    day, la = 1440, "America/Los_Angeles"
    mon = ("2026-12-28T09:00", "Asia/Tokyo")
    check(*mon, 7 * day, "2026-12-26T00:00:00+09:00", "2026-12-28T09:00:00+09:00")  # not started yet
    check(*mon, 7 * day, "2026-12-28T09:00:00+09:00", "2027-01-04T09:00:00+09:00")  # exactly now: the next one
    check(*mon, 14 * day, "2027-01-05T00:00:00+09:00", "2027-01-11T09:00:00+09:00")  # keeps to its own weeks
    check(*mon, day, "2026-12-29T23:59:00+00:00", "2026-12-30T09:00:00+09:00")  # UTC is a day behind
    check(*mon, 90, "2026-12-28T10:31:00+09:00", "2026-12-28T12:00:00+09:00")
    # Days keep the wall clock when daylight saving time starts; hours keep their length.
    check("2027-03-13T20:00", la, day, "2027-03-13T20:00:00-08:00", "2027-03-14T20:00:00-07:00")
    check("2027-03-13T20:00", la, 12 * 60, "2027-03-14T08:00:00-08:00", "2027-03-14T21:00:00-07:00")


def test_job_deadlines(tmp_path):
    import time
    from assistant.jobs import JobError, JobManager
    m, seen = make_jobs(tmp_path)
    week = 7 * 1440
    tokyo = dict(start_at="2026-12-28T09:00", timezone="Asia/Tokyo")
    for bad in (
        dict(start_at="9am", timezone="Asia/Tokyo"), dict(start_at="2026-12-28T09:00"),
        dict(timezone="Asia/Tokyo"), dict(start_at="2026-12-28T09:00", timezone="Mars/Base"),
        dict(start_at="2026-12-28T09:00+09:00", timezone="Asia/Tokyo"),
        dict(no_deadline=True, deadline_hours=5),
    ):
        with pytest.raises(JobError):
            m.create(1, "prompt", "d", "b", week, **bad)

    weekly = m.create(1, "prompt", "weekly", "b", week, **tokyo)
    assert weekly.next_run > time.time() and weekly.deadline - weekly.next_run == 10 * week * 60  # default grows
    endless = m.create(2, "prompt", "endless", "b", week, no_deadline=True, **tokyo)
    assert endless.deadline is None and "until stopped" in endless.announcement()
    weekly.deadline = weekly.next_after(time.time()) - 1  # the next check would be too late

    async def scenario():
        await m._check(weekly)
        await m._check(endless)

    asyncio.run(scenario())
    assert "last check" in seen["posts"][0][1] and "deadline" in seen["wakes"][0][1]  # ends now, not a week late
    assert len(seen["wakes"]) == 1 and endless.next_run > time.time()
    assert JobManager(JobCfg(tmp_path), None, None, None).list(2) == [endless]  # survives a restart


def test_one_time_reminder_posts_once(tmp_path):
    import time
    from datetime import datetime, timedelta, timezone
    from assistant.jobs import JobError
    m, seen = make_jobs(tmp_path)
    for bad in (dict(), dict(start_at="2020-01-01T09:00", timezone="Asia/Tokyo")):  # no time; already past
        with pytest.raises(JobError):
            m.create(1, "message", "d", "b", **bad)

    soon = datetime.now(timezone.utc) + timedelta(hours=2)
    due = dict(start_at=soon.strftime("%Y-%m-%dT%H:%M"), timezone="UTC")
    job = m.create(1, "message", "call", "Call the preschool", **due)
    assert 0 < soon.timestamp() - job.next_run < 60 and "Once at" in job.announcement()
    asyncio.run(m._check(job))
    assert "Call the preschool" in seen["posts"][0][1] and seen["stoppable"] == [False]
    assert m.list(1) == [] and not seen["wakes"]  # gone, without a model turn
    assert "Call the preschool" in m.take_unseen(1)

    # If Discord is unreachable it is retried a little later, but not forever.
    async def down(*args):
        raise ConnectionError

    m._post = down
    job = m.create(1, "message", "call", "Call again", **due)
    asyncio.run(m._check(job))
    assert m.list(1) == [job] and 0 < job.next_run - time.time() <= 300
    asyncio.run(m._check(job))
    asyncio.run(m._check(job))
    assert m.list(1) == []


def test_job_announcement_names_kind_and_content(tmp_path):
    m, _ = make_jobs(tmp_path)
    a = m.create(1, "command", "CI run", "gh run view 5 --json status", 10, done_pattern="completed").announcement()
    assert "command job" in a and "no model call" in a and "gh run view 5 --json status" in a
    assert "Every 10 min" in a and "completed" in a
    b = m.create(1, "prompt", "review", "Check the dashboard for anomalies", 30).announcement()
    assert "prompt job" in b and "model-run check" in b and "Check the dashboard" in b


def test_command_job_runs_posts_and_finishes(tmp_path):
    m, seen = make_jobs(tmp_path)
    (tmp_path / "state").write_text("in_progress")
    job = m.create(7, "command", "CI run", "cat state", 1, done_pattern="completed")

    async def scenario():
        await m._check(job)
        assert job.runs == 1 and job.unseen and "in_progress" in seen["posts"][-1][1]
        assert "-# command job · no API cost · next check <t:" in seen["posts"][-1][1]
        assert not seen["wakes"] and m.list(7) == [job] and job.next_run > job.deadline - 6 * 3600
        note = m.take_unseen(7)
        assert "in_progress" in note and job.id in note and m.take_unseen(7) == ""
        (tmp_path / "state").write_text("completed success")
        await m._check(job)

    asyncio.run(scenario())
    assert m.list(7) == [] and len(seen["posts"]) == 2
    assert seen["stoppable"] == [True, False]  # no Stop Job on a job's last check
    assert seen["posts"][-1][1].endswith("-# command job · no API cost · last check")
    channel, wake = seen["wakes"][0]
    assert channel == 7 and "finished after 2 check(s)" in wake and "completed success" in wake


def test_command_job_stops_after_repeated_failures_and_at_deadline(tmp_path):
    m, seen = make_jobs(tmp_path)
    bad = m.create(1, "command", "broken", "exit 3", 1)
    late = m.create(2, "command", "slow", "echo waiting", 1)
    late.deadline = 0  # already past

    async def scenario():
        for _ in range(3):
            await m._check(bad)
        await m._check(late)

    asyncio.run(scenario())
    assert "exit code 3" in seen["posts"][0][1]
    assert "3 failed checks" in seen["wakes"][0][1] and "deadline" in seen["wakes"][1][1]
    assert m.list(1) == [] and m.list(2) == []


def test_prompt_job_gets_previous_report_and_ends_on_marker(tmp_path):
    m, seen = make_jobs(tmp_path, report="Deploy is healthy.\nJOB_DONE")
    job = m.create(3, "prompt", "deploy health", "Check error rates", 15)
    job.last_report = "Error rate 2%"
    asyncio.run(m._check(job))
    assert "Check error rates" in seen["prompts"][0] and "Error rate 2%" in seen["prompts"][0]
    assert "Deploy is healthy.\n-# prompt job · 3.1¢ · job total 3.1¢ · last check" in seen["posts"][0][1]
    assert "JOB_DONE" not in seen["posts"][0][1]
    assert m.list(3) == [] and "finished" in seen["wakes"][0][1]


def test_job_tools_schema(tmp_path):
    from assistant import jobs
    m, seen = make_jobs(tmp_path)

    async def post(channel_id, text, stoppable=True):
        seen["posts"].append((channel_id, text))

    captured = {}
    orig = jobs.create_sdk_mcp_server
    jobs.create_sdk_mcp_server = lambda name, tools=None: captured.update({t.name: t for t in tools})
    try:
        jobs.build_server(m, 9, post)
    finally:
        jobs.create_sdk_mcp_server = orig
    assert jobs.build_server(m, 9, post)["type"] == "sdk"
    run = asyncio.run
    out = run(captured["job_start"].handler({"kind": "command", "description": "x", "body": "echo 1", "every_minutes": 5}))
    assert not out["is_error"] and "command job" in seen["posts"][-1][1]
    assert run(captured["job_start"].handler({"kind": "command", "description": "x", "body": "git push", "every_minutes": 5}))["is_error"]
    job_id = m.list(9)[0].id
    assert job_id in run(captured["job_list"].handler({}))["content"][0]["text"]
    other = m.create(4, "command", "elsewhere", "echo 2", 5)
    assert run(captured["job_stop"].handler({"job_id": other.id}))["is_error"] and m.list(4)  # not this conversation's
    assert not run(captured["job_stop"].handler({"job_id": job_id}))["is_error"] and m.list(9) == []


def test_job_posts_carry_close_thread_button():
    from assistant.bot import Bot

    class Channel:
        sent = []

        async def send(self, text, view=None):
            self.sent.append((text, [c.label for c in view.children] if view else None))

    channel = Channel()
    bot = Bot.__new__(Bot)  # no Discord connection

    async def scenario():
        async def find(channel_id):
            return channel
        bot._channel = find
        await bot._post_to(1, "x" * 2500)  # two chunks; the buttons go on the last
        await bot._post_to(1, "last check", stoppable=False)

    asyncio.run(scenario())
    assert [labels for _, labels in channel.sent] == [
        None, ["Close Thread", "Stop Job"], ["Close Thread"],
    ]


def test_stop_job_button_stops_only_its_own_job(tmp_path):
    from assistant.bot import JobView
    m, _ = make_jobs(tmp_path)
    mine = m.create(1, "command", "watch", "echo hi", 10)
    other = m.create(2, "command", "elsewhere", "echo hi", 10)
    for text in (mine.announcement(), f"**Job `{mine.id}`** · check 3 · watch"):
        assert JobView.JOB_ID.search(text).group(1) == mine.id
    assert m.stop_by_person(1, other.id) is None and m.list(2) == [other]  # another thread's job
    assert m.stop_by_person(1, mine.id) is mine and m.list(1) == []
    assert m.stop_by_person(1, mine.id) is None  # already stopped
    note = m.take_unseen(1)
    assert "stopped background job" in note and mine.id in note and m.take_unseen(1) == ""


@pytest.mark.parametrize("command", [
    "ls -la", "cat notes.md | head -20", "grep -rn TODO . | wc -l", "cd repo && git status",
    "git -C repo log --oneline -5", "git diff HEAD~1", "gh pr view 3 --json title",
    "gh run list -L 5", "gh api repos/o/r/pulls", "find . -name '*.py'", "jq .name package.json",
])
def test_read_only_allows_reading_commands(command):
    from assistant.readonly import is_read_only_command
    assert is_read_only_command(command)


@pytest.mark.parametrize("command", [
    "echo hi > notes.md", "cat a >> b", "rm -rf repo", "touch x", "mkdir d", "mv a b", "cp a b",
    "sed -i s/a/b/ f", "python3 script.py", "pip install x", "npm test", "curl -X POST https://x",
    "git commit -m x", "git checkout main", "git push origin feat", "git pull", "git stash",
    "git branch new", "gh pr create --fill", "gh pr merge 3", "gh issue comment 5 -b hi",
    "gh api -X DELETE repos/o/r", "gh api repos/o/r/issues -f title=x", "find . -delete",
    "find . -exec rm {} +", "ls; rm x", "cat $(rm x)", "cat `rm x`", "ls & rm x", "ls | xargs rm",
    "ls | tee out.txt", "git log --output=x", "echo 'unterminated",
])
def test_read_only_refuses_anything_that_could_write(command):
    from assistant.readonly import is_read_only_command
    assert not is_read_only_command(command)


def test_read_only_mode(tmp_path):
    from assistant import memory, readonly
    from assistant.approvals import build_hooks
    # Tools: reads pass, writes and unknown tools are refused.
    for name in ("Read", "Grep", "WebSearch", "mcp__memory__memory_read", "mcp__drive__drive_read"):
        assert readonly.deny_reason(name, {}) is None
    for name in ("Write", "Edit", "NotebookEdit", "mcp__memory__memory_append",
                 "mcp__memory__memory_delete", "mcp__jobs__job_start", "SomeFutureTool"):
        assert "read-only" in readonly.deny_reason(name, {})

    # The hook refuses without asking the person.
    asked = []

    async def approve(label, detail):
        asked.append(label)
        return True

    hook = build_hooks(approve, allow_pr_creation=True, read_only=True)["PreToolUse"][0].hooks[0]
    run = asyncio.run
    for tool_input in ({"command": "git push origin feat"}, {"command": "gh pr create --fill"}, {"command": "touch x"}):
        out = run(hook({"tool_name": "Bash", "tool_input": tool_input}, "id", None))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run(hook({"tool_name": "Bash", "tool_input": {"command": "git status"}}, "id", None)) == {}
    assert run(hook({"tool_name": "Write", "tool_input": {}}, "id", None))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asked == []

    # Memory offers only its reading tools.
    captured = []
    orig = memory.create_sdk_mcp_server
    memory.create_sdk_mcp_server = lambda name, tools=None: captured.append([t.name for t in tools])
    try:
        memory.build_server(MemoryStore(FakeS3(), "b"), read_only=True)
        memory.build_server(MemoryStore(FakeS3(), "b"))
    finally:
        memory.create_sdk_mcp_server = orig
    assert captured[0] == ["memory_list", "memory_read"] and "memory_write" in captured[1]

    # Sessions: the file is never rewritten; saved conversations are forked.
    p = tmp_path / "sessions.json"
    p.write_text('{"1": {"id": "saved", "total_usd": 1.0}}')
    before = p.read_text()
    m = SessionMap(p, read_only=True)
    assert m.must_fork(m.get(1)) and not m.must_fork(None)
    m.set(1, Session("forked-copy"))
    m.set(2, Session("new"))
    assert not m.must_fork(m.get(1)) and not m.must_fork(m.get(2))
    m.clear(2)
    assert p.read_text() == before and SessionMap(p).get(1) == Session("saved", 1.0)
    assert not SessionMap(p).must_fork(Session("saved"))  # normal mode never forks

    # Drive saves nothing.
    from assistant.drive import Drive
    assert "read-only mode cannot save" in Drive(FakeDriveHTTP(), None).read("pdf1")


def test_read_only_bot_refuses_to_close_a_conversation(tmp_path):
    from assistant.bot import Bot, READ_ONLY_NOTE

    class Channel:
        id = 1
        sent = []

        async def send(self, text):
            self.sent.append(text)

    p = tmp_path / "sessions.json"
    p.write_text('{"1": {"id": "11111111-1111-4111-8111-111111111111"}}')
    bot = Bot.__new__(Bot)
    bot._cfg = type("Cfg", (), {"read_only": True})()
    bot._sessions = SessionMap(p, read_only=True)
    channel = Channel()
    asyncio.run(bot.close_conversation(channel))
    assert channel.sent == [READ_ONLY_NOTE] and bot._sessions.get(1) is not None
