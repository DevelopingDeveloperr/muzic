"""Handlers for Favorites and Playlists library management."""

from __future__ import annotations

import html
import logging
import math
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from database import (
    add_favorite,
    add_song_to_playlist,
    create_playlist,
    delete_playlist,
    get_favorites,
    get_playlist,
    get_playlist_songs,
    get_song,
    get_user_playlists,
    is_favorite,
    register_user,
    remove_favorite,
)
from handlers.media import send_or_cache_track

logger = logging.getLogger(__name__)

MAX_PLAYLIST_NAME_LEN = 50
PAGE_SIZE = 10

USER_DATA_FAV_RESULTS = "fav_results"
USER_DATA_PL_VIEW_ID = "pl_view_id"
USER_DATA_PL_VIEW_NAME = "pl_view_name"
USER_DATA_PL_VIEW_RESULTS = "pl_view_results"
USER_DATA_PL_MENUS = "pl_menus"
USER_DATA_AWAITING_PL_NAME = "awaiting_playlist_name"


def _get_menu_store(context: ContextTypes.DEFAULT_TYPE) -> dict[tuple[int, int], dict[str, Any]]:
    store = context.user_data.setdefault(USER_DATA_PL_MENUS, {})
    return store


def _clear_pending_playlist(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(USER_DATA_AWAITING_PL_NAME, None)


def _format_song_count(count: int) -> str:
    """Format song counts with correct singular/plural phrasing."""
    if count == 0:
        return "empty"
    return "1 song" if count == 1 else f"{count} songs"


def render_playlist_menu(
    playlists: list[dict[str, Any]],
    *,
    mode: str = "browse",
    delete_mode: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render the inline playlist menu for add, browse, or delete mode."""
    if delete_mode:
        if playlists:
            header = (
                "<b>Delete Mode</b>\n"
                "<blockquote>Tap any playlist below to delete it permanently.</blockquote>"
            )
        else:
            header = "<b>Delete Mode</b>\n<i>No playlists left to delete.</i>"
    elif mode == "add":
        header = (
            "<b>♫ Add to Playlist</b>\n<i>Choose a playlist for this song:</i>"
            if playlists
            else "<b>♫ Add to Playlist</b>\n<i>No playlists yet. Tap ＋ Create Playlist below.</i>"
        )
    else:
        header = (
            "<b>♫ Your Playlists</b>"
            if playlists
            else "<b>♫ Your Playlists</b>\n<i>No playlists yet. Tap ＋ Create Playlist below.</i>"
        )

    rows: list[list[InlineKeyboardButton]] = []
    for pl in playlists:
        name = pl["name"]
        count = int(pl.get("song_count", 0))
        pid = pl["playlist_id"]
        count_text = _format_song_count(count)
        if delete_mode:
            label = f"🗑 {name} · {count_text}"
            cb = f"pl_del:{pid}"
        else:
            label = f"{name} · {count_text}"
            cb = f"pl_sel:{pid}"
        rows.append([InlineKeyboardButton(label, callback_data=cb)])

    if delete_mode:
        rows.append([InlineKeyboardButton("Done / Cancel", callback_data="pl_del_exit")])
    elif mode == "add":
        rows.append([InlineKeyboardButton("＋ Create Playlist", callback_data="pl_new")])
    else:
        rows.append(
            [
                InlineKeyboardButton("＋ Create Playlist", callback_data="pl_new"),
                InlineKeyboardButton("🗑 Delete Playlist", callback_data="pl_del_mode"),
            ]
        )

    return header, InlineKeyboardMarkup(rows)


async def _safe_edit_text(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    try:
        await message.edit_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


# ---------------------------------------------------------------------------
# 1. Favorite toggle button under audio messages (♡ <-> ♥)
# ---------------------------------------------------------------------------


async def toggle_favorite_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Toggle a song in the user's favorites and update the ♡/♥ button in place."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    song_id = query.data.split(":", 1)[1]
    await register_user(user.id)

    song = await get_song(song_id)
    if not song:
        await query.answer("Song not found in database.", show_alert=True)
        return

    if await is_favorite(user.id, song_id):
        await remove_favorite(user.id, song_id)
        now_fav = False
        toast = "Removed from Favorites"
    else:
        await add_favorite(user.id, song_id)
        now_fav = True
        toast = "Added to Favorites"

    # Update only the fav button while preserving 2-button or 3-button rows
    if query.message and query.message.reply_markup:
        new_rows: list[list[InlineKeyboardButton]] = []
        for row in query.message.reply_markup.inline_keyboard:
            new_row: list[InlineKeyboardButton] = []
            for btn in row:
                if btn.callback_data == f"fav:{song_id}":
                    new_row.append(
                        InlineKeyboardButton(
                            "♥ Favorited" if now_fav else "♡ Favorite",
                            callback_data=btn.callback_data,
                        )
                    )
                else:
                    new_row.append(btn)
            new_rows.append(new_row)

        try:
            await query.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup(new_rows)
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    await query.answer(toast)


# ---------------------------------------------------------------------------
# 2. Favorites list (same 10-per-page format + 1–10 numbered buttons as search)
# ---------------------------------------------------------------------------


async def favorites_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Display saved favorite songs in a paginated 10-per-page list."""
    from handlers.search import render_search_page

    message = update.message
    user = update.effective_user
    if not message or not user:
        return

    _clear_pending_playlist(context)
    await register_user(user.id)

    favorites = await get_favorites(user.id)
    if not favorites:
        await message.reply_text(
            "<b>♥ Your Favorites</b>\n<i>No saved songs yet. Tap ♡ under any song to save it.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    context.user_data[USER_DATA_FAV_RESULTS] = favorites
    text, markup = render_search_page(
        favorites,
        page=0,
        pick_prefix="fav_pick",
        page_prefix="fav_page",
        noop_data="lib_noop",
        header=f"♥ Your Favorites ({_format_song_count(len(favorites))})",
        clean_names=True,
    )
    await message.reply_text(
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def favorites_page_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Paginate the Favorites list in place."""
    from handlers.search import render_search_page

    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    favorites: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_FAV_RESULTS)
    if not favorites:
        favorites = await get_favorites(user.id)
        context.user_data[USER_DATA_FAV_RESULTS] = favorites

    if not favorites:
        await query.answer("No favorite songs yet.", show_alert=True)
        return

    try:
        target_page = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    total_pages = max(1, math.ceil(len(favorites) / PAGE_SIZE))
    target_page = max(0, min(target_page, total_pages - 1))

    text, markup = render_search_page(
        favorites,
        page=target_page,
        pick_prefix="fav_pick",
        page_prefix="fav_page",
        noop_data="lib_noop",
        header=f"♥ Your Favorites ({_format_song_count(len(favorites))})",
        clean_names=True,
    )
    if query.message:
        await _safe_edit_text(query.message, text, markup)
    await query.answer()


async def favorites_pick_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Send a song selected from the Favorites list."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    favorites: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_FAV_RESULTS)
    if not favorites:
        favorites = await get_favorites(user.id)
        context.user_data[USER_DATA_FAV_RESULTS] = favorites

    try:
        index = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    if not (0 <= index < len(favorites)):
        await query.answer("Invalid selection.", show_alert=True)
        return

    track = favorites[index]
    await query.answer(f"Sending: {track['title']}")
    if query.message:
        await send_or_cache_track(
            message=query.message,
            user_id=user.id,
            song_id=track["song_id"],
            bot=context.bot,
        )


# ---------------------------------------------------------------------------
# 3 & 4. Playlists menu (add mode from + Playlist, browse mode from menu button)
# ---------------------------------------------------------------------------


async def playlists_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Open the user's playlist menu in browse mode."""
    message = update.message
    user = update.effective_user
    if not message or not user:
        return

    _clear_pending_playlist(context)
    await register_user(user.id)

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(playlists, mode="browse", delete_mode=False)
    sent = await message.reply_text(
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )

    store = _get_menu_store(context)
    store[(sent.chat_id, sent.message_id)] = {
        "mode": "browse",
        "song_id": None,
        "delete_mode": False,
    }


async def playlist_add_open_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Open the playlist menu in add mode from a song's + Playlist button."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    song_id = query.data.split(":", 1)[1]
    await register_user(user.id)

    song = await get_song(song_id)
    if not song:
        await query.answer("Song not found in database.", show_alert=True)
        return

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(playlists, mode="add", delete_mode=False)

    await query.answer()
    if query.message:
        sent = await query.message.reply_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        store = _get_menu_store(context)
        store[(sent.chat_id, sent.message_id)] = {
            "mode": "add",
            "song_id": song_id,
            "delete_mode": False,
        }


async def playlist_select_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handle tapping a playlist button (adds song in add mode, opens songs in browse mode)."""
    from handlers.search import render_search_page

    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user or not query.message:
        return

    try:
        playlist_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    playlist = await get_playlist(playlist_id, user_id=user.id)
    if not playlist:
        await query.answer("Playlist not found.", show_alert=True)
        return

    store = _get_menu_store(context)
    state = store.get(
        (query.message.chat_id, query.message.message_id),
        {"mode": "browse", "song_id": None, "delete_mode": False},
    )

    if state.get("mode") == "add" and state.get("song_id"):
        song_id = state["song_id"]
        added = await add_song_to_playlist(playlist_id, song_id)
        toast = (
            f"Added to {playlist['name']}"
            if added
            else f"Already in {playlist['name']}"
        )
        store.pop((query.message.chat_id, query.message.message_id), None)
        try:
            await query.message.delete()
        except BadRequest:
            pass
        await query.answer(toast)
        return

    # Browse mode: display playlist songs in 10-per-page list
    songs = await get_playlist_songs(playlist_id)
    if not songs:
        await query.answer(f"{playlist['name']} is empty.")
        return

    context.user_data[USER_DATA_PL_VIEW_ID] = playlist_id
    context.user_data[USER_DATA_PL_VIEW_NAME] = playlist["name"]
    context.user_data[USER_DATA_PL_VIEW_RESULTS] = songs

    text, markup = render_search_page(
        songs,
        page=0,
        pick_prefix="pl_song_pick",
        page_prefix="pl_song_page",
        noop_data="lib_noop",
        header=f"♫ {playlist['name']} ({_format_song_count(len(songs))})",
        extra_rows=[[InlineKeyboardButton("← Back to Playlists", callback_data="pl_back")]],
        clean_names=True,
    )
    await _safe_edit_text(query.message, text, markup)
    await query.answer()


async def playlist_back_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Return from a playlist's song list to the playlist browse menu."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.message:
        return

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(playlists, mode="browse", delete_mode=False)
    await _safe_edit_text(query.message, text, markup)

    store = _get_menu_store(context)
    store[(query.message.chat_id, query.message.message_id)] = {
        "mode": "browse",
        "song_id": None,
        "delete_mode": False,
    }
    await query.answer()


async def playlist_song_page_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Paginate songs inside an opened playlist."""
    from handlers.search import render_search_page

    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user or not query.message:
        return

    playlist_id = context.user_data.get(USER_DATA_PL_VIEW_ID)
    playlist_name = context.user_data.get(USER_DATA_PL_VIEW_NAME) or "Playlist"
    songs: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_PL_VIEW_RESULTS)

    if not songs and playlist_id is not None:
        songs = await get_playlist_songs(playlist_id)
        context.user_data[USER_DATA_PL_VIEW_RESULTS] = songs

    if not songs:
        await query.answer("Playlist view expired. Open Playlists again.", show_alert=True)
        return

    try:
        target_page = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    total_pages = max(1, math.ceil(len(songs) / PAGE_SIZE))
    target_page = max(0, min(target_page, total_pages - 1))

    text, markup = render_search_page(
        songs,
        page=target_page,
        pick_prefix="pl_song_pick",
        page_prefix="pl_song_page",
        noop_data="lib_noop",
        header=f"♫ {playlist_name} ({_format_song_count(len(songs))})",
        extra_rows=[[InlineKeyboardButton("← Back to Playlists", callback_data="pl_back")]],
        clean_names=True,
    )
    await _safe_edit_text(query.message, text, markup)
    await query.answer()


async def playlist_song_pick_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Send a song selected from inside a playlist."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    playlist_id = context.user_data.get(USER_DATA_PL_VIEW_ID)
    songs: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_PL_VIEW_RESULTS)
    if not songs and playlist_id is not None:
        songs = await get_playlist_songs(playlist_id)
        context.user_data[USER_DATA_PL_VIEW_RESULTS] = songs

    if not songs:
        await query.answer("Playlist view expired. Open Playlists again.", show_alert=True)
        return

    try:
        index = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    if not (0 <= index < len(songs)):
        await query.answer("Invalid selection.", show_alert=True)
        return

    track = songs[index]
    await query.answer(f"Sending: {track['title']}")
    if query.message:
        await send_or_cache_track(
            message=query.message,
            user_id=user.id,
            song_id=track["song_id"],
            bot=context.bot,
        )


# ---------------------------------------------------------------------------
# 5. + Add Playlist (awaits next plain-text message as the playlist name)
# ---------------------------------------------------------------------------


async def playlist_new_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Prompt the user for a new playlist name."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.message:
        return

    store = _get_menu_store(context)
    state = store.get(
        (query.message.chat_id, query.message.message_id),
        {"mode": "browse", "song_id": None, "delete_mode": False},
    )

    context.user_data[USER_DATA_AWAITING_PL_NAME] = {
        "chat_id": query.message.chat_id,
        "message_id": query.message.message_id,
        "mode": state.get("mode", "browse"),
        "song_id": state.get("song_id"),
    }

    await query.answer()
    await query.message.reply_text(
        "Send the name for your new playlist (or /cancel to cancel)."
    )


async def consume_pending_playlist_name(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """If awaiting a new playlist name, save it and refresh the playlist menu.

    Returns True when the message was consumed as playlist name input.
    """
    pending: dict[str, Any] | None = context.user_data.get(USER_DATA_AWAITING_PL_NAME)
    if not pending:
        return False

    message = update.message
    user = update.effective_user
    if not message or not message.text or not user:
        return False

    name = message.text.strip()
    if not name or len(name) > MAX_PLAYLIST_NAME_LEN:
        await message.reply_text(
            f"Please send a valid playlist name (1–{MAX_PLAYLIST_NAME_LEN} characters), or /cancel."
        )
        return True

    await register_user(user.id)
    new_id = await create_playlist(user.id, name)
    if new_id is None:
        await message.reply_text(
            f"A playlist named '{name}' already exists. Try another name, or /cancel."
        )
        return True

    _clear_pending_playlist(context)

    playlists = await get_user_playlists(user.id)
    mode = pending.get("mode", "browse")
    song_id = pending.get("song_id")
    text, markup = render_playlist_menu(playlists, mode=mode, delete_mode=False)

    await message.reply_text(
        f"Created playlist: <b>{html.escape(name)}</b>",
        parse_mode=ParseMode.HTML,
    )

    menu_chat_id = pending.get("chat_id")
    menu_msg_id = pending.get("message_id")
    refreshed = False
    if menu_chat_id is not None and menu_msg_id is not None:
        try:
            await context.bot.edit_message_text(
                chat_id=menu_chat_id,
                message_id=menu_msg_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            refreshed = True
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                refreshed = True
            else:
                logger.warning("Could not refresh playlist menu in place: %s", exc)

    if not refreshed:
        sent = await message.reply_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        store = _get_menu_store(context)
        store[(sent.chat_id, sent.message_id)] = {
            "mode": mode,
            "song_id": song_id,
            "delete_mode": False,
        }

    return True


async def cancel_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Cancel any pending text prompt (e.g., creating a playlist or broadcast)."""
    cancelled_pl = context.user_data.pop(USER_DATA_AWAITING_PL_NAME, None) is not None
    cancelled_bc = context.user_data.pop("broadcast_draft", None) is not None
    if cancelled_pl or cancelled_bc:
        if update.message:
            await update.message.reply_text("Cancelled.")
    elif update.message:
        await update.message.reply_text("Nothing to cancel.")


# ---------------------------------------------------------------------------
# 6. Delete Mode
# ---------------------------------------------------------------------------


async def playlist_delete_mode_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Enter Delete Mode on the playlist menu."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.message:
        return

    store = _get_menu_store(context)
    key = (query.message.chat_id, query.message.message_id)
    state = store.setdefault(key, {"mode": "browse", "song_id": None, "delete_mode": False})
    state["delete_mode"] = True

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(
        playlists,
        mode=state.get("mode", "browse"),
        delete_mode=True,
    )
    await _safe_edit_text(query.message, text, markup)
    await query.answer("Delete Mode enabled")


async def playlist_delete_exit_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Exit Delete Mode and restore the normal playlist menu."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.message:
        return

    store = _get_menu_store(context)
    key = (query.message.chat_id, query.message.message_id)
    state = store.setdefault(key, {"mode": "browse", "song_id": None, "delete_mode": False})
    state["delete_mode"] = False

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(
        playlists,
        mode=state.get("mode", "browse"),
        delete_mode=False,
    )
    await _safe_edit_text(query.message, text, markup)
    await query.answer("Exited Delete Mode")


async def playlist_delete_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Delete the tapped playlist while in Delete Mode and refresh the list."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user or not query.message:
        return

    try:
        playlist_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    playlist = await get_playlist(playlist_id, user_id=user.id)
    if not playlist:
        await query.answer("Playlist already deleted.", show_alert=True)
    else:
        await delete_playlist(playlist_id, user_id=user.id)
        await query.answer(f"Deleted: {playlist['name']}")

    store = _get_menu_store(context)
    key = (query.message.chat_id, query.message.message_id)
    state = store.setdefault(key, {"mode": "browse", "song_id": None, "delete_mode": True})

    playlists = await get_user_playlists(user.id)
    text, markup = render_playlist_menu(
        playlists,
        mode=state.get("mode", "browse"),
        delete_mode=True,
    )
    await _safe_edit_text(query.message, text, markup)


async def library_noop_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Acknowledge taps on non-interactive Page X/Y buttons."""
    if update.callback_query:
        await update.callback_query.answer()
