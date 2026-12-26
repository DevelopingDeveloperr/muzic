"""Entry point for the Telegram music bot."""

from __future__ import annotations

import logging
import re

from telegram import Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    BOT_TOKEN,
    BTN_FAVORITES,
    BTN_HELP,
    BTN_PLAYLISTS,
    DOWNLOAD_DIR,
    STORAGE_CHANNEL_ID,
    validate_config,
)
from database import close_db, init_db
from handlers.admin import admin_command
from handlers.broadcast import (
    broadcast_callback,
    broadcast_command,
    broadcast_message_interceptor,
    notify_pending_broadcast,
)
from handlers.commands import help_handler, start_command
from handlers.library import (
    cancel_command,
    favorites_handler,
    favorites_page_callback,
    favorites_pick_callback,
    library_noop_callback,
    playlist_add_open_callback,
    playlist_back_callback,
    playlist_delete_callback,
    playlist_delete_exit_callback,
    playlist_delete_mode_callback,
    playlist_new_callback,
    playlist_select_callback,
    playlist_song_page_callback,
    playlist_song_pick_callback,
    playlists_handler,
    toggle_favorite_callback,
)
from handlers.lyrics import lyrics_callback
from handlers.media import link_download_handler, video_audio_handler
from handlers.search import (
    search_handler,
    search_noop_callback,
    search_page_callback,
    search_pick_callback,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def cleanup_downloads_dir() -> None:
    """Remove any leftover temporary media files from downloads/."""
    if not DOWNLOAD_DIR.exists():
        return
    removed = 0
    for item in DOWNLOAD_DIR.iterdir():
        if item.is_file() and item.name != ".gitkeep":
            try:
                item.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.warning("Could not delete leftover file %s: %s", item, exc)
    if removed:
        logger.info("Cleaned up %d leftover file(s) from downloads/.", removed)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler to log unexpected exceptions and notify the user."""
    update_id = update.update_id if isinstance(update, Update) else None
    logger.error(
        "Unhandled exception while processing update_id=%s",
        update_id,
        exc_info=context.error,
    )
    if isinstance(context.error, BadRequest) and (
        "message is not modified" in str(context.error).lower()
    ):
        return

    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Something went wrong. Please try again."
            )
        except Exception:
            logger.debug("Could not send error notification to user.")


async def post_init(application: Application) -> None:
    """Run startup tasks after the application is initialized."""
    cleanup_downloads_dir()
    await init_db()
    logger.info("Database initialized successfully (Turso Cloud).")
    if STORAGE_CHANNEL_ID is not None:
        logger.info("Storage channel enabled: %s", STORAGE_CHANNEL_ID)
    else:
        logger.warning(
            "STORAGE_CHANNEL_ID is not set; using direct file_id caching."
        )
    await notify_pending_broadcast(application)


async def post_shutdown(application: Application) -> None:
    """Cleanly close the Turso client when the bot shuts down."""
    await close_db()


def build_application() -> Application:
    """Create and configure the Telegram Bot Application."""
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(120)
        .write_timeout(120)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Core commands
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_handler))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))

    # Broadcast inline callbacks (admin-only)
    application.add_handler(
        CallbackQueryHandler(broadcast_callback, pattern=r"^bc:.+$")
    )

    # Persistent Reply Keyboard buttons
    application.add_handler(
        MessageHandler(filters.Regex(f"^{re.escape(BTN_HELP)}$"), help_handler)
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(f"^{re.escape(BTN_FAVORITES)}$"), favorites_handler
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(f"^{re.escape(BTN_PLAYLISTS)}$"), playlists_handler
        )
    )

    # Search callbacks (pagination & numbered track buttons)
    application.add_handler(
        CallbackQueryHandler(search_page_callback, pattern=r"^search_page:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(search_pick_callback, pattern=r"^search_pick:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(search_noop_callback, pattern=r"^search_noop$")
    )

    # Favorites & Playlists callbacks
    application.add_handler(
        CallbackQueryHandler(toggle_favorite_callback, pattern=r"^fav:.+$")
    )
    application.add_handler(
        CallbackQueryHandler(favorites_page_callback, pattern=r"^fav_page:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(favorites_pick_callback, pattern=r"^fav_pick:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_add_open_callback, pattern=r"^pl_add:.+$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_select_callback, pattern=r"^pl_sel:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_new_callback, pattern=r"^pl_new$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_delete_mode_callback, pattern=r"^pl_del_mode$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_delete_exit_callback, pattern=r"^pl_del_exit$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_delete_callback, pattern=r"^pl_del:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_back_callback, pattern=r"^pl_back$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_song_page_callback, pattern=r"^pl_song_page:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(playlist_song_pick_callback, pattern=r"^pl_song_pick:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(library_noop_callback, pattern=r"^lib_noop$")
    )

    # Lyrics callback (LRCLIB + Telegraph Instant View)
    application.add_handler(
        CallbackQueryHandler(lyrics_callback, pattern=r"^lyrics:.+$")
    )

    # Incoming/forwarded video audio extraction
    application.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.VIDEO, video_audio_handler)
    )

    # URL downloads and plain-text song search
    url_filter = (
        filters.Entity("url")
        | filters.Entity("text_link")
        | filters.Regex(r"(?i)\b(?:https?://|www\.)")
    )
    menu_filter = filters.Regex(
        f"^({'|'.join(re.escape(b) for b in (BTN_HELP, BTN_FAVORITES, BTN_PLAYLISTS))})$"
    )
    # High-priority interceptor for active admin /broadcast draft input
    application.add_handler(
        MessageHandler(
            filters.ALL & ~filters.COMMAND & ~menu_filter,
            broadcast_message_interceptor,
        ),
        group=-1,
    )
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & url_filter & ~menu_filter,
            link_download_handler,
        )
    )
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~url_filter & ~menu_filter,
            search_handler,
        )
    )

    application.add_error_handler(error_handler)

    return application


def main() -> None:
    """Validate configuration and start polling."""
    validate_config()
    application = build_application()
    logger.info("Starting Telegram music bot polling...")
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        cleanup_downloads_dir()


if __name__ == "__main__":
    main()
