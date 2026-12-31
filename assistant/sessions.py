"""Map a Discord channel (DM or thread) to its Claude session id.

The transcripts themselves are kept by the Agent SDK under CLAUDE_CONFIG_DIR;
this file only remembers which one belongs to which channel, and what it had
cost after its last reply.
"""

import json
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

from claude_agent_sdk import delete_session


@dataclass(frozen=True)
class Session:
    id: str
    total_usd: float | None = None  # None: not recorded
    context_tokens: int | None = None  # size of the thread at its last reply


def delete_session_data(session_id: str) -> None:
    """Permanently delete what the SDK keeps on disk for one session.

    Raises ValueError, before touching anything, if the id is not a UUID.
    """
    try:
        delete_session(session_id)  # the transcript and its subagent folder
    except FileNotFoundError:
        pass  # already expired
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    env_dir = config_dir / "session-env" / session_id
    if env_dir.exists():
        shutil.rmtree(env_dir)


class SessionMap:
    def __init__(self, path: Path, read_only: bool = False):
        self._path = path
        self._read_only = read_only
        self._saved: set[str] = set()  # ids that came from the file
        self._map: dict[str, Session] = {}
        if path.exists():
            # Files written before costs were recorded hold a bare session id.
            self._map = {
                channel: Session(v) if isinstance(v, str) else Session(**v)
                for channel, v in json.loads(path.read_text()).items()
            }
            self._saved = {s.id for s in self._map.values()}

    def must_fork(self, session: Session | None) -> bool:
        """In read-only mode a conversation saved on disk is continued in a
        copy; one started during this run is simply continued."""
        return self._read_only and session is not None and session.id in self._saved

    def get(self, channel_id: int) -> Session | None:
        return self._map.get(str(channel_id))

    def set(self, channel_id: int, session: Session) -> None:
        if self._map.get(str(channel_id)) != session:
            self._map[str(channel_id)] = session
            self._save()

    def clear(self, channel_id: int) -> None:
        if self._map.pop(str(channel_id), None) is not None:
            self._save()

    def _save(self) -> None:
        if self._read_only:
            return  # changes stay in memory and are gone at restart
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({c: asdict(s) for c, s in self._map.items()}, indent=1))
        os.replace(tmp, self._path)
