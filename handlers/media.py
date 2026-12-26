"""Handlers for send-or-cache audio delivery, link downloads, and video extraction."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import socket
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlparse

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Message,
    MessageId,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from config import DOWNLOAD_DIR, STORAGE_CHANNEL_ID
from database import (
    get_song,
    increment_stat,
    is_favorite,
    register_user,
    record_user_activity,
    update_song_file_id,
    update_song_storage,
    upsert_song,
)
from services.ffmpeg_service import extract_audio
from services.ytdlp_service import (
    _safe_song_id,
    download_audio,
    extract_track_info,
    format_duration,
)

logger = logging.getLogger(__name__)

MAX_TELEGRAM_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_VIDEO_DURATION_SECONDS = 900  # 15 minutes
MAX_TELEGRAM_AUDIO_BYTES = 50 * 1024 * 1024
URL_REGEX = re.compile(r"(?i)(https?://\S+|www\.\S+)")
_SAFE_EXT_RE = re.compile(r"\.[a-zA-Z0-9]{1,8}")


def _is_public_ip(ip_str: str) -> bool:
    """Return True only for globally routable public IP addresses."""
    addr = ipaddress.ip_address(ip_str)
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _is_safe_public_url(url: str) -> bool:
    """Reject non-HTTP(S) schemes and URLs targeting local/private/metadata IPs."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname == "localhost" or hostname.endswith(".local"):
        return False

    # Direct IP literal check
    try:
        return _is_public_ip(hostname)
    except ValueError:
        pass

    # Resolve hostname to ensure it doesn't point to private/loopback/metadata space
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False

    if not infos:
        return False

    return all(_is_public_ip(info[4][0]) for info in infos)


def build_audio_keyboard(
    song_id: str,
    favorited: bool = False,
    telegraph_url: str | None = None,
) -> InlineKeyboardMarkup:
    """Return the 3 inline buttons shown under every audio message."""
    fav_label = "♥ Favorited" if favorited else "♡ Favorite"
    lyrics_button = (
        InlineKeyboardButton("♫ Lyrics", url=telegraph_url)
        if telegraph_url
        else InlineKeyboardButton("♫ Lyrics", callback_data=f"lyrics:{song_id}")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(fav_label, callback_data=f"fav:{song_id}"),
                InlineKeyboardButton("＋ Playlist", callback_data=f"pl_add:{song_id}"),
            ],
            [
                lyrics_button,
            ],
        ]
    )


def build_extracted_audio_keyboard(
    song_id: str,
    favorited: bool = False,
) -> InlineKeyboardMarkup:
    """Return the 2 inline buttons shown under extracted video audio."""
    fav_label = "♥ Favorited" if favorited else "♡ Favorite"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(fav_label, callback_data=f"fav:{song_id}"),
                InlineKeyboardButton("＋ Playlist", callback_data=f"pl_add:{song_id}"),
            ]
        ]
    )


def extract_url_from_message(message: Message) -> str | None:
    """Extract the first URL from message entities or plain text."""
    text = message.text or ""
    if message.entities:
        for entity in message.entities:
            if entity.type == "text_link" and entity.url:
                return entity.url
            if entity.type == "url":
                extracted = text[entity.offset : entity.offset + entity.length].strip()
                if extracted:
                    return (
                        extracted
                        if extracted.startswith(("http://", "https://"))
                        else f"https://{extracted}"
                    )

    match = URL_REGEX.search(text)
    if match:
        extracted = match.group(1).strip()
        return (
            extracted
            if extracted.startswith(("http://", "https://"))
            else f"https://{extracted}"
        )
    return None


async def _safe_delete(message: Message | None) -> None:
    if not message:
        return
    try:
        await message.delete()
    except BadRequest:
        pass


PROGRESS_EDIT_INTERVAL = 1.2


def _progress_bar(percent: float, width: int = 10) -> str:
    """Render a compact unicode progress bar."""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def format_transfer_status(
    label: str,
    done_bytes: int,
    total_bytes: int,
    speed_bps: float = 0.0,
    eta_seconds: float | None = None,
) -> str:
    """Build a minimal download/upload progress message showing only the loading bar."""
    safe_label = html.escape(label)
    if total_bytes > 0:
        percent = (done_bytes / total_bytes) * 100.0
        bar = _progress_bar(percent)
        return f"<b>{safe_label}</b>\n<code>[{bar}] {percent:.0f}%</code>"
    return f"<b>{safe_label}</b>"


