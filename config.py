"""
Configuration loader — reads from .env and provides defaults.
"""

import os
import sys
from pathlib import Path
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).absolute().parent

load_dotenv(PROJECT_DIR / ".env")


def _data_dir() -> Path:
    """Per-machine app data dir. The SQLite DB must NOT live in the (cloud-
    synced) project folder: Drive syncing a WAL db/-wal/-shm triple mid-write
    between two machines corrupts the whole meeting history."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MeetingAssistance"
    if os.name == "nt":
        return Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "MeetingAssistance"
    return Path.home() / ".local" / "share" / "MeetingAssistance"


def _db_path() -> Path:
    env = os.getenv("DB_PATH", "")
    if env:
        p = Path(env)
        # Anchor a relative override to the project dir, not the process cwd
        # (an MCP host may launch with cwd=/ and would silently get an empty DB).
        return p if p.is_absolute() else PROJECT_DIR / p
    return _data_dir() / "meetings.db"


class Config:
    # OpenAI
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    GPT_MODEL: str = os.getenv("GPT_MODEL", "gpt-4o")
    WHISPER_MODEL: str = os.getenv("WHISPER_MODEL", "whisper-1")
    # ISO-639-1 hint ("en"); empty = Whisper auto-detect
    WHISPER_LANGUAGE: str = os.getenv("WHISPER_LANGUAGE", "en")

    # Notion
    NOTION_TOKEN: str = os.getenv("NOTION_TOKEN", "")
    NOTION_DATABASE_ID: str = os.getenv("NOTION_DATABASE_ID", "")

    # Fireflies.ai (optional): set the API key to also upload each finished
    # recording to your Fireflies account (needs a paid Fireflies plan).
    FIREFLIES_API_KEY: str = os.getenv("FIREFLIES_API_KEY", "")
    # How long to wait for Fireflies to process its transcript before
    # summarizing without it (seconds; 0 = one immediate check, no waiting).
    FIREFLIES_TRANSCRIPT_WAIT: int = int(os.getenv("FIREFLIES_TRANSCRIPT_WAIT", "900"))

    # Calendar
    CALENDAR_PROVIDER: str = os.getenv("CALENDAR_PROVIDER", "microsoft")
    MS_CLIENT_ID: str = os.getenv("MS_CLIENT_ID", "")
    MS_CLIENT_SECRET: str = os.getenv("MS_CLIENT_SECRET", "")
    MS_TENANT_ID: str = os.getenv("MS_TENANT_ID", "common")

    # Agent behavior
    POLL_INTERVAL: int = int(os.getenv("POLL_INTERVAL", "60"))
    CHUNK_DURATION: int = int(os.getenv("CHUNK_DURATION", "300"))
    SILENCE_THRESHOLD: float = float(os.getenv("SILENCE_THRESHOLD", "0.01"))

    # Summarization provider: "orca" (Claude via Orca harness, no API key)
    # or "openai" (GPT via OPENAI_API_KEY)
    SUMMARIZER: str = os.getenv("SUMMARIZER", "orca")
    ORCA_CLI: str = os.getenv("ORCA_CLI", "orca")
    ORCA_AGENT: str = os.getenv("ORCA_AGENT", "claude")
    ORCA_TIMEOUT: int = int(os.getenv("ORCA_TIMEOUT", "600"))

    # Retention (days; 0 = keep forever)
    AUDIO_RETENTION_DAYS: int = int(os.getenv("AUDIO_RETENTION_DAYS", "7"))

    # macOS audio capture (desktop pet / mac agent)
    MAC_AUDIO_DEVICE: str = os.getenv("MAC_AUDIO_DEVICE", "")  # substring of input device name
    ASSIST_CHUNK_DURATION: int = int(os.getenv("ASSIST_CHUNK_DURATION", "60"))  # short chunks → near-live transcript

    # Paths (relative values are anchored to the project dir, not the cwd)
    RECORDINGS_DIR: Path = PROJECT_DIR / os.getenv("RECORDINGS_DIR", "./recordings")
    TRANSCRIPTS_DIR: Path = PROJECT_DIR / os.getenv("TRANSCRIPTS_DIR", "./transcripts")
    DB_PATH: Path = _db_path()

    # Speaker diarization (optional)
    ENABLE_DIARIZATION: bool = os.getenv("ENABLE_DIARIZATION", "false").lower() == "true"
    HF_AUTH_TOKEN: str = os.getenv("HF_AUTH_TOKEN", "")

    # Meeting link patterns
    TEAMS_PATTERN: str = r"https://teams\.microsoft\.com/l/meetup-join"
    ZOOM_PATTERN: str = r"https://[\w.-]*zoom\.us/"

    @classmethod
    def validate(cls) -> list[str]:
        """Return list of missing required config values."""
        errors = []
        if not cls.OPENAI_API_KEY:
            errors.append("OPENAI_API_KEY is not set")
        if not cls.NOTION_TOKEN:
            errors.append("NOTION_TOKEN is not set")
        if not cls.NOTION_DATABASE_ID:
            errors.append("NOTION_DATABASE_ID is not set")
        return errors


config = Config()
