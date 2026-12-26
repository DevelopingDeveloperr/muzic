"""Handlers for lyrics lookup and Telegraph Instant View button updates."""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from database import get_song, increment_stat, record_user_activity, update_song_telegraph_url
from services.lyrics_service import fetch_lyrics, publish_lyrics_page

logger = logging.getLogger(__name__)


def _replace_lyrics_button_with_url(
    markup: InlineKeyboardMarkup,
    song_id: str,
    telegraph_url: str,
) -> InlineKeyboardMarkup:
    """Replace the Lyrics callback button with a direct Telegraph URL button."""
    new_rows: list[list[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        new_row: list[InlineKeyboardButton] = []
        for btn in row:
            if btn.callback_data == f"lyrics:{song_id}":
                new_row.append(InlineKeyboardButton("♫ Lyrics", url=telegraph_url))
            else:
                new_row.append(btn)
        new_rows.append(new_row)
    return InlineKeyboardMarkup(new_rows)


async def lyrics_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Fetch lyrics (or load cached Telegraph URL) and turn Lyrics into a URL button."""
    query = update.callback_query
    if not query or not query.data:
        return

    song_id = query.data.split(":", 1)[1]
    song = await get_song(song_id)
    if not song:
        await query.answer("Song not found in database.", show_alert=True)
        return

    user = update.effective_user
    if user:
        await record_user_activity(user.id)
    await increment_stat("lyrics_requests")

    telegraph_url = song.get("telegraph_url")
    if not telegraph_url:
        title = song.get("title") or ""
        artist = song.get("artist") or ""

        lyrics = await fetch_lyrics(title=title, artist=artist)
        if not lyrics:
            await query.answer("Lyrics not found.")
            return

        page_title = (
            f"{artist} - {title}"
            if artist and artist.lower() not in {"unknown", "extracted audio"}
            else title
        )
        try:
            telegraph_url = await publish_lyrics_page(
                title=page_title,
                lyrics=lyrics,
            )
        except Exception:
            logger.exception("Failed to publish Telegraph lyrics for %s", song_id)
            await query.answer("Failed to create lyrics page.")
            return

        await update_song_telegraph_url(song_id, telegraph_url)

    if query.message and query.message.reply_markup:
        new_markup = _replace_lyrics_button_with_url(
            query.message.reply_markup,
            song_id=song_id,
            telegraph_url=telegraph_url,
        )
        try:
            await query.edit_message_reply_markup(reply_markup=new_markup)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    await query.answer("Lyrics ready! Tap Lyrics to open.")
