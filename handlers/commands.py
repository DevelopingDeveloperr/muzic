"""Handlers for /start, /help, and the persistent Help button."""

from __future__ import annotations

from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import BTN_FAVORITES, BTN_HELP, BTN_PLAYLISTS
from database import register_user

_SEP = "────────"

WELCOME_TEXT = (
    "<b>♫ Welcome to Muzic</b>\n"
    "Your music, all in one place.\n"
    f"{_SEP}\n"
    "<b>Get started</b>\n"
    "🔎 <b>Search &amp; Play</b>\n"
    "Type any song name.\n\n"
    "🔗 <b>Download Audio</b>\n"
    "Paste any music link\n\n"
    "🎬 <b>Video to Audio</b>\n"
    "Send or forward a video.\n"
    f"{_SEP}\n"
    "<b>Try it now: Send a song name below ↓</b>"
)

_HELP_SEP = _SEP

HELP_TEXT = (
    "<b>♫ Muzic — Quick Guide</b>\n\n"
    "<b>01 · Search &amp; Play</b>\n"
    "Send a song name, select a result number and start listening.\n"
    f"{_HELP_SEP}\n"
    "<b>02 · Download Audio</b>\n"
    "Send a supported music link to retrieve its audio.\n"
    f"{_HELP_SEP}\n"
    "<b>03 · Video to Audio</b>\n"
    "Send or forward a video to extract its audio as MP3.\n"
    f"{_HELP_SEP}\n"
    "<b>04 · Favorites</b>\n"
    "Tap the ♥ button on a song to save it. Access saved songs anytime through Favorites.\n"
    f"{_HELP_SEP}\n"
    "<b>05 · Playlists</b>\n"
    "Create playlists, add songs, view collections or delete playlists.\n"
    f"{_HELP_SEP}\n"
    "<b>06 · Lyrics</b>\n"
    "Tap Lyrics on a song to open its lyrics.\n\n"
    "<b>Need help?</b>\n"
    "Use the Support option in the bot menu."
)


def get_main_keyboard() -> ReplyKeyboardMarkup:
    """Return the persistent Reply Keyboard (Favorites & Playlists on row 1, Help below)."""
    keyboard = [
        [
            KeyboardButton(BTN_FAVORITES),
            KeyboardButton(BTN_PLAYLISTS),
        ],
        [
            KeyboardButton(BTN_HELP),
        ],
    ]
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        is_persistent=True,
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start by sending a welcome message and persistent keyboard."""
    context.user_data.pop("awaiting_playlist_name", None)
    user = update.effective_user
    if user:
        await register_user(user.id)

    if update.message:
        await update.message.reply_text(
            WELCOME_TEXT,
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_keyboard(),
        )


async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /help and the persistent Help button."""
    context.user_data.pop("awaiting_playlist_name", None)
    if update.message:
        await update.message.reply_text(
            HELP_TEXT,
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_keyboard(),
        )
