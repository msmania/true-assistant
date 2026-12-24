# true-assistant

A personal agent on the Claude API, reached through a Discord bot.

- **Agent loop:** Claude Agent SDK (Python), with file, shell and web tools in a persistent workspace.
- **Memory:** markdown objects in a Cloudflare R2 bucket, shared by every conversation. `index.md` is loaded into each prompt; other files are read on demand.
- **Conversations:** a DM is one long conversation (`!new` starts a fresh one). In a server, mention the bot to open a thread; the thread is the conversation.
- **Access:** the bot answers only the Discord user ids in `ALLOWED_USER_IDS`.

Not in v1: scheduled tasks, approval prompts, Google Drive.

## Layout

| Path | Purpose |
|---|---|
| `assistant/bot.py` | Discord front end and entry point |
| `assistant/agent.py` | One agent turn: system prompt, session resume |
| `assistant/memory.py` | R2 store and the `memory_*` tools |
| `assistant/sessions.py` | Channel-to-session map (`sessions.json`) |
| `assistant/config.py` | Environment variables |

State on the volume (`/data`): `workspace/` (the agent's working directory), `claude/` (SDK transcripts), `sessions.json`. Losing the volume loses transcripts, not memory.

## Setup

1. **Discord:** create an application and bot in the Developer Portal, enable the **Message Content Intent**, and invite it to your server with permission to send messages and create public threads. Your user id is under *Copy User ID* with Developer Mode on.
2. **R2:** create an API token with object read and write on the bucket.
3. **Claude API:** create a key in the Console and set a monthly spend limit.
4. Copy `.env.example` to `.env` and fill it in.

## Run on EC2 (arm64)

```sh
sudo dnf install -y docker git && sudo systemctl enable --now docker
git clone https://github.com/msmania/true-assistant && cd true-assistant
sudo docker build -t true-assistant .
sudo docker run -d --name assistant --restart unless-stopped \
  --env-file .env -v assistant-data:/data true-assistant
sudo docker logs -f assistant
```

## Tests

```sh
pip install -e '.[dev]' && pytest
```
