# true-assistant

A personal agent on the Claude API, reached through a Discord bot.

- **Agent loop:** Claude Agent SDK (Python), with file, shell and web tools in a persistent workspace.
- **Memory:** markdown objects in a Cloudflare R2 bucket, shared by every conversation. `index.md` is loaded into each prompt; other files are read on demand.
- **Conversations:** a DM is one long conversation (`!new` starts a fresh one, `!compact` shrinks it to a summary). In a server, mention the bot to open a thread; the thread is the conversation. The **Close Thread** button under each reply (or `!delete`, which does not ask first) permanently deletes the conversation's transcript from the volume and archives the thread. Discord messages, workspace files and memory are kept.
- **Access:** the bot answers only the Discord user ids in `ALLOWED_USER_IDS`.

- **Approvals:** `git push` and `gh` commands that write wait for an Approve button in Discord. The list is in `assistant/approvals.py`. Setting `ALLOW_PR_CREATION=true` lets it push a feature branch and open a pull request without asking.

- **Google Drive:** optional and read-only, through a service account. The bot reads only the folders you share with that account's email address.

- **Background jobs:** the bot can watch something (a CI run, a deploy) on a timer while the conversation stays free, either with a shell command and no model call, or with a model-run check. It can also post reminders. A job runs once at a given local time, or repeats at any interval (minutes, daily, weekly) and stops at a deadline unless told to run until stopped. Every check is posted, and the limits are set by the `JOB_*` variables.

- **Read-only mode:** `READ_ONLY=true` lets the bot answer without changing memory, files, GitHub, jobs or saved conversations. It is for trying another `CLAUDE_MODEL` against the real context.

Not yet: tasks scheduled for a clock time, calendar, email.

## Layout

| Path | Purpose |
|---|---|
| `assistant/bot.py` | Discord front end and entry point |
| `assistant/context.md` | Standing instructions loaded into every session; edit this to change how the assistant behaves |
| `assistant/agent.py` | One agent turn: system prompt, session resume |
| `assistant/approvals.py` | Which actions wait for approval, and the hook that holds them |
| `assistant/drive.py` | Read-only Google Drive tools |
| `assistant/jobs.py` | Background jobs: the scheduler, the two job kinds and their tools |
| `assistant/readonly.py` | Read-only mode: which tools and shell commands may run |
| `assistant/memory.py` | R2 store and the `memory_*` tools |
| `assistant/sessions.py` | Channel-to-session map and running cost (`sessions.json`) |
| `assistant/config.py` | Environment variables |

State on the volume (`/data`): `workspace/` (the agent's working directory), `claude/` (SDK transcripts), `sessions.json`, `jobs.json`. Losing the volume loses transcripts, not memory.

## Setup

1. **Discord:** create an application and bot in the Developer Portal, enable the **Message Content Intent**, and invite it to your server with permission to send messages and create public threads. Your user id is under *Copy User ID* with Developer Mode on.
2. **R2:** create an API token with object read and write on the bucket.
3. **Claude API:** create a key in the Console and set a monthly spend limit.
4. Copy `.env.example` to `.env` and fill it in.

## Run on EC2 (arm64)

Every push to `main` builds an arm64 image, publishes it to GHCR as `ghcr.io/msmania/true-assistant:latest` (plus a `sha-<commit>` tag), and then redeploys the instance by running [`deploy/reset.sh`](deploy/reset.sh) on it through AWS Systems Manager.

One-time setup on the instance:

```sh
sudo dnf install -y docker && sudo systemctl enable --now docker
sudo mkdir -p /app/assistant
sudo cp .env /app/assistant/.env && sudo chmod 600 /app/assistant/.env
```

To deploy by hand, run `deploy/reset.sh` as root on the instance.

The deploy job needs, in AWS: an instance role with `AmazonSSMManagedInstanceCore`, a GitHub OIDC provider, and a role that the `main` branch of this repo can assume, allowed to send `AWS-RunShellScript` to the instance. In the repo: secrets `AWS_DEPLOY_ROLE_ARN` and `AWS_INSTANCE_ID`, and variable `AWS_REGION`.

## Tests

```sh
pip install -e '.[dev]' && pytest
```

## License

Required Notice: Copyright msmania (https://github.com/msmania/true-assistant)

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE.md): you may use, change and share this software for noncommercial purposes only.

The license covers the code in this repository. The published image also contains third-party software under its own terms, including the Claude Agent SDK and the Claude Code program it bundles.
