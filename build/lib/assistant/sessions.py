"""Map a Discord channel (DM or thread) to its Claude session id.

The transcripts themselves are kept by the Agent SDK under CLAUDE_CONFIG_DIR;
this file only remembers which one belongs to which channel.
"""

import json
import os
from pathlib import Path


class SessionMap:
    def __init__(self, path: Path):
        self._path = path
        self._map: dict[str, str] = {}
        if path.exists():
            self._map = json.loads(path.read_text())

    def get(self, channel_id: int) -> str | None:
        return self._map.get(str(channel_id))

    def set(self, channel_id: int, session_id: str) -> None:
        if self._map.get(str(channel_id)) != session_id:
            self._map[str(channel_id)] = session_id
            self._save()

    def clear(self, channel_id: int) -> None:
        if self._map.pop(str(channel_id), None) is not None:
            self._save()

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._map, indent=1))
        os.replace(tmp, self._path)
