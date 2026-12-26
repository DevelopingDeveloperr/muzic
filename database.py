"""Async Turso Cloud database layer using libsql-client."""

from __future__ import annotations

import logging
from typing import Any

import libsql_client

from config import TURSO_AUTH_TOKEN, TURSO_DATABASE_URL

logger = logging.getLogger(__name__)

DEFAULT_PLAYLIST_NAMES: tuple[str, ...] = ("Playlist 1", "Playlist 2", "Playlist 3")

_client: libsql_client.Client | None = None


def _normalize_turso_url(url: str) -> str:
    """Use HTTPS transport for libsql:// URLs for reliable compatibility."""
    cleaned = url.strip()
    if cleaned.startswith("libsql://"):
        return "https://" + cleaned[len("libsql://") :]
    return cleaned


def _row_to_dict(columns: list[str] | tuple[str, ...], row: Any) -> dict[str, Any]:
    return {col: row[idx] for idx, col in enumerate(columns)}


def _get_client() -> libsql_client.Client:
    """Lazily create and return the shared async Turso client."""
    global _client
    if _client is not None:
        return _client

    if not TURSO_DATABASE_URL or TURSO_DATABASE_URL.startswith("your_"):
        raise RuntimeError(
            "TURSO_DATABASE_URL is not configured. Set your Turso database URL in .env."
        )
    if not TURSO_AUTH_TOKEN or TURSO_AUTH_TOKEN.startswith("your_"):
        raise RuntimeError(
            "TURSO_AUTH_TOKEN is not configured. Set your Turso auth token in .env."
        )

    url = _normalize_turso_url(TURSO_DATABASE_URL)
    _client = libsql_client.create_client(url=url, auth_token=TURSO_AUTH_TOKEN)
    return _client


async def close_db() -> None:
    """Close the shared Turso client cleanly on bot shutdown."""
    global _client
    if _client is not None:
        await _client.close()
        _client = None
        logger.info("Turso database client closed.")


