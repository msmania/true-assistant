"""Map a Discord channel (DM or thread) to its Claude session id.

The transcripts themselves are kept by the Agent SDK under CLAUDE_CONFIG_DIR;
this file only remembers which one belongs to which channel, and what it had
cost after its last reply.
"""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Session:
    id: str
    total_usd: float | None = None  # None: not recorded
    context_tokens: int | None = None  # size of the thread at its last reply


class SessionMap:
    def __init__(self, path: Path):
        self._path = path
        self._map: dict[str, Session] = {}
        if path.exists():
            # Files written before costs were recorded hold a bare session id.
            self._map = {
                channel: Session(v) if isinstance(v, str) else Session(**v)
                for channel, v in json.loads(path.read_text()).items()
            }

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
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({c: asdict(s) for c, s in self._map.items()}, indent=1))
        os.replace(tmp, self._path)
