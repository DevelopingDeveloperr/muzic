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
            """
            CREATE TABLE IF NOT EXISTS broadcasts (
                broadcast_id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                source_chat_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                buttons_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'running',
                total_users INTEGER NOT NULL DEFAULT 0,
                sent_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                last_user_id INTEGER NOT NULL DEFAULT 0,
                progress_chat_id INTEGER,
                progress_message_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS broadcast_failures (
                broadcast_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                error_code TEXT NOT NULL,
                retryable INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (broadcast_id, user_id),
                FOREIGN KEY (broadcast_id) REFERENCES broadcasts (broadcast_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS daily_stats (
                stat_date TEXT PRIMARY KEY,
                search_requests INTEGER NOT NULL DEFAULT 0,
                link_requests INTEGER NOT NULL DEFAULT 0,
                video_requests INTEGER NOT NULL DEFAULT 0,
                successful_requests INTEGER NOT NULL DEFAULT 0,
                failed_requests INTEGER NOT NULL DEFAULT 0,
                lyrics_requests INTEGER NOT NULL DEFAULT 0
            )
            """,
        ]
    )

    # Safe check in case an existing Turso songs table lacks channel_message_id
    info = await client.execute("PRAGMA table_info(songs);")
    columns = {row[1] for row in info.rows}
    if "channel_message_id" not in columns:
        await client.execute("ALTER TABLE songs ADD COLUMN channel_message_id INTEGER;")

    # Safe check in case an existing Turso users table lacks last_active_at
    u_info = await client.execute("PRAGMA table_info(users);")
    u_columns = {row[1] for row in u_info.rows}
    if "last_active_at" not in u_columns:
        await client.execute("ALTER TABLE users ADD COLUMN last_active_at TIMESTAMP;")


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def register_user(user_id: int) -> bool:
    """Register a new user and create the 3 default playlists.

    Returns True if the user was newly created, False if already registered.
    """
    client = _get_client()
    rs = await client.execute(
        "INSERT OR IGNORE INTO users (user_id, last_active_at) VALUES (?, CURRENT_TIMESTAMP)",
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


# ---------------------------------------------------------------------------
# Broadcasts
# ---------------------------------------------------------------------------


async def count_users() -> int:
    """Return total number of registered users."""
    client = _get_client()
    rs = await client.execute("SELECT COUNT(*) FROM users")
    return int(rs.rows[0][0]) if rs.rows else 0


async def fetch_users_batch(after_user_id: int = 0, limit: int = 50) -> list[int]:
    """Fetch the next batch of registered user IDs using keyset pagination."""
    client = _get_client()
    rs = await client.execute(
        "SELECT user_id FROM users WHERE user_id > ? ORDER BY user_id ASC LIMIT ?",
        [after_user_id, limit],
    )
    return [int(row[0]) for row in rs.rows]


async def create_broadcast(
    *,
    admin_id: int,
    source_chat_id: int,
    source_message_id: int,
    buttons_json: str,
    total_users: int,
) -> int:
    """Insert a new broadcast campaign record with status='running'."""
    client = _get_client()
    rs = await client.execute(
        """
        INSERT INTO broadcasts (
            admin_id, source_chat_id, source_message_id, buttons_json,
            status, total_users, sent_count, failed_count, last_user_id
        )
        VALUES (?, ?, ?, ?, 'running', ?, 0, 0, 0)
        """,
        [admin_id, source_chat_id, source_message_id, buttons_json, total_users],
    )
    return int(rs.last_insert_rowid)


async def get_broadcast(broadcast_id: int) -> dict[str, Any] | None:
    """Return a single broadcast record by ID."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT broadcast_id, admin_id, source_chat_id, source_message_id,
               buttons_json, status, total_users, sent_count, failed_count,
               last_user_id, progress_chat_id, progress_message_id,
               created_at, updated_at
        FROM broadcasts
        WHERE broadcast_id = ?
        """,
        [broadcast_id],
    )
    return _row_to_dict(rs.columns, rs.rows[0]) if rs.rows else None