async def _safe_edit_progress(message: Message, text: str) -> None:
    """Edit a progress status message without failing on rate limits or duplicates."""
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML)
    except (BadRequest, RetryAfter):
        pass


class _ProgressTracker:
    """Throttles progress edits from sync worker threads or async readers."""

    def __init__(self, status_msg: Message, loop: asyncio.AbstractEventLoop) -> None:
        self._status_msg = status_msg
        self._loop = loop
        self._last_edit = 0.0
        self._last_stage = ""
        self._closed = False
        self._tasks: set[asyncio.Task[Any]] = set()

    def _schedule(self, text: str) -> None:
        if self._closed:
            return
        task = self._loop.create_task(_safe_edit_progress(self._status_msg, text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def update_from_thread(self, payload: dict[str, Any]) -> None:
        """Schedule a throttled download/convert progress update from a worker thread."""
        if self._closed:
            return
        stage = payload.get("stage", "downloading")
        now = time.monotonic()
        if stage == self._last_stage and (now - self._last_edit) < PROGRESS_EDIT_INTERVAL:
            return
        self._last_stage = stage
        self._last_edit = now

        if stage == "converting":
            text = "Converting to MP3..."
        else:
            text = format_transfer_status(
                label="Downloading audio...",
                done_bytes=int(payload.get("downloaded") or 0),
                total_bytes=int(payload.get("total") or 0),
                speed_bps=float(payload.get("speed") or 0.0),
                eta_seconds=payload.get("eta"),
            )

        self._loop.call_soon_threadsafe(self._schedule, text)

    def update_upload(self, done_bytes: int, total_bytes: int, started_at: float) -> None:
        """Schedule a throttled upload progress update."""
        if self._closed:
            return
        now = time.monotonic()
        force = total_bytes > 0 and done_bytes >= total_bytes
        if not force and (now - self._last_edit) < PROGRESS_EDIT_INTERVAL:
            return
        self._last_stage = "uploading"
        self._last_edit = now

        elapsed = max(0.001, now - started_at)
        speed = done_bytes / elapsed
        eta = (total_bytes - done_bytes) / speed if total_bytes > done_bytes and speed > 0 else 0.0
        text = format_transfer_status(
            label="Uploading audio...",
            done_bytes=done_bytes,
            total_bytes=total_bytes,
            speed_bps=speed,
            eta_seconds=eta,
        )
        self._schedule(text)

    async def flush(self) -> None:
        """Wait for any queued progress edits to finish before final edits/delete."""
        await asyncio.sleep(0)
        self._closed = True
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            self._tasks.clear()

    def reset_for_upload(self) -> None:
        """Re-open throttling window before starting upload progress."""
        self._closed = False
        self._last_edit = 0.0
        self._last_stage = "uploading"


class _ProgressFileReader:
    """File-like wrapper that reports upload progress as chunks are read."""

    def __init__(
        self,
        stream: BinaryIO,
        total_bytes: int,
        on_progress: Callable[[int, int, float], None],
    ) -> None:
        self._stream = stream
        self._total = total_bytes
        self._on_progress = on_progress
        self._read_bytes = 0
        self._started_at = time.monotonic()
        self.name = getattr(stream, "name", "audio.mp3")

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if chunk:
            self._read_bytes += len(chunk)
            self._on_progress(self._read_bytes, self._total, self._started_at)
        return chunk

    def seek(self, offset: int, whence: int = 0) -> int:
        pos = self._stream.seek(offset, whence)
        self._read_bytes = pos
        return pos

    def tell(self) -> int:
        return self._stream.tell()

    def __len__(self) -> int:
        return self._total


def _resolve_bot(message: Message, bot: Bot | None) -> Bot | None:
    if bot is not None:
        return bot
    get_bot = getattr(message, "get_bot", None)
    if callable(get_bot):
        return get_bot()
    return None


async def _send_cached_audio(
    message: Message,
    user_id: int,
    song: dict[str, Any],
    bot: Bot | None = None,
) -> Message | MessageId | None:
    """Send a cached song from the storage channel (or fallback file_id)."""
    favorited = await is_favorite(user_id, song["song_id"])
    markup = build_audio_keyboard(
        song["song_id"],
        favorited=favorited,
        telegraph_url=song.get("telegraph_url"),
    )

    tg_bot = _resolve_bot(message, bot)
    channel_msg_id = song.get("channel_message_id")

    # 1. Preferred: copy from dedicated storage channel (no "Forwarded from" tag)
    if STORAGE_CHANNEL_ID is not None and channel_msg_id and tg_bot is not None:
        try:
            return await tg_bot.copy_message(
                chat_id=message.chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=int(channel_msg_id),
                caption="",
                reply_markup=markup,
            )
        except BadRequest as exc:
            logger.warning(
                "Storage channel copy failed for %s (msg %s): %s; trying file_id fallback.",
                song["song_id"],
                channel_msg_id,
                exc,
            )

    # 2. Fallback: cached Telegram file_id (and lazily archive to storage channel)
    file_id = song.get("file_id")
    if not file_id:
        return None

    if STORAGE_CHANNEL_ID is not None and not channel_msg_id and tg_bot is not None:
        try:
            archived = await tg_bot.send_audio(
                chat_id=STORAGE_CHANNEL_ID,
                audio=file_id,
                title=song.get("title") or None,
                performer=song.get("artist") or None,
                duration=int(song.get("duration") or 0) or None,
            )
            await update_song_storage(song["song_id"], archived.message_id, file_id)
            return await tg_bot.copy_message(
                chat_id=message.chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=archived.message_id,
                caption="",
                reply_markup=markup,
            )
        except TelegramError as exc:
            logger.warning(
                "Could not archive cached song %s to storage channel %s: %s",
                song["song_id"],
                STORAGE_CHANNEL_ID,
                exc,
            )

    try:
        return await message.reply_audio(
            audio=file_id,
            title=song.get("title") or None,
            performer=song.get("artist") or None,
            duration=int(song.get("duration") or 0) or None,
            reply_markup=markup,
        )
    except BadRequest as exc:
        logger.warning(
            "Cached file_id failed for %s (%s); will re-download.",
            song["song_id"],
            exc,
        )
        return None


async def send_or_cache_track(
    message: Message,
    user_id: int,
    song_id: str | None = None,
    url: str | None = None,
    track_hint: dict[str, Any] | None = None,
    bot: Bot | None = None,
) -> Message | MessageId | None:
    """Send a song from storage channel/cache, or download, archive, send, and clean up."""
    await register_user(user_id)

    status_msg: Message | None = None
    audio_path: Path | None = None
    target_url = url or (track_hint.get("url") if track_hint else None)
    tg_bot = _resolve_bot(message, bot)

    try:
        # 1. Check cache immediately when song_id is already known (e.g., search pick)
        if song_id:
            cached = await get_song(song_id)
            if cached and (cached.get("channel_message_id") or cached.get("file_id")):
                sent = await _send_cached_audio(message, user_id, cached, bot=tg_bot)
                if sent:
                    await increment_stat("successful_requests")
                    return sent

        # 2. For pasted URLs without a known song_id, resolve metadata to check cache first
        if not song_id and target_url:
            status_msg = await message.reply_text("Fetching track info...")
            info = await extract_track_info(target_url)
            song_id = info["song_id"]
            target_url = info.get("url") or target_url

            cached = await get_song(song_id)
            if cached and (cached.get("channel_message_id") or cached.get("file_id")):
                sent = await _send_cached_audio(message, user_id, cached, bot=tg_bot)
                if sent:
                    await increment_stat("successful_requests")
                    await _safe_delete(status_msg)
                    return sent

        if not target_url:
            if status_msg:
                await status_msg.edit_text("No downloadable URL found for this track.")
            else:
                await message.reply_text("No downloadable URL found for this track.")
            return None

        # 3. Download and convert via yt-dlp + FFmpeg (with live progress stats)
        if status_msg:
            await status_msg.edit_text("Downloading audio...")
        else:
            status_msg = await message.reply_text("Downloading audio...")

        loop = asyncio.get_running_loop()
        tracker = _ProgressTracker(status_msg, loop)
        try:
            audio_path, info = await download_audio(
                target_url,
                output_dir=DOWNLOAD_DIR,
                progress_callback=tracker.update_from_thread,
            )
        finally:
            await tracker.flush()
        song_id = info["song_id"]

        file_size = audio_path.stat().st_size
        if file_size > MAX_TELEGRAM_AUDIO_BYTES:
            size_mb = file_size / (1024 * 1024)
            await status_msg.edit_text(
                f"Audio file is too large for Telegram ({size_mb:.1f} MB; max 50 MB)."
            )
            return None

        # 4. Save metadata to SQLite and send audio (with live upload stats)
        await upsert_song(
            song_id=song_id,
            title=info["title"],
            artist=info["artist"],
            duration=info["duration"],
            views=info["views"],
            likes=info["likes"],
        )

        saved = await get_song(song_id)
        favorited = await is_favorite(user_id, song_id)
        markup = build_audio_keyboard(
            song_id,
            favorited=favorited,
            telegraph_url=saved.get("telegraph_url") if saved else None,
        )

        await _safe_edit_progress(
            status_msg,
            format_transfer_status(
                label="Uploading audio...",
                done_bytes=0,
                total_bytes=file_size,
            ),
        )
        tracker.reset_for_upload()
        sent: Message | MessageId | None = None
        try:
            with audio_path.open("rb") as raw_audio:
                reader = _ProgressFileReader(raw_audio, file_size, tracker.update_upload)
                audio_input = InputFile(
                    reader,
                    filename=audio_path.name,
                    read_file_handle=False,
                )

                # Prefer saving to the dedicated storage channel first, then copying to user
                if STORAGE_CHANNEL_ID is not None and tg_bot is not None:
                    try:
                        channel_msg = await tg_bot.send_audio(
                            chat_id=STORAGE_CHANNEL_ID,
                            audio=audio_input,
                            title=info["title"],
                            performer=info["artist"],
                            duration=info["duration"] or None,
                        )
                        stored_file_id = (
                            channel_msg.audio.file_id if channel_msg.audio else None
                        )
                        await update_song_storage(
                            song_id,
                            channel_msg.message_id,
                            stored_file_id,
                        )
                        sent = await tg_bot.copy_message(
                            chat_id=message.chat_id,
                            from_chat_id=STORAGE_CHANNEL_ID,
                            message_id=channel_msg.message_id,
                            caption="",
                            reply_markup=markup,
                        )
                    except TelegramError as exc:
                        logger.warning(
                            "Storage channel upload failed for %s (%s); sending directly.",
                            STORAGE_CHANNEL_ID,
                            exc,
                        )
                        raw_audio.seek(0)
                        reader = _ProgressFileReader(
                            raw_audio, file_size, tracker.update_upload
                        )
                        audio_input = InputFile(
                            reader,
                            filename=audio_path.name,
                            read_file_handle=False,
                        )

                if sent is None:
                    sent = await message.reply_audio(
                        audio=audio_input,
                        title=info["title"],
                        performer=info["artist"],
                        duration=info["duration"] or None,
                        reply_markup=markup,
                    )
                    if getattr(sent, "audio", None) and sent.audio.file_id:
                        await update_song_file_id(song_id, sent.audio.file_id)
        finally:
            await tracker.flush()

        await _safe_delete(status_msg)
        await increment_stat("successful_requests")
        return sent

    except Exception:
        logger.exception("Failed to send or cache track (song_id=%s, url=%s)", song_id, target_url)
        await increment_stat("failed_requests")
        error_text = (
            "Failed to download this track. Please check the link and try again."
        )
        if status_msg:
            try:
                await status_msg.edit_text(error_text)
            except BadRequest:
                await message.reply_text(error_text)
        else:
            await message.reply_text(error_text)
        return None

    finally:
        if audio_path is not None:
            audio_path.unlink(missing_ok=True)


async def link_download_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Download and send audio from any pasted yt-dlp-supported URL."""
    message = update.message
    user = update.effective_user
    if not message or not user:
        return

    url = extract_url_from_message(message)
    if not url:
        return

    if not await asyncio.to_thread(_is_safe_public_url, url):
        await message.reply_text("Invalid or unsupported URL.")
        return

    await record_user_activity(user.id)
    await increment_stat("link_requests")

    await send_or_cache_track(
        message=message,
        user_id=user.id,
        url=url,
        bot=context.bot,
    )


async def video_audio_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Extract audio (.m4a stream copy or .mp3 fallback) from incoming videos."""
    message = update.message
    user = update.effective_user
    if not message or not user:
        return

    media_obj = message.video or message.document
    if not media_obj:
        return

    file_size = getattr(media_obj, "file_size", None) or 0
    if file_size > MAX_TELEGRAM_DOWNLOAD_BYTES:
        size_mb = file_size / (1024 * 1024)
        await message.reply_text(
            f"Video is too large ({size_mb:.1f} MB). Maximum allowed size is 20 MB."
        )
        return

    duration = int(getattr(media_obj, "duration", None) or 0)
    if duration > MAX_VIDEO_DURATION_SECONDS:
        await message.reply_text(
            f"Video is too long ({format_duration(duration)}). "
            "Maximum allowed length is 15 minutes."
        )
        return

    await register_user(user.id)
    await record_user_activity(user.id)
    await increment_stat("video_requests")

    status_msg = await message.reply_text("Extracting audio...")

    raw_name = getattr(media_obj, "file_name", None) or ""
    raw_suffix = Path(raw_name).suffix if raw_name else ""
    suffix = raw_suffix if _SAFE_EXT_RE.fullmatch(raw_suffix) else ".mp4"
    title = Path(raw_name).stem.strip() if raw_name else "Extracted Audio"
    if not title:
        title = "Extracted Audio"
    artist = "Extracted Audio"

    song_id = _safe_song_id(f"vid_{media_obj.file_unique_id}", media_obj.file_id)
    prefix = uuid.uuid4().hex[:8]
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    video_path = DOWNLOAD_DIR / f"{prefix}_input{suffix}"
    output_base = DOWNLOAD_DIR / f"{prefix}_output"
    audio_path: Path | None = None

    try:
        # Stream video straight to disk in downloads/ (never into memory)
        tg_file = await context.bot.get_file(media_obj.file_id)
        await tg_file.download_to_drive(custom_path=video_path)

        audio_path = await extract_audio(video_path, output_base)

        out_size = audio_path.stat().st_size
        if out_size > MAX_TELEGRAM_AUDIO_BYTES:
            out_mb = out_size / (1024 * 1024)
            await status_msg.edit_text(
                f"Extracted audio is too large for Telegram ({out_mb:.1f} MB; max 50 MB)."
            )
            return

        await upsert_song(
            song_id=song_id,
            title=title,
            artist=artist,
            duration=duration,
        )

        favorited = await is_favorite(user.id, song_id)
        markup = build_extracted_audio_keyboard(song_id, favorited=favorited)

        # Stream audio straight from disk instead of loading the full file into RAM
        with audio_path.open("rb") as audio_file:
            audio_input = InputFile(
                audio_file,
                filename=f"{title}{audio_path.suffix}",
                read_file_handle=False,
            )
            sent = await message.reply_audio(
                audio=audio_input,
                title=title,
                performer=artist,
                duration=duration or None,
                reply_markup=markup,
            )

        if sent.audio and sent.audio.file_id:
            await update_song_file_id(song_id, sent.audio.file_id)

        await _safe_delete(status_msg)
        await increment_stat("successful_requests")

    except Exception:
        logger.exception("Failed to extract audio from video (song_id=%s)", song_id)
        await increment_stat("failed_requests")
        error_text = (
            "Failed to extract audio from this video. "
            "Make sure it contains an audio track."
        )
        try:
            await status_msg.edit_text(error_text)
        except BadRequest:
            await message.reply_text(error_text)

    finally:
        video_path.unlink(missing_ok=True)
        if audio_path is not None:
            audio_path.unlink(missing_ok=True)
        output_base.with_suffix(".m4a").unlink(missing_ok=True)
        output_base.with_suffix(".mp3").unlink(missing_ok=True)