async def init_db() -> None:
    """Verify Turso connectivity and create all database tables if needed."""
    client = _get_client()

    # Connectivity check
    await client.execute("SELECT 1;")
    logger.info("Connected to Turso database successfully.")

    await client.batch(
        [
            "PRAGMA foreign_keys = ON;",
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS songs (
                song_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist TEXT DEFAULT '',
                duration INTEGER DEFAULT 0,
                views INTEGER DEFAULT 0,
                likes INTEGER DEFAULT 0,
                file_id TEXT,
                telegraph_url TEXT,
                channel_message_id INTEGER
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL,
                song_id TEXT NOT NULL,
                PRIMARY KEY (user_id, song_id),
                FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
                FOREIGN KEY (song_id) REFERENCES songs (song_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS playlists (
                playlist_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                UNIQUE (user_id, name),
                FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS playlist_songs (
                playlist_id INTEGER NOT NULL,
                song_id TEXT NOT NULL,
                PRIMARY KEY (playlist_id, song_id),
                FOREIGN KEY (playlist_id) REFERENCES playlists (playlist_id) ON DELETE CASCADE,
                FOREIGN KEY (song_id) REFERENCES songs (song_id) ON DELETE CASCADE
            )
            """,
        ]
    )

    # Safe check in case an existing Turso songs table lacks channel_message_id
    info = await client.execute("PRAGMA table_info(songs);")
    columns = {row[1] for row in info.rows}
    if "channel_message_id" not in columns:
        await client.execute("ALTER TABLE songs ADD COLUMN channel_message_id INTEGER;")


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def register_user(user_id: int) -> bool:
    """Register a new user and create the 3 default playlists.

    Returns True if the user was newly created, False if already registered.
    """
    client = _get_client()
    rs = await client.execute(
        "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
        [user_id],
    )
    is_new = rs.rows_affected > 0

    if is_new:
        await client.batch(
            [
                (
                    "INSERT OR IGNORE INTO playlists (user_id, name) VALUES (?, ?)",
                    [user_id, name],
                )
                for name in DEFAULT_PLAYLIST_NAMES
            ]
        )

    return is_new


async def get_user(user_id: int) -> dict[str, Any] | None:
    """Return a user record by user_id, or None if not found."""
    client = _get_client()
    rs = await client.execute(
        "SELECT user_id, created_at FROM users WHERE user_id = ?",
        [user_id],
    )
    return _row_to_dict(rs.columns, rs.rows[0]) if rs.rows else None


# ---------------------------------------------------------------------------
# Songs
# ---------------------------------------------------------------------------


async def upsert_song(
    song_id: str,
    title: str,
    artist: str = "",
    duration: int = 0,
    views: int = 0,
    likes: int = 0,
    file_id: str | None = None,
    telegraph_url: str | None = None,
    channel_message_id: int | None = None,
) -> None:
    """Insert a song or update its metadata without wiping cached fields."""
    client = _get_client()
    await client.execute(
        """
        INSERT INTO songs (
            song_id, title, artist, duration, views, likes,
            file_id, telegraph_url, channel_message_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(song_id) DO UPDATE SET
            title = excluded.title,
            artist = excluded.artist,
            duration = excluded.duration,
            views = excluded.views,
            likes = excluded.likes,
            file_id = COALESCE(excluded.file_id, songs.file_id),
            telegraph_url = COALESCE(excluded.telegraph_url, songs.telegraph_url),
            channel_message_id = COALESCE(
                excluded.channel_message_id, songs.channel_message_id
            )
        """,
        [
            song_id,
            title,
            artist,
            duration,
            views,
            likes,
            file_id,
            telegraph_url,
            channel_message_id,
        ],
    )


async def get_song(song_id: str) -> dict[str, Any] | None:
    """Return a song record by song_id, or None if not found."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT song_id, title, artist, duration, views, likes,
               file_id, telegraph_url, channel_message_id
        FROM songs
        WHERE song_id = ?
        """,
        [song_id],
    )
    return _row_to_dict(rs.columns, rs.rows[0]) if rs.rows else None


async def update_song_file_id(song_id: str, file_id: str) -> None:
    """Cache the Telegram audio file_id for an existing song."""
    client = _get_client()
    await client.execute(
        "UPDATE songs SET file_id = ? WHERE song_id = ?",
        [file_id, song_id],
    )


async def update_song_storage(
    song_id: str,
    channel_message_id: int,
    file_id: str | None = None,
) -> None:
    """Save the storage channel message_id (and optional file_id) for a song."""
    client = _get_client()
    if file_id is not None:
        await client.execute(
            "UPDATE songs SET channel_message_id = ?, file_id = ? WHERE song_id = ?",
            [channel_message_id, file_id, song_id],
        )
    else:
        await client.execute(
            "UPDATE songs SET channel_message_id = ? WHERE song_id = ?",
            [channel_message_id, song_id],
        )


async def update_song_telegraph_url(song_id: str, telegraph_url: str) -> None:
    """Cache the Telegraph lyrics URL for an existing song."""
    client = _get_client()
    await client.execute(
        "UPDATE songs SET telegraph_url = ? WHERE song_id = ?",
        [telegraph_url, song_id],
    )


# ---------------------------------------------------------------------------
# Favorites
# ---------------------------------------------------------------------------


async def add_favorite(user_id: int, song_id: str) -> bool:
    """Add a song to a user's favorites. Returns True if newly added."""
    client = _get_client()
    rs = await client.execute(
        "INSERT OR IGNORE INTO favorites (user_id, song_id) VALUES (?, ?)",
        [user_id, song_id],
    )
    return rs.rows_affected > 0


async def remove_favorite(user_id: int, song_id: str) -> bool:
    """Remove a song from a user's favorites. Returns True if removed."""
    client = _get_client()
    rs = await client.execute(
        "DELETE FROM favorites WHERE user_id = ? AND song_id = ?",
        [user_id, song_id],
    )
    return rs.rows_affected > 0


async def is_favorite(user_id: int, song_id: str) -> bool:
    """Check whether a song is in a user's favorites."""
    client = _get_client()
    rs = await client.execute(
        "SELECT 1 FROM favorites WHERE user_id = ? AND song_id = ?",
        [user_id, song_id],
    )
    return len(rs.rows) > 0


async def get_favorites(user_id: int) -> list[dict[str, Any]]:
    """Return all favorite songs for a user."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT s.song_id, s.title, s.artist, s.duration,
               s.views, s.likes, s.file_id, s.telegraph_url,
               s.channel_message_id
        FROM favorites f
        JOIN songs s ON s.song_id = f.song_id
        WHERE f.user_id = ?
        ORDER BY f.rowid DESC
        """,
        [user_id],
    )
    return [_row_to_dict(rs.columns, row) for row in rs.rows]


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


async def create_playlist(user_id: int, name: str) -> int | None:
    """Create a playlist for a user. Returns playlist_id, or None if duplicate."""
    client = _get_client()
    rs = await client.execute(
        "INSERT OR IGNORE INTO playlists (user_id, name) VALUES (?, ?)",
        [user_id, name.strip()],
    )
    if rs.rows_affected <= 0:
        return None
    return int(rs.last_insert_rowid) if rs.last_insert_rowid is not None else None


async def get_user_playlists(user_id: int) -> list[dict[str, Any]]:
    """Return all playlists owned by a user with song counts."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT p.playlist_id, p.user_id, p.name,
               COUNT(ps.song_id) AS song_count
        FROM playlists p
        LEFT JOIN playlist_songs ps ON ps.playlist_id = p.playlist_id
        WHERE p.user_id = ?
        GROUP BY p.playlist_id
        ORDER BY p.playlist_id ASC
        """,
        [user_id],
    )
    return [_row_to_dict(rs.columns, row) for row in rs.rows]


async def get_playlist(
    playlist_id: int,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    """Return a single playlist by ID (optionally scoped to user_id)."""
    client = _get_client()
    if user_id is not None:
        rs = await client.execute(
            "SELECT playlist_id, user_id, name FROM playlists "
            "WHERE playlist_id = ? AND user_id = ?",
            [playlist_id, user_id],
        )
    else:
        rs = await client.execute(
            "SELECT playlist_id, user_id, name FROM playlists "
            "WHERE playlist_id = ?",
            [playlist_id],
        )
    return _row_to_dict(rs.columns, rs.rows[0]) if rs.rows else None


async def rename_playlist(
    playlist_id: int,
    new_name: str,
    user_id: int | None = None,
) -> bool:
    """Rename a playlist. Returns True if updated, False on conflict or missing."""
    client = _get_client()
    try:
        if user_id is not None:
            rs = await client.execute(
                "UPDATE playlists SET name = ? WHERE playlist_id = ? AND user_id = ?",
                [new_name.strip(), playlist_id, user_id],
            )
        else:
            rs = await client.execute(
                "UPDATE playlists SET name = ? WHERE playlist_id = ?",
                [new_name.strip(), playlist_id],
            )
        return rs.rows_affected > 0
    except libsql_client.LibsqlError as exc:
        if "UNIQUE" in str(exc).upper() or "CONSTRAINT" in str(exc).upper():
            return False
        raise


async def delete_playlist(playlist_id: int, user_id: int | None = None) -> bool:
    """Delete a playlist and its song links explicitly (safe over stateless HTTP)."""
    client = _get_client()
    existing = await get_playlist(playlist_id, user_id=user_id)
    if not existing:
        return False

    results = await client.batch(
        [
            ("DELETE FROM playlist_songs WHERE playlist_id = ?", [playlist_id]),
            ("DELETE FROM playlists WHERE playlist_id = ?", [playlist_id]),
        ]
    )
    return results[-1].rows_affected > 0


async def add_song_to_playlist(playlist_id: int, song_id: str) -> bool:
    """Add a song to a playlist. Returns True if newly added."""
    client = _get_client()
    rs = await client.execute(
        "INSERT OR IGNORE INTO playlist_songs (playlist_id, song_id) VALUES (?, ?)",
        [playlist_id, song_id],
    )
    return rs.rows_affected > 0


async def remove_song_from_playlist(playlist_id: int, song_id: str) -> bool:
    """Remove a song from a playlist. Returns True if removed."""
    client = _get_client()
    rs = await client.execute(
        "DELETE FROM playlist_songs WHERE playlist_id = ? AND song_id = ?",
        [playlist_id, song_id],
    )
    return rs.rows_affected > 0


async def get_playlist_songs(playlist_id: int) -> list[dict[str, Any]]:
    """Return all songs in a playlist."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT s.song_id, s.title, s.artist, s.duration,
               s.views, s.likes, s.file_id, s.telegraph_url,
               s.channel_message_id
        FROM playlist_songs ps
        JOIN songs s ON s.song_id = ps.song_id
        WHERE ps.playlist_id = ?
        ORDER BY ps.rowid ASC
        """,
        [playlist_id],
    )
    return [_row_to_dict(rs.columns, row) for row in rs.rows]