async def get_active_broadcast() -> dict[str, Any] | None:
    """Return the currently running broadcast campaign, if any."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT broadcast_id, admin_id, source_chat_id, source_message_id,
               buttons_json, status, total_users, sent_count, failed_count,
               last_user_id, progress_chat_id, progress_message_id,
               created_at, updated_at
        FROM broadcasts
        WHERE status = 'running'
        ORDER BY broadcast_id DESC
        LIMIT 1
        """
    )
    return _row_to_dict(rs.columns, rs.rows[0]) if rs.rows else None


async def update_broadcast_progress(
    broadcast_id: int,
    *,
    last_user_id: int,
    sent_count: int,
    failed_count: int,
    progress_chat_id: int | None = None,
    progress_message_id: int | None = None,
    status: str | None = None,
) -> None:
    """Persist campaign progress checkpoint after a batch (minimal writes)."""
    client = _get_client()
    fields = [
        "last_user_id = ?",
        "sent_count = ?",
        "failed_count = ?",
        "updated_at = CURRENT_TIMESTAMP",
    ]
    params: list[Any] = [last_user_id, sent_count, failed_count]

    if progress_chat_id is not None:
        fields.append("progress_chat_id = ?")
        params.append(progress_chat_id)
    if progress_message_id is not None:
        fields.append("progress_message_id = ?")
        params.append(progress_message_id)
    if status is not None:
        fields.append("status = ?")
        params.append(status)

    params.append(broadcast_id)
    await client.execute(
        f"UPDATE broadcasts SET {', '.join(fields)} WHERE broadcast_id = ?",
        params,
    )


async def record_broadcast_failures(
    broadcast_id: int,
    failures: list[tuple[int, str, bool]],
) -> None:
    """Batch-insert failed delivery rows for a broadcast."""
    if not failures:
        return
    client = _get_client()
    await client.batch(
        [
            (
                """
                INSERT INTO broadcast_failures (broadcast_id, user_id, error_code, retryable, attempts)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(broadcast_id, user_id) DO UPDATE SET
                    error_code = excluded.error_code,
                    retryable = excluded.retryable,
                    attempts = broadcast_failures.attempts + 1
                """,
                [broadcast_id, uid, code, 1 if retryable else 0],
            )
            for uid, code, retryable in failures
        ]
    )


async def fetch_retryable_failures_batch(
    broadcast_id: int,
    after_user_id: int = 0,
    limit: int = 25,
) -> list[int]:
    """Fetch retryable failed user IDs in small cursor batches."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT user_id
        FROM broadcast_failures
        WHERE broadcast_id = ? AND retryable = 1 AND user_id > ?
        ORDER BY user_id ASC
        LIMIT ?
        """,
        [broadcast_id, after_user_id, limit],
    )
    return [int(row[0]) for row in rs.rows]


async def delete_broadcast_failures(broadcast_id: int, user_ids: list[int]) -> None:
    """Batch-delete failure rows for users whose retry succeeded."""
    if not user_ids:
        return
    client = _get_client()
    await client.batch(
        [
            (
                "DELETE FROM broadcast_failures WHERE broadcast_id = ? AND user_id = ?",
                [broadcast_id, uid],
            )
            for uid in user_ids
        ]
    )


async def get_failure_breakdown(broadcast_id: int) -> dict[str, int]:
    """Return aggregate counts of recorded failures by category plus retryable count."""
    client = _get_client()
    rs = await client.execute(
        """
        SELECT error_code, retryable, COUNT(*) AS cnt
        FROM broadcast_failures
        WHERE broadcast_id = ?
        GROUP BY error_code, retryable
        """,
        [broadcast_id],
    )
    counts: dict[str, int] = {"retryable": 0}
    for code, retryable, cnt in rs.rows:
        counts[str(code)] = counts.get(str(code), 0) + int(cnt)
        if int(retryable) == 1:
            counts["retryable"] += int(cnt)
    return counts


# ---------------------------------------------------------------------------
# Lightweight Admin Analytics (single-row-per-day counters + DB aggregation)
# ---------------------------------------------------------------------------

