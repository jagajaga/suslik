# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime settings, all from environment variables (see deploy/meetings.env.example; the compose service sets the paths)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    upload_token: str
    data_dir: Path
    meetings_dir: Path
    elevenlabs_api_key: str | None = None
    scribe_model: str = "scribe_v2"
    # Scribe's diarization_threshold: lower finds more speakers (it may split one person, which the
    # voice models merge back). 0.10 is the API's minimum; None = Scribe's own default (~0.22).
    scribe_diarization_threshold: float | None = 0.10
    anthropic_model: str = "claude-opus-5-5"
    # the bot's OpenClaw SQLite state (read-only): the owner's Claude subscription token, used before
    # ANTHROPIC_API_KEY (llm.py). None or a missing file = the API key only.
    openclaw_db: Path | None = None
    summary_effort: str = "high"
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_base: str = "https://api.telegram.org"
    telegram_bot_username: str | None = None  # for t.me links; else asked from Telegram (getMe)
    discussion_ttl_days: float = 7
    # Bot API rejects uploads over 50 MB; stay under it with headroom.
    telegram_max_bytes: int = 48 * 1024 * 1024
    meeting_tz: str = "UTC"
    # Recordings of meetings older than this go to the vault only: uploading a phone's backlog
    # must not flood Telegram. 0 = always send.
    telegram_max_age_days: float = 3
    max_attempts: int = 6
    owner_name: str = "Me"
    owner_aliases: tuple[str, ...] = ()  # other names the owner goes by ("Робин", "Роб")
    voice_model_dir: Path = Path("/models")
    timeline_dir: Path | None = None  # Google Timeline export (Maps/Timeline/data), read-only
    bot_data_dir: Path | None = None  # the bot's data/: calendar-events.jsonl, contacts.json (read-only)
    roster_path: Path | None = None   # the bot's graphiti-feeder/roster.json (read-only)
    owner_emails: tuple[str, ...] = ()
    owner_voice_dir: Path = Path("/owner-voice")
    people_code_dir: Path | None = None  # the bot's people-registry skill code (read-only)
    people_db: Path | None = None        # the people registry's SQLite database (shared, read-write)
    # Room for half-finished resumable uploads (data/incoming); a new upload over it waits (507).
    incoming_max_bytes: int = 8 * 1024**3
    # Fireflies.ai importer (fireflies.py): off unless the API key is set.
    fireflies_api_key: str | None = None
    fireflies_poll_s: float = 900
    fireflies_since: str | None = None   # ISO date/datetime: import meetings from then on; unset = new ones only
    fireflies_min_minutes: float = 3
    fireflies_max_per_poll: int = 5
    fireflies_grace_min: float = 60      # wait this long after a meeting ends (the phone's copy may still come)
    fireflies_api_url: str = "https://api.fireflies.ai/graphql"
    extra: dict = field(default_factory=dict)

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def app_dir(self) -> Path:
        return self.data_dir / "app"


def diarization_threshold(value: str | None) -> float | None:
    """SCRIBE_DIARIZATION_THRESHOLD: a number in [0.1, 1], or "default" for Scribe's own."""
    if value is None:
        return Settings.scribe_diarization_threshold
    if value.strip().lower() in ("default", "none", "off"):
        return None
    t = float(value)
    if not 0.1 <= t <= 1.0:
        raise RuntimeError(f"SCRIBE_DIARIZATION_THRESHOLD must be between 0.1 and 1 (got {value})")
    return t


def load_settings() -> Settings:
    token = _env("UPLOAD_TOKEN")
    if not token or len(token) < 24:
        raise RuntimeError("UPLOAD_TOKEN must be set (at least 24 characters)")
    return Settings(
        upload_token=token,
        data_dir=Path(_env("DATA_DIR", "/data")),
        meetings_dir=Path(_env("MEETINGS_DIR", "/vault/Real Meetings")),
        elevenlabs_api_key=_env("ELEVENLABS_API_KEY"),
        scribe_model=_env("SCRIBE_MODEL", "scribe_v2"),
        scribe_diarization_threshold=diarization_threshold(_env("SCRIBE_DIARIZATION_THRESHOLD")),
        anthropic_model=_env("SUMMARY_MODEL", "claude-opus-5-5"),
        openclaw_db=Path(_env("OPENCLAW_DB", "/openclaw-state/openclaw.sqlite")),
        summary_effort=_env("SUMMARY_EFFORT", "high"),
        telegram_bot_token=_env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_env("TELEGRAM_CHAT_ID"),
        telegram_api_base=_env("TELEGRAM_API_BASE", "https://api.telegram.org"),
        telegram_bot_username=_env("TELEGRAM_BOT_USERNAME"),
        discussion_ttl_days=float(_env("DISCUSSION_TTL_DAYS", "7")),
        # the owner's zone (config), else the container's, else UTC
        meeting_tz=_env("MEETING_TZ") or _env("OWNER_TZ") or _env("TZ") or "UTC",
        telegram_max_age_days=float(_env("TELEGRAM_MAX_AGE_DAYS", "3")),
        max_attempts=int(_env("MAX_ATTEMPTS", "6")),
        owner_name=_env("OWNER_NAME", "Me"),
        owner_aliases=tuple(a.strip() for a in (_env("OWNER_ALIASES", "") or "").split(",") if a.strip()),
        voice_model_dir=Path(_env("VOICE_MODEL_DIR", "/models")),
        timeline_dir=Path(_env("TIMELINE_DIR", "/timeline")),
        bot_data_dir=Path(_env("BOT_DATA_DIR", "/bot-data")),
        roster_path=Path(_env("ROSTER_PATH", "/roster/roster.json")),
        owner_emails=tuple(e.strip().lower() for e in (_env("OWNER_EMAILS", "") or "").split(",") if e.strip()),
        owner_voice_dir=Path(_env("OWNER_VOICE_DIR", "/owner-voice")),
        people_code_dir=Path(_env("PEOPLE_REGISTRY_DIR", "/opt/people-registry")),
        people_db=Path(_env("PEOPLE_DB", "/people/people.db")),
        incoming_max_bytes=int(_env("INCOMING_MAX_BYTES", str(8 * 1024**3))),
        fireflies_api_key=_env("FIREFLIES_API_KEY"),
        fireflies_poll_s=float(_env("FIREFLIES_POLL_S", "900")),
        fireflies_since=_env("FIREFLIES_SINCE"),
        fireflies_min_minutes=float(_env("FIREFLIES_MIN_MINUTES", "3")),
        fireflies_max_per_poll=int(_env("FIREFLIES_MAX_PER_POLL", "5")),
        fireflies_grace_min=float(_env("FIREFLIES_GRACE_MIN", "60")),
    )
