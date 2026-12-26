"""Handlers for song search queries, pagination, and track selection."""

from __future__ import annotations

import html
import logging
import math
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import BTN_FAVORITES, BTN_HELP, BTN_PLAYLISTS
from database import increment_stat, record_user_activity
from handlers.library import consume_pending_playlist_name
from handlers.media import send_or_cache_track
from services.ytdlp_service import format_duration, search_tracks

logger = logging.getLogger(__name__)

MAX_RESULTS = 30
SEARCH_PAGE_SIZE = 5
SEARCH_BUTTONS_PER_ROW = 5
PAGE_SIZE = 10
BUTTONS_PER_ROW = 5
MAX_MESSAGE_LEN = 4096
MENU_BUTTONS = {BTN_HELP, BTN_FAVORITES, BTN_PLAYLISTS}

USER_DATA_RESULTS = "search_results"
USER_DATA_QUERY = "search_query"
USER_DATA_PAGE = "search_page"


_FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:ft\.?|feat\.?|featuring)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_FEAT_INLINE_RE = re.compile(
    r"\s+(?:ft\.?|feat\.?|featuring)\b[^(\[]*",
    re.IGNORECASE,
)
_TAG_NOISE_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:official\s*(?:music\s*)?video|official\s*audio|music\s*video|"
    r"lyric(?:s)?\s*video|lyrics?|audio|hd|4k|hq|visualizer|mv|"
    r"remastered(?:\s*\d{4})?|explicit|clean|live|extended|radio\s*edit|"
    r"slowed\s*(?:&|and|\+)?\s*reverb|original\s*mix)"
    r"[\)\]]",
    re.IGNORECASE,
)


def _clean_library_text(text: str) -> str:
    """Strip ft./feat. credits and common video tags for Favorites/Playlists."""
    original = (text or "").strip()
    cleaned = _FEAT_BRACKET_RE.sub("", original)
    cleaned = _TAG_NOISE_RE.sub("", cleaned)
    cleaned = _FEAT_INLINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—")
    return cleaned or original


_MULTI_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:,|;|\||·|\s&\s|\s/\s|\s\+\s|\sx\s|\sand\s)\s*",
    re.IGNORECASE,
)


def _primary_artist(artist: str) -> str:
    """Return only the first/primary artist name with ft./tags stripped."""
    cleaned = _clean_library_text(artist)
    parts = [p.strip() for p in _MULTI_ARTIST_SPLIT_RE.split(cleaned) if p.strip()]
    return parts[0] if parts else (cleaned or "Unknown Artist")


def _truncate(text: str, max_len: int = 70) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


_PROMO_BRACKET_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:hd|hq|4k|8k|1080p|720p|full\s*hd|copyright\s*free|no\s*copyright|"
    r"free\s*(?:download|dl)|mp3|explicit|clean|prod\.?\s*(?:by\s*)?[^\)\]]+|"
    r"new\s*song(?:\s*\d{4})?|out\s*now|download|full\s*song)"
    r"[\)\]]",
    re.IGNORECASE,
)
_TRAILING_PROMO_RE = re.compile(
    r"\s*[\|•]\s*(?:out\s*now|subscribe|free\s*download|download\s*link|link\s*in\s*desc\w*).*$",
    re.IGNORECASE,
)
_HASHTAG_RE = re.compile(r"(?:\s+#\w+)+\s*$")
_DUP_WORD_RE = re.compile(r"\b(\w+)(\s+\1\b)+", re.IGNORECASE)


def _clean_search_title(title: str, artist: str) -> str:
    """Compact search title without removing useful tags (Official Video, Remix, etc.)."""
    original = (title or "").strip()
    cleaned = original

    # Remove redundant leading artist prefix if already displayed separately
    clean_artist = (artist or "").strip()
    if clean_artist and clean_artist.lower() not in {"unknown", "unknown artist"}:
        prefix_re = re.compile(
            rf"^{re.escape(clean_artist)}\s*[-–—:|]\s*",
            re.IGNORECASE,
        )
        cleaned = prefix_re.sub("", cleaned)

    cleaned = _PROMO_BRACKET_RE.sub("", cleaned)
    cleaned = _TRAILING_PROMO_RE.sub("", cleaned)
    cleaned = _HASHTAG_RE.sub("", cleaned)
    cleaned = _DUP_WORD_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—:|")
    return cleaned or original