_ALLOWED_STAT_COLUMNS: frozenset[str] = frozenset(
    {
        "search_requests",
        "link_requests",
        "video_requests",
        "successful_requests",
        "failed_requests",
        "lyrics_requests",
    }
)


async def record_user_activity(user_id: int) -> None:
    """Update last_active_at for an existing user on meaningful requests only."""
    client = _get_client()
    await client.execute(
        "UPDATE users SET last_active_at = CURRENT_TIMESTAMP WHERE user_id = ?",
        [user_id],
    )


async def increment_stat(column: str) -> None:
    """Atomically increment a single daily counter column in daily_stats."""
    if column not in _ALLOWED_STAT_COLUMNS:
        raise ValueError(f"Unsupported stat column: {column}")
    client = _get_client()
    await client.execute(
        f"""
        INSERT INTO daily_stats (stat_date, {column})
        VALUES (date('now'), 1)
        ON CONFLICT(stat_date) DO UPDATE SET {column} = {column} + 1
        """
    )


async def get_admin_stats() -> dict[str, int]:
    """Compute all /admin analytics via SQL aggregation (never loads rows into RAM)."""
    client = _get_client()
    results = await client.batch(
        [
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(CASE WHEN COALESCE(last_active_at, created_at) >= datetime('now', '-1 day') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN COALESCE(last_active_at, created_at) >= datetime('now', '-7 days') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN date(created_at) = date('now') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN created_at >= datetime('now', '-7 days') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN created_at >= datetime('now', '-30 days') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN COALESCE(last_active_at, created_at) < datetime('now', '-30 days') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN COALESCE(last_active_at, created_at) >= datetime('now', '-7 days') AND created_at < datetime('now', '-7 days') THEN 1 ELSE 0 END), 0)
            FROM users
            """,
            """
            SELECT
                COALESCE(SUM(search_requests), 0),
                COALESCE(SUM(link_requests), 0),
                COALESCE(SUM(video_requests), 0),
                COALESCE(SUM(successful_requests), 0),
                COALESCE(SUM(failed_requests), 0),
                COALESCE(SUM(lyrics_requests), 0),
                COALESCE(SUM(CASE WHEN stat_date = date('now') THEN search_requests + link_requests + video_requests ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN stat_date >= date('now', '-6 days') THEN search_requests + link_requests + video_requests ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN stat_date >= date('now', '-29 days') THEN search_requests + link_requests + video_requests ELSE 0 END), 0)
            FROM daily_stats
            """,
            "SELECT COUNT(*) FROM favorites",
            "SELECT COUNT(*) FROM playlists",
            "SELECT COUNT(*) FROM playlist_songs",
        ]
    )

    u_row = results[0].rows[0] if results[0].rows else (0,) * 8
    s_row = results[1].rows[0] if results[1].rows else (0,) * 9
    fav_count = int(results[2].rows[0][0]) if results[2].rows else 0
    pl_count = int(results[3].rows[0][0]) if results[3].rows else 0
    pl_songs_count = int(results[4].rows[0][0]) if results[4].rows else 0

    search_req = int(s_row[0] or 0)
    link_req = int(s_row[1] or 0)
    video_req = int(s_row[2] or 0)

    return {
        "total_users": int(u_row[0] or 0),
        "active_24h": int(u_row[1] or 0),
        "active_7d": int(u_row[2] or 0),
        "new_today": int(u_row[3] or 0),
        "new_7d": int(u_row[4] or 0),
        "new_30d": int(u_row[5] or 0),
        "inactive_30d": int(u_row[6] or 0),
        "returning_7d": int(u_row[7] or 0),
        "total_requests": search_req + link_req + video_req,
        "search_requests": search_req,
        "link_requests": link_req,
        "video_requests": video_req,
        "successful_requests": int(s_row[3] or 0),
        "failed_requests": int(s_row[4] or 0),
        "lyrics_requests": int(s_row[5] or 0),
        "requests_today": int(s_row[6] or 0),
        "requests_7d": int(s_row[7] or 0),
        "requests_30d": int(s_row[8] or 0),
        "favorites_saved": fav_count,
        "playlists_created": pl_count,
        "playlist_songs": pl_songs_count,
    }
