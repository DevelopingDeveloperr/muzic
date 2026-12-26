"""Admin-only /broadcast workflow with cursor pagination, persistence, and retry."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, ApplicationHandlerStop, ContextTypes

from config import ADMIN_IDS
from database import (
    count_users,
    create_broadcast,
    delete_broadcast_failures,
    fetch_retryable_failures_batch,
    fetch_users_batch,
    get_active_broadcast,
    get_broadcast,
    get_failure_breakdown,
    record_broadcast_failures,
    update_broadcast_progress,
)

logger = logging.getLogger(__name__)

DRAFT_KEY = "broadcast_draft"
BATCH_SIZE = 50
RETRY_BATCH_SIZE = 25
SEND_CONCURRENCY = 5
PER_SEND_DELAY = 0.05
PROGRESS_EDIT_INTERVAL = 3.0
MAX_BUTTONS = 6
MAX_BUTTON_TEXT_LEN = 32
MAX_BUTTON_URL_LEN = 2048

_broadcast_lock = asyncio.Lock()
_active_task: asyncio.Task[None] | None = None


def is_admin(user_id: int | None) -> bool:
    """Return True only if user_id is explicitly listed in ADMIN_IDS."""
    return user_id is not None and user_id in ADMIN_IDS


def _is_valid_button_url(url: str) -> bool:
    """Validate button URL scheme, length, and block local/private hosts."""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_BUTTON_URL_LEN:
        return False

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False

    host = (parsed.hostname or "").strip().lower()
    if not host or "." not in host and host != "localhost":
        return False
    if host == "localhost" or host.endswith(".local"):
        return False

    try:
        addr = ipaddress.ip_address(host)
        return not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    except ValueError:
        return True


def _build_custom_rows(buttons: list[dict[str, str]]) -> list[list[InlineKeyboardButton]]:
    """Build custom URL button rows (2 per row for compact mobile layout)."""
    btn_objs = [
        InlineKeyboardButton(btn["text"], url=btn["url"])
        for btn in buttons
    ]
    return [btn_objs[i : i + 2] for i in range(0, len(btn_objs), 2)]


def _build_custom_markup(buttons: list[dict[str, str]]) -> InlineKeyboardMarkup | None:
    rows = _build_custom_rows(buttons)
    return InlineKeyboardMarkup(rows) if rows else None


def _build_preview_markup(buttons: list[dict[str, str]]) -> InlineKeyboardMarkup:
    rows = _build_custom_rows(buttons)
    rows.append([InlineKeyboardButton("＋ Add Inline Button", callback_data="bc:add_btn")])
    rows.append(
        [
            InlineKeyboardButton("🚀 Send Broadcast", callback_data="bc:confirm"),
            InlineKeyboardButton("✖ Cancel", callback_data="bc:cancel"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _progress_bar(percent: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def _format_progress_text(
    *,
    title: str,
    total_users: int,
    sent_count: int,
    failed_count: int,
    breakdown: dict[str, int] | None = None,
) -> str:
    processed = sent_count + failed_count
    remaining = max(0, total_users - processed)
    percent = (processed / total_users * 100.0) if total_users > 0 else 100.0
    bar = _progress_bar(percent)

    fail_line = f"Failed: <b>{failed_count}</b>"
    if breakdown and failed_count > 0:
        parts: list[str] = []
        if breakdown.get("blocked"):
            parts.append(f"{breakdown['blocked']} blocked")
        if breakdown.get("deactivated"):
            parts.append(f"{breakdown['deactivated']} deactivated")
        if breakdown.get("retryable"):
            parts.append(f"{breakdown['retryable']} retryable")
        if parts:
            fail_line += f" ({', '.join(parts)})"

    return (
        f"<b>{html.escape(title)}</b>\n"
        f"<code>[{bar}] {percent:.0f}%</code>\n\n"
        f"Total users: <b>{total_users}</b>\n"
        f"Successfully sent: <b>{sent_count}</b>\n"
        f"{fail_line}\n"
        f"Remaining: <b>{remaining}</b>"
    )


def _build_summary_markup(broadcast_id: int, retryable_count: int) -> InlineKeyboardMarkup | None:
    if retryable_count <= 0:
        return None
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"↻ Retry Failed ({retryable_count})",
                    callback_data=f"bc:retry:{broadcast_id}",
                )
            ]
        ]
    )


async def _safe_edit(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except (BadRequest, RetryAfter):
        pass


def _is_supported_post(message: Message) -> bool:
    return bool(
        message.text
        or message.photo
        or message.video
        or message.audio
        or message.document
        or message.forward_origin
    )


def _classify_error(exc: TelegramError) -> tuple[str, bool]:
    """Return (error_code, retryable) for a Telegram delivery exception."""
    msg = str(exc).lower()
    if isinstance(exc, Forbidden):
        if "deactivated" in msg:
            return "deactivated", False
        if "blocked" in msg:
            return "blocked", False
        return "forbidden", False
    if isinstance(exc, BadRequest):
        if "deactivated" in msg:
            return "deactivated", False
        if "chat not found" in msg:
            return "chat_not_found", False
        return "bad_request", False
    if isinstance(exc, (RetryAfter, TimedOut, NetworkError)):
        return "transient", True
    return "error", True


async def _copy_to_user(
    bot: Any,
    *,
    target_user_id: int,
    source_chat_id: int,
    source_message_id: int,
    reply_markup: InlineKeyboardMarkup | None,
) -> tuple[bool, str, bool]:
    """Copy the broadcast post to one user. Returns (ok, error_code, retryable)."""
    for attempt in range(2):
        try:
            await bot.copy_message(
                chat_id=target_user_id,
                from_chat_id=source_chat_id,
                message_id=source_message_id,
                reply_markup=reply_markup,
            )
            return True, "", False
        except RetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
                continue
            return False, "rate_limited", True
        except TelegramError as exc:
            code, retryable = _classify_error(exc)
            return False, code, retryable
    return False, "rate_limited", True


async def _send_batch_concurrently(
    bot: Any,
    user_ids: list[int],
    *,
    source_chat_id: int,
    source_message_id: int,
    reply_markup: InlineKeyboardMarkup | None,
) -> tuple[list[int], list[tuple[int, str, bool]]]:
    """Deliver to a small batch of users with bounded concurrency & pacing."""
    sem = asyncio.Semaphore(SEND_CONCURRENCY)
    succeeded: list[int] = []
    failed: list[tuple[int, str, bool]] = []

    async def _worker(uid: int) -> None:
        async with sem:
            ok, code, retryable = await _copy_to_user(
                bot,
                target_user_id=uid,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
                reply_markup=reply_markup,
            )
            if ok:
                succeeded.append(uid)
            else:
                failed.append((uid, code, retryable))
            if PER_SEND_DELAY > 0:
                await asyncio.sleep(PER_SEND_DELAY)

    await asyncio.gather(*(_worker(uid) for uid in user_ids))
    return succeeded, failed


# ---------------------------------------------------------------------------
# Background broadcast runner & recovery
# ---------------------------------------------------------------------------


async def _run_broadcast_task(bot: Any, broadcast_id: int) -> None:
    """Execute or resume a persisted broadcast campaign using cursor pagination."""
    global _active_task
    try:
        async with _broadcast_lock:
            record = await get_broadcast(broadcast_id)
            if not record or record["status"] != "running":
                return

            source_chat_id = int(record["source_chat_id"])
            source_message_id = int(record["source_message_id"])
            buttons = json.loads(record["buttons_json"] or "[]")
            reply_markup = _build_custom_markup(buttons)

            total_users = int(record["total_users"])
            sent_count = int(record["sent_count"])
            failed_count = int(record["failed_count"])
            last_user_id = int(record["last_user_id"])
            progress_chat_id = record.get("progress_chat_id")
            progress_message_id = record.get("progress_message_id")
            last_edit = 0.0

            while True:
                # Re-check cancellation between batches
                latest = await get_broadcast(broadcast_id)
                if not latest or latest["status"] != "running":
                    logger.info("Broadcast #%d stopped (status=%s).", broadcast_id, latest["status"] if latest else "missing")
                    return

                user_batch = await fetch_users_batch(
                    after_user_id=last_user_id,
                    limit=BATCH_SIZE,
                )
                if not user_batch:
                    break

                succeeded, failures = await _send_batch_concurrently(
                    bot,
                    user_batch,
                    source_chat_id=source_chat_id,
                    source_message_id=source_message_id,
                    reply_markup=reply_markup,
                )

                sent_count += len(succeeded)
                failed_count += len(failures)
                last_user_id = user_batch[-1]

                await record_broadcast_failures(broadcast_id, failures)
                await update_broadcast_progress(
                    broadcast_id,
                    last_user_id=last_user_id,
                    sent_count=sent_count,
                    failed_count=failed_count,
                )

                now = time.monotonic()
                if (
                    progress_chat_id is not None
                    and progress_message_id is not None
                    and (now - last_edit) >= PROGRESS_EDIT_INTERVAL
                ):
                    last_edit = now
                    text = _format_progress_text(
                        title="📢 Broadcast in Progress",
                        total_users=total_users,
                        sent_count=sent_count,
                        failed_count=failed_count,
                    )
                    await _safe_edit(bot, int(progress_chat_id), int(progress_message_id), text)

            # Campaign completed
            await update_broadcast_progress(
                broadcast_id,
                last_user_id=last_user_id,
                sent_count=sent_count,
                failed_count=failed_count,
                status="completed",
            )

            breakdown = await get_failure_breakdown(broadcast_id)
            summary = _format_progress_text(
                title="📢 Broadcast Complete",
                total_users=total_users,
                sent_count=sent_count,
                failed_count=failed_count,
                breakdown=breakdown,
            )
            markup = _build_summary_markup(broadcast_id, breakdown.get("retryable", 0))
            if progress_chat_id is not None and progress_message_id is not None:
                await _safe_edit(
                    bot,
                    int(progress_chat_id),
                    int(progress_message_id),
                    summary,
                    reply_markup=markup,
                )
            else:
                await bot.send_message(
                    chat_id=int(record["admin_id"]),
                    text=summary,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
    except asyncio.CancelledError:
        logger.info("Broadcast #%d task cancelled; progress checkpoint preserved.", broadcast_id)
        raise
    except Exception:
        logger.exception("Broadcast #%d failed unexpectedly.", broadcast_id)
    finally:
        if _active_task is asyncio.current_task():
            _active_task = None


async def _run_retry_task(
    bot: Any,
    broadcast_id: int,
    chat_id: int,
    message_id: int,
) -> None:
    """Retry only retryable failures for a completed broadcast campaign."""
    global _active_task
    try:
        async with _broadcast_lock:
            record = await get_broadcast(broadcast_id)
            if not record:
                return

            source_chat_id = int(record["source_chat_id"])
            source_message_id = int(record["source_message_id"])
            buttons = json.loads(record["buttons_json"] or "[]")
            reply_markup = _build_custom_markup(buttons)

            total_users = int(record["total_users"])
            sent_count = int(record["sent_count"])
            failed_count = int(record["failed_count"])
            cursor_uid = 0

            while True:
                batch = await fetch_retryable_failures_batch(
                    broadcast_id,
                    after_user_id=cursor_uid,
                    limit=RETRY_BATCH_SIZE,
                )
                if not batch:
                    break

                succeeded, still_failed = await _send_batch_concurrently(
                    bot,
                    batch,
                    source_chat_id=source_chat_id,
                    source_message_id=source_message_id,
                    reply_markup=reply_markup,
                )
                cursor_uid = batch[-1]

                if succeeded:
                    await delete_broadcast_failures(broadcast_id, succeeded)
                    sent_count += len(succeeded)
                    failed_count = max(0, failed_count - len(succeeded))

                if still_failed:
                    await record_broadcast_failures(broadcast_id, still_failed)

                await update_broadcast_progress(
                    broadcast_id,
                    last_user_id=int(record["last_user_id"]),
                    sent_count=sent_count,
                    failed_count=failed_count,
                )

            breakdown = await get_failure_breakdown(broadcast_id)
            summary = _format_progress_text(
                title="📢 Broadcast Retry Complete",
                total_users=total_users,
                sent_count=sent_count,
                failed_count=failed_count,
                breakdown=breakdown,
            )
            markup = _build_summary_markup(broadcast_id, breakdown.get("retryable", 0))
            await _safe_edit(bot, chat_id, message_id, summary, reply_markup=markup)
    except Exception:
        logger.exception("Broadcast retry for #%d failed unexpectedly.", broadcast_id)
    finally:
        if _active_task is asyncio.current_task():
            _active_task = None


async def notify_pending_broadcast(application: Application) -> None:
    """On startup, alert the admin if an interrupted broadcast campaign exists."""
    active = await get_active_broadcast()
    if not active:
        return

    bid = int(active["broadcast_id"])
    total = int(active["total_users"])
    sent = int(active["sent_count"])
    failed = int(active["failed_count"])
    remaining = max(0, total - (sent + failed))

    logger.warning(
        "Found interrupted broadcast #%d (sent=%d, failed=%d, remaining=%d).",
        bid,
        sent,
        failed,
        remaining,
    )

    text = (
        f"<b>📢 Interrupted Broadcast #{bid}</b>\n\n"
        f"Sent: <b>{sent}</b> · Failed: <b>{failed}</b> · Remaining: <b>{remaining}</b>\n"
        "Resume from the saved checkpoint or cancel it?"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("▶ Resume", callback_data=f"bc:resume:{bid}"),
                InlineKeyboardButton("✖ Cancel", callback_data=f"bc:abort:{bid}"),
            ]
        ]
    )
    try:
        await application.bot.send_message(
            chat_id=int(active["admin_id"]),
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    except TelegramError as exc:
        logger.warning("Could not notify admin of interrupted broadcast #%d: %s", bid, exc)


# ---------------------------------------------------------------------------
# Commands, interceptors & callbacks
# ---------------------------------------------------------------------------


async def broadcast_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Start the admin-only /broadcast workflow."""
    user = update.effective_user
    message = update.message
    if not message or not user:
        return

    if not is_admin(user.id):
        await message.reply_text("You are not authorized to use this command.")
        return

    active = await get_active_broadcast()
    if active or (_active_task is not None and not _active_task.done()):
        bid = active["broadcast_id"] if active else "?"
        await message.reply_text(
            f"A broadcast (#{bid}) is already active or pending recovery. "
            "Finish or cancel it before starting another."
        )
        return

    context.user_data.pop("awaiting_playlist_name", None)
    context.user_data[DRAFT_KEY] = {
        "state": "awaiting_post",
        "source_chat_id": None,
        "source_message_id": None,
        "preview_chat_id": None,
        "preview_message_id": None,
        "buttons": [],
    }
    await message.reply_text(
        "<b>📢 New Broadcast</b>\n"
        "Send or forward the post (text, photo, video, audio, or document).\n"
        "Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )


async def broadcast_message_interceptor(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Intercept admin input during active /broadcast draft states (group=-1)."""
    user = update.effective_user
    message = update.message
    if not user or not message or not is_admin(user.id):
        return

    draft: dict[str, Any] | None = context.user_data.get(DRAFT_KEY)
    if not draft:
        return

    state = draft.get("state")
    if state == "awaiting_post":
        if not _is_supported_post(message):
            await message.reply_text(
                "Unsupported message type. Send text, photo, video, audio, document, "
                "or a forwarded post (or /cancel)."
            )
            raise ApplicationHandlerStop

        draft["source_chat_id"] = message.chat_id
        draft["source_message_id"] = message.message_id
        draft["buttons"] = []
        draft["state"] = "preview"

        preview_markup = _build_preview_markup(draft["buttons"])
        copied = await context.bot.copy_message(
            chat_id=message.chat_id,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
            reply_markup=preview_markup,
        )
        draft["preview_chat_id"] = message.chat_id
        draft["preview_message_id"] = copied.message_id
        raise ApplicationHandlerStop

    if state == "awaiting_button_text":
        btn_text = (message.text or "").strip()
        if not btn_text or len(btn_text) > MAX_BUTTON_TEXT_LEN:
            await message.reply_text(
                f"Button text must be 1–{MAX_BUTTON_TEXT_LEN} characters. Try again or /cancel."
            )
            raise ApplicationHandlerStop

        draft["pending_button_text"] = btn_text
        draft["state"] = "awaiting_button_url"
        await message.reply_text(
            "Now send the button URL (must start with <code>https://</code> or <code>http://</code>).",
            parse_mode=ParseMode.HTML,
        )
        raise ApplicationHandlerStop

    if state == "awaiting_button_url":
        btn_url = (message.text or "").strip()
        if not _is_valid_button_url(btn_url):
            await message.reply_text(
                "Invalid URL. Send a valid public http:// or https:// URL (or /cancel)."
            )
            raise ApplicationHandlerStop

        btn_text = draft.pop("pending_button_text", "Open")
        draft["buttons"].append({"text": btn_text, "url": btn_url})
        draft["state"] = "preview"

        preview_markup = _build_preview_markup(draft["buttons"])
        p_chat = draft.get("preview_chat_id")
        p_msg = draft.get("preview_message_id")
        if p_chat is not None and p_msg is not None:
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=p_chat,
                    message_id=p_msg,
                    reply_markup=preview_markup,
                )
            except BadRequest:
                copied = await context.bot.copy_message(
                    chat_id=message.chat_id,
                    from_chat_id=draft["source_chat_id"],
                    message_id=draft["source_message_id"],
                    reply_markup=preview_markup,
                )
                draft["preview_chat_id"] = message.chat_id
                draft["preview_message_id"] = copied.message_id

        await message.reply_text(
            f"Added button: <b>{html.escape(btn_text)}</b>",
            parse_mode=ParseMode.HTML,
        )
        raise ApplicationHandlerStop


async def broadcast_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handle all admin-only broadcast inline callbacks (pattern: ^bc:)."""
    global _active_task
    query = update.callback_query
    user = update.effective_user
    if not query or not query.data or not user:
        return

    if not is_admin(user.id):
        await query.answer("Unauthorized.", show_alert=True)
        return

    action = query.data
    draft: dict[str, Any] | None = context.user_data.get(DRAFT_KEY)

    if action == "bc:cancel":
        context.user_data.pop(DRAFT_KEY, None)
        await query.answer("Broadcast cancelled.")
        if query.message:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            await query.message.reply_text("Broadcast cancelled.")
        return

    if action == "bc:add_btn":
        if not draft or draft.get("source_message_id") is None:
            await query.answer("Draft expired. Send /broadcast again.", show_alert=True)
            return
        if len(draft.get("buttons", [])) >= MAX_BUTTONS:
            await query.answer(f"Maximum {MAX_BUTTONS} buttons allowed.", show_alert=True)
            return
        draft["state"] = "awaiting_button_text"
        await query.answer()
        if query.message:
            await query.message.reply_text(
                f"Send the button text (max {MAX_BUTTON_TEXT_LEN} characters), or /cancel."
            )
        return

    if action == "bc:back":
        if not draft or draft.get("source_message_id") is None:
            await query.answer("Draft expired. Send /broadcast again.", show_alert=True)
            return
        draft["state"] = "preview"
        await query.answer()
        if query.message:
            try:
                await query.message.delete()
            except BadRequest:
                pass
        return

    if action == "bc:confirm":
        if not draft or draft.get("source_message_id") is None:
            await query.answer("Draft expired. Send /broadcast again.", show_alert=True)
            return
        active = await get_active_broadcast()
        if active or (_active_task is not None and not _active_task.done()):
            await query.answer("Another broadcast is already active.", show_alert=True)
            return

        total_users = await count_users()
        if total_users == 0:
            await query.answer("No registered users to send to.", show_alert=True)
            return

        btn_count = len(draft.get("buttons", []))
        draft["state"] = "confirming"
        draft["expected_total"] = total_users
        text = (
            "<b>🚀 Confirm Broadcast</b>\n\n"
            f"Total registered users: <b>{total_users}</b>\n"
            f"Recipients: <b>{total_users}</b>\n"
            f"Inline buttons: <b>{btn_count}</b>\n\n"
            "Send this post to everyone?"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Confirm & Send", callback_data="bc:send"),
                    InlineKeyboardButton("← Back", callback_data="bc:back"),
                ],
                [InlineKeyboardButton("✖ Cancel", callback_data="bc:cancel")],
            ]
        )
        await query.answer()
        if query.message:
            await query.message.reply_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        return

    if action == "bc:send":
        if not draft or draft.get("source_message_id") is None:
            await query.answer("Draft expired. Send /broadcast again.", show_alert=True)
            return
        if _broadcast_lock.locked() or (_active_task is not None and not _active_task.done()):
            await query.answer("A broadcast is already running.", show_alert=True)
            return
        active = await get_active_broadcast()
        if active:
            await query.answer(
                f"Broadcast #{active['broadcast_id']} is still active.",
                show_alert=True,
            )
            return

        total_users = await count_users()
        if total_users == 0:
            await query.answer("No registered users to send to.", show_alert=True)
            return

        buttons_json = json.dumps(draft.get("buttons", []))
        broadcast_id = await create_broadcast(
            admin_id=user.id,
            source_chat_id=int(draft["source_chat_id"]),
            source_message_id=int(draft["source_message_id"]),
            buttons_json=buttons_json,
            total_users=total_users,
        )
        context.user_data.pop(DRAFT_KEY, None)

        await query.answer("Broadcast started!")
        progress_text = _format_progress_text(
            title="📢 Broadcast in Progress",
            total_users=total_users,
            sent_count=0,
            failed_count=0,
        )
        if query.message:
            progress_msg = await query.message.edit_text(
                text=progress_text,
                parse_mode=ParseMode.HTML,
            )
            await update_broadcast_progress(
                broadcast_id,
                last_user_id=0,
                sent_count=0,
                failed_count=0,
                progress_chat_id=progress_msg.chat_id,
                progress_message_id=progress_msg.message_id,
            )

        _active_task = asyncio.create_task(
            _run_broadcast_task(context.bot, broadcast_id)
        )
        return

    if action.startswith("bc:resume:"):
        try:
            bid = int(action.split(":", 2)[2])
        except ValueError:
            await query.answer()
            return
        if _active_task is not None and not _active_task.done():
            await query.answer("Broadcast is already running.", show_alert=True)
            return
        record = await get_broadcast(bid)
        if not record or record["status"] != "running":
            await query.answer("Broadcast is no longer pending.", show_alert=True)
            return
        await query.answer("Resuming broadcast...")
        if query.message:
            await query.message.edit_text(
                f"<b>📢 Resuming Broadcast #{bid}...</b>",
                parse_mode=ParseMode.HTML,
            )
            await update_broadcast_progress(
                bid,
                last_user_id=int(record["last_user_id"]),
                sent_count=int(record["sent_count"]),
                failed_count=int(record["failed_count"]),
                progress_chat_id=query.message.chat_id,
                progress_message_id=query.message.message_id,
            )
        _active_task = asyncio.create_task(_run_broadcast_task(context.bot, bid))
        return

    if action.startswith("bc:abort:"):
        try:
            bid = int(action.split(":", 2)[2])
        except ValueError:
            await query.answer()
            return
        record = await get_broadcast(bid)
        if not record:
            await query.answer("Broadcast not found.", show_alert=True)
            return
        await update_broadcast_progress(
            bid,
            last_user_id=int(record["last_user_id"]),
            sent_count=int(record["sent_count"]),
            failed_count=int(record["failed_count"]),
            status="cancelled",
        )
        await query.answer("Broadcast cancelled.")
        if query.message:
            await query.message.edit_text(
                f"<b>✖ Broadcast #{bid} cancelled.</b>",
                parse_mode=ParseMode.HTML,
            )
        return

    if action.startswith("bc:retry:"):
        try:
            bid = int(action.split(":", 2)[2])
        except ValueError:
            await query.answer()
            return
        if _active_task is not None and not _active_task.done():
            await query.answer("Another broadcast task is running.", show_alert=True)
            return
        record = await get_broadcast(bid)
        if not record:
            await query.answer("Broadcast not found.", show_alert=True)
            return
        await query.answer("Retrying failed deliveries...")
        if query.message:
            await query.message.edit_text(
                f"<b>↻ Retrying failed deliveries for Broadcast #{bid}...</b>",
                parse_mode=ParseMode.HTML,
            )
            _active_task = asyncio.create_task(
                _run_retry_task(
                    context.bot,
                    bid,
                    query.message.chat_id,
                    query.message.message_id,
                )
            )
        return
