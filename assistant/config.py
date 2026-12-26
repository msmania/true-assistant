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
    job_min_interval_minutes: float
    job_default_deadline_hours: float
    job_max_deadline_hours: float
    job_max_active: int
    job_model: str | None

    @property
    def workspace(self) -> Path:
        return self.data_dir / "workspace"

    @property
    def sessions_file(self) -> Path:
        return self.data_dir / "sessions.json"

    @property
    def jobs_file(self) -> Path:
        return self.data_dir / "jobs.json"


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
        job_min_interval_minutes=float(env.get("JOB_MIN_INTERVAL_MINUTES") or 1),
        job_default_deadline_hours=float(env.get("JOB_DEFAULT_DEADLINE_HOURS") or 6),
        job_max_deadline_hours=float(env.get("JOB_MAX_DEADLINE_HOURS") or 24),
        job_max_active=int(env.get("JOB_MAX_ACTIVE") or 5),
        job_model=env.get("JOB_MODEL") or None,
        google_service_account=env.get("GOOGLE_SERVICE_ACCOUNT_JSON") or None,
        allow_pr_creation=env.get("ALLOW_PR_CREATION", "").strip().lower() in ("1", "true", "yes", "on"),
    )
