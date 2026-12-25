"""Configuration, read once from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    discord_token: str
    allowed_user_ids: frozenset[int]
    r2_endpoint: str
    r2_bucket: str
    r2_access_key_id: str
    r2_secret_access_key: str
    data_dir: Path
    model: str | None
    version: str
    allow_pr_creation: bool
    google_service_account: str | None

    @property
    def workspace(self) -> Path:
        return self.data_dir / "workspace"

    @property
    def sessions_file(self) -> Path:
        return self.data_dir / "sessions.json"


def load() -> Config:
    env = os.environ
    return Config(
        discord_token=env["DISCORD_TOKEN"],
        allowed_user_ids=frozenset(
            int(x) for x in env["ALLOWED_USER_IDS"].split(",") if x.strip()
        ),
        r2_endpoint=env["R2_ENDPOINT"],
        r2_bucket=env["R2_BUCKET"],
        r2_access_key_id=env["R2_ACCESS_KEY_ID"],
        r2_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
        data_dir=Path(env.get("DATA_DIR", "/data")),
        model=env.get("CLAUDE_MODEL") or None,
        version=env.get("ASSISTANT_VERSION") or "unknown",
        google_service_account=env.get("GOOGLE_SERVICE_ACCOUNT_JSON") or None,
        allow_pr_creation=env.get("ALLOW_PR_CREATION", "").strip().lower() in ("1", "true", "yes", "on"),
    )
