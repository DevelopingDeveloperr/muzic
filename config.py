"""Configuration and shared constants for the Telegram music bot."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
TURSO_DATABASE_URL: str = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN: str = os.getenv("TURSO_AUTH_TOKEN", "").strip()
DOWNLOAD_DIR: Path = BASE_DIR / os.getenv("DOWNLOAD_DIR", "downloads")
TELEGRAPH_DOMAIN: str = os.getenv("TELEGRAPH_DOMAIN", "graph.org").strip() or "graph.org"

_PLACEHOLDER_CHANNEL = "your_channel_id_here"


def _parse_channel_id(raw: str) -> int | str | None:
    value = raw.strip()
    if not value or value == _PLACEHOLDER_CHANNEL:
        return None
    if value.lstrip("-").isdigit():
        return int(value)
    return value


STORAGE_CHANNEL_ID: int | str | None = _parse_channel_id(
    os.getenv("STORAGE_CHANNEL_ID", "")
)


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if token and token.isdigit():
            ids.add(int(token))
    return frozenset(ids)


ADMIN_IDS: frozenset[int] = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Persistent Reply Keyboard button labels
BTN_HELP = "❔ Help & Commands"
BTN_FAVORITES = "♡ Favorites"
BTN_PLAYLISTS = "♫ Playlists"

PLACEHOLDER_TOKEN = "your_telegram_bot_token_here"


def validate_config() -> None:
    """Validate required environment configuration before starting the bot."""
    if not BOT_TOKEN or BOT_TOKEN == PLACEHOLDER_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is not configured. Set a valid Telegram bot token in .env."
        )
    if not TURSO_DATABASE_URL or TURSO_DATABASE_URL.startswith("your_"):
        raise RuntimeError(
            "TURSO_DATABASE_URL is not configured. Set your Turso database URL in .env."
        )
    if not TURSO_AUTH_TOKEN or TURSO_AUTH_TOKEN.startswith("your_"):
        raise RuntimeError(
            "TURSO_AUTH_TOKEN is not configured. Set your Turso auth token in .env."
        )
