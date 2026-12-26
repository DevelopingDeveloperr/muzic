"""Admin-only /admin analytics dashboard command."""

from __future__ import annotations

from datetime import datetime, timezone

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from database import get_admin_stats
from handlers.broadcast import is_admin


def format_admin_dashboard(stats: dict[str, int], updated_at: str | None = None) -> str:
    """Render the compact /admin analytics message."""
    timestamp = updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "<b>🎵 Muzic — Admin Analytics</b>\n\n"
        "<b>👥 USERS</b>\n"
        f"Total users: {stats['total_users']}\n"
        f"Active (24H): {stats['active_24h']}\n"
        f"Active (7D): {stats['active_7d']}\n"
        f"New today: {stats['new_today']}\n"
        f"New (7D): {stats['new_7d']}\n"
        f"Inactive (30D): {stats['inactive_30d']}\n"
        f"Returning (7D): {stats['returning_7d']}\n\n"
        "<b>🎧 SONG REQUESTS</b>\n"
        f"Total requests: {stats['total_requests']}\n"
        f"Search: {stats['search_requests']}\n"
        f"Link: {stats['link_requests']}\n"
        f"Video: {stats['video_requests']}\n"
        f"Successful: {stats['successful_requests']}\n"
        f"Failed: {stats['failed_requests']}\n\n"
        "<b>❤️ ENGAGEMENT</b>\n"
        f"Favorites saved: {stats['favorites_saved']}\n"
        f"Playlists created: {stats['playlists_created']}\n"
        f"Songs added to playlists: {stats['playlist_songs']}\n"
        f"Lyrics requests: {stats['lyrics_requests']}\n\n"
        "<b>📈 GROWTH</b>\n"
        f"New users today: {stats['new_today']}\n"
        f"New users (7D): {stats['new_7d']}\n"
        f"New users (30D): {stats['new_30d']}\n"
        f"Requests today: {stats['requests_today']}\n"
        f"Requests (7D): {stats['requests_7d']}\n"
        f"Requests (30D): {stats['requests_30d']}\n\n"
        f"Last updated: {timestamp}"
    )


async def admin_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Display database-aggregated analytics strictly to authorized admins."""
    user = update.effective_user
    message = update.message
    if not user or not message:
        return

    if not is_admin(user.id):
        await message.reply_text("You are not authorized to use this command.")
        return

    stats = await get_admin_stats()
    await message.reply_text(
        format_admin_dashboard(stats),
        parse_mode=ParseMode.HTML,
    )
