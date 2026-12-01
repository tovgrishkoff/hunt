"""Settings for the listener sync, loaded from the package-local ``.env``."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PACKAGE_DIR = Path(__file__).resolve().parent
MVP_DIR = PACKAGE_DIR.parent.parent
SCHEMA = "monitoring"


@dataclass(frozen=True)
class Settings:
    """Runtime configuration for the sync job.

    Attributes:
        database_url: SQLAlchemy async DSN of the ``bali_bot`` database.
        partition_path: Listener -> chats partition written by the monitor.
        accounts_path: Listener accounts file (contains secrets, never stored).
        known_chats_path: Chats the monitor loads on startup.
        min_keep_ratio: Guard against applying a truncated snapshot.
        log_path: Rotating log file for the sync job.
        sync_chats: Off once the monitor writes chats to Postgres itself.
    """

    database_url: str
    partition_path: Path
    accounts_path: Path
    known_chats_path: Path
    min_keep_ratio: float
    log_path: Path
    sync_chats: bool


def get_settings() -> Settings:
    """Load settings from environment and ``.env``.

    Returns:
        Populated settings.

    Raises:
        RuntimeError: If the database URL is not configured.
    """
    load_dotenv(PACKAGE_DIR / ".env")
    database_url = os.getenv("LISTENER_SYNC_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("LISTENER_SYNC_DATABASE_URL is not set")
    return Settings(
        database_url=database_url,
        partition_path=Path(
            os.getenv(
                "LISTENER_SYNC_PARTITION_PATH",
                str(MVP_DIR / "data" / "listener_chat_partition.json"),
            )
        ),
        accounts_path=Path(
            os.getenv(
                "LISTENER_SYNC_ACCOUNTS_PATH",
                str(MVP_DIR / "data" / "listener_accounts.json"),
            )
        ),
        known_chats_path=Path(
            os.getenv(
                "LISTENER_SYNC_KNOWN_CHATS_PATH",
                str(MVP_DIR / "backup_working_version" / "known_chats.json"),
            )
        ),
        min_keep_ratio=float(os.getenv("LISTENER_SYNC_MIN_KEEP_RATIO", "0.5")),
        log_path=Path(
            os.getenv(
                "LISTENER_SYNC_LOG_PATH", str(PACKAGE_DIR / "logs" / "listener_sync.log")
            )
        ),
        sync_chats=os.getenv("LISTENER_SYNC_CHATS", "1").strip().lower()
        in ("1", "true", "yes", "on"),
    )