def _build_compact_search_text(
    query_text: str,
    page_items: list[dict[str, Any]],
    start: int,
    total: int,
    line_max_len: int = 72,
    artist_max_len: int = 24,
) -> str:
    end = start + len(page_items)
    header_lines: list[str] = []
    if query_text:
        safe_query = html.escape(_truncate(query_text, 100))
        header_lines.append(f"🔍 <b>{safe_query}</b>")
    header_lines.append(f"Results {start + 1}–{end} of {total}")
    header = "\n".join(header_lines)

    lines: list[str] = []
    for offset, track in enumerate(page_items):
        num = start + offset + 1
        raw_artist = str(track.get("artist") or "Unknown Artist").strip()
        artist = _truncate(raw_artist, artist_max_len)
        raw_title = _clean_search_title(str(track.get("title") or "Untitled"), raw_artist)

        duration = int(track.get("duration") or 0)
        suffix = f" · {format_duration(duration)}" if duration > 0 else ""
        prefix_len = len(f"{num}. {artist} — ")
        title_budget = max(15, line_max_len - prefix_len - len(suffix))
        title = _truncate(raw_title, title_budget)

        line = f"<b>{num}. {html.escape(artist)}</b> — <i>{html.escape(title)}</i>{suffix}"
        lines.append(line)

    return f"{header}\n\n" + "\n\n".join(lines)


def render_search_catalog_page(
    results: list[dict[str, Any]],
    page: int,
    query: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Render a compact 5-result single-line search page."""
    total = len(results)
    total_pages = max(1, math.ceil(total / SEARCH_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))

    start = page * SEARCH_PAGE_SIZE
    page_items = results[start : start + SEARCH_PAGE_SIZE]

    line_limit, artist_limit = 72, 24
    text = _build_compact_search_text(
        query, page_items, start, total, line_limit, artist_limit
    )
    while len(text) > MAX_MESSAGE_LEN and line_limit > 35:
        line_limit -= 10
        artist_limit = max(15, artist_limit - 4)
        text = _build_compact_search_text(
            query, page_items, start, total, line_limit, artist_limit
        )

    number_buttons = [
        InlineKeyboardButton(
            str(start + idx + 1),
            callback_data=f"search_pick:{start + idx}",
        )
        for idx in range(len(page_items))
    ]
    keyboard: list[list[InlineKeyboardButton]] = [
        number_buttons[i : i + SEARCH_BUTTONS_PER_ROW]
        for i in range(0, len(number_buttons), SEARCH_BUTTONS_PER_ROW)
    ]
    prev_data = f"search_page:{page - 1}" if page > 0 else "search_noop"
    next_data = f"search_page:{page + 1}" if page < total_pages - 1 else "search_noop"
    keyboard.append(
        [
            InlineKeyboardButton("← Prev", callback_data=prev_data),
            InlineKeyboardButton(
                f"Page {page + 1}/{total_pages}",
                callback_data="search_noop",
            ),
            InlineKeyboardButton("Next →", callback_data=next_data),
        ]
    )

    return text, InlineKeyboardMarkup(keyboard)


def render_search_page(
    results: list[dict[str, Any]],
    page: int,
    *,
    pick_prefix: str = "search_pick",
    page_prefix: str = "search_page",
    noop_data: str = "search_noop",
    header: str | None = None,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    clean_names: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the message text and inline keyboard for a single search/list page."""
    total_pages = max(1, math.ceil(len(results) / PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))

    start = page * PAGE_SIZE
    page_items = results[start : start + PAGE_SIZE]

    lines: list[str] = []
    if header:
        lines.append(f"<b>{html.escape(header)}</b>")
        lines.append("")
    for idx, track in enumerate(page_items, start=1):
        artist = track.get("artist") or "Unknown Artist"
        title = track.get("title") or "Untitled"
        if clean_names:
            artist = _primary_artist(artist)
            title = _clean_library_text(title)
        title = _truncate(title)
        lines.append(
            f"<b>{idx}. {html.escape(artist)}</b> — <i>{html.escape(title)}</i>"
        )

    text = "\n".join(lines)

    # Numbered selection buttons: 2 rows of 5 (1–5, 6–10) matching current page
    number_buttons = [
        InlineKeyboardButton(
            str(idx + 1),
            callback_data=f"{pick_prefix}:{start + idx}",
        )
        for idx in range(len(page_items))
    ]
    keyboard: list[list[InlineKeyboardButton]] = [
        number_buttons[i : i + BUTTONS_PER_ROW]
        for i in range(0, len(number_buttons), BUTTONS_PER_ROW)
    ]

    # Always show ← Prev, Page X/Y, and Next → (inactive buttons use noop_data)
    prev_data = f"{page_prefix}:{page - 1}" if page > 0 else noop_data
    next_data = f"{page_prefix}:{page + 1}" if page < total_pages - 1 else noop_data
    nav_row = [
        InlineKeyboardButton("← Prev", callback_data=prev_data),
        InlineKeyboardButton(f"Page {page + 1}/{total_pages}", callback_data=noop_data),
        InlineKeyboardButton("Next →", callback_data=next_data),
    ]
    keyboard.append(nav_row)

    if extra_rows:
        keyboard.extend(extra_rows)

    return text, InlineKeyboardMarkup(keyboard)


async def search_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle plain-text messages as yt-dlp song searches (or playlist name input)."""
    message = update.message
    if not message or not message.text:
        return

    if await consume_pending_playlist_name(update, context):
        return

    query = message.text.strip()
    if not query or query in MENU_BUTTONS:
        return

    user = update.effective_user
    if user:
        await record_user_activity(user.id)
    await increment_stat("search_requests")

    status_msg = await message.reply_text(
        f"Searching for <i>{html.escape(query)}</i>...",
        parse_mode=ParseMode.HTML,
    )

    try:
        results = await search_tracks(query, limit=MAX_RESULTS)
    except Exception:
        logger.exception("Search failed for query: %s", query)
        await status_msg.edit_text("Search failed. Please try again.")
        return

    if not results:
        await status_msg.edit_text("No songs found for your query.")
        return

    context.user_data[USER_DATA_RESULTS] = results
    context.user_data[USER_DATA_QUERY] = query
    context.user_data[USER_DATA_PAGE] = 0

    text, markup = render_search_catalog_page(results, page=0, query=query)
    await status_msg.edit_text(
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def search_page_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Switch search result pages in place using results stored in user_data."""
    query = update.callback_query
    if not query or not query.data:
        return

    results: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_RESULTS)
    if not results:
        await query.answer(
            "Search results expired. Please search again.",
            show_alert=True,
        )
        return

    try:
        target_page = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    total_pages = max(1, math.ceil(len(results) / SEARCH_PAGE_SIZE))
    target_page = max(0, min(target_page, total_pages - 1))
    context.user_data[USER_DATA_PAGE] = target_page

    search_query = str(context.user_data.get(USER_DATA_QUERY) or "")
    text, markup = render_search_catalog_page(
        results,
        page=target_page,
        query=search_query,
    )
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise

    await query.answer()


async def search_pick_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Send the selected search result using the send-or-cache helper."""
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    results: list[dict[str, Any]] | None = context.user_data.get(USER_DATA_RESULTS)
    if not results:
        await query.answer(
            "Search results expired. Please search again.",
            show_alert=True,
        )
        return

    try:
        index = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    if not (0 <= index < len(results)):
        await query.answer("Invalid selection.", show_alert=True)
        return

    track = results[index]
    await query.answer(f"Fetching: {track['title']}")
    await record_user_activity(user.id)

    if query.message:
        await send_or_cache_track(
            message=query.message,
            user_id=user.id,
            song_id=track["song_id"],
            url=track["url"],
            track_hint=track,
            bot=context.bot,
        )


async def search_noop_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Acknowledge taps on the non-interactive Page X/Y indicator."""
    if update.callback_query:
        await update.callback_query.answer()
