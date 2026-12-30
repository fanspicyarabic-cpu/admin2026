"""Standalone aiogram v3 utility for adding a Subscribe inline URL button
to existing Telegram channel archive messages without modifying message text.

Features:
- Uses ``edit_message_reply_markup`` ONLY (never calls ``edit_message_text`` or
  ``edit_message_caption``).
- Preserves any existing inline keyboard rows and avoids duplicate URLs.
- Validates the subscribe URL strictly (must start with ``https://t.me/``).
- Compares current vs. desired ``reply_markup`` before sending.
- Treats ``message is not modified`` as ``unchanged`` (never logged as an error).
- Separates counters clearly: ``added``, ``unchanged``,
  ``restricted_or_missing``, and ``failed``.
- Automatic ``TelegramRetryAfter`` (FloodWait) backoff + configurable delay.
- Logs actual errors only to ``edit_errors.log`` (UTF-8).
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urlparse

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

DEFAULT_SUBSCRIBE_LABEL = "اشترك في القناة"
DEFAULT_DELAY_SECONDS = 0.8
DEFAULT_MAX_RETRIES = 3
DEFAULT_ERROR_LOG_PATH = "edit_errors.log"
PROGRESS_INTERVAL = 20

_SUB_URL_RE = re.compile(r"^https://t\.me/[A-Za-z0-9_+/\-?&=.]+$")

logger = logging.getLogger(__name__)
_file_error_logger = logging.getLogger("edit_errors")


def _get_error_logger(log_path: str = DEFAULT_ERROR_LOG_PATH) -> logging.Logger:
    """Attach a UTF-8 file handler for ``edit_errors.log`` once."""
    if not _file_error_logger.handlers:
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        )
        _file_error_logger.addHandler(handler)
        _file_error_logger.setLevel(logging.ERROR)
        _file_error_logger.propagate = False
    return _file_error_logger


def _log_real_error(
    channel_id: str,
    message_id: int,
    method: str,
    button_url: str,
    stage: str,
    error_detail: str,
) -> None:
    """Log actual errors only (never ``unchanged`` / not modified) to file & console."""
    entry = (
        f"subrange | channel={channel_id} | msg_id={message_id} | "
        f"method={method} | btn_url={button_url} | stage={stage} | error={error_detail}"
    )
    logger.warning("%s", entry)
    _get_error_logger().error("%s", entry)


def validate_subscribe_url(raw_url: str) -> str | None:
    """Validate that ``raw_url`` starts strictly with ``https://t.me/``."""
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return None
    if not candidate.startswith("https://t.me/"):
        return None
    parsed = urlparse(candidate)
    if parsed.scheme != "https" or parsed.netloc.lower() != "t.me":
        return None
    if not parsed.path or parsed.path == "/":
        return None
    if not _SUB_URL_RE.match(candidate):
        return None
    return candidate


def _normalize_url(url: str | None) -> str:
    """Normalize URL for duplicate/equality comparisons."""
    return (url or "").strip().rstrip("/").lower()


def _markup_signature(
    markup: InlineKeyboardMarkup | None,
) -> list[list[tuple[str, str, str | None]]]:
    """Build a comparable snapshot of an ``InlineKeyboardMarkup``."""
    if markup is None or not getattr(markup, "inline_keyboard", None):
        return []
    return [
        [
            (
                (btn.text or "").strip(),
                _normalize_url(btn.url),
                btn.callback_data,
            )
            for btn in row
        ]
        for row in markup.inline_keyboard
    ]


def merge_subscribe_button(
    existing_markup: InlineKeyboardMarkup | None,
    *,
    label: str,
    url: str,
) -> tuple[InlineKeyboardMarkup, bool]:
    """Append a subscribe URL button row while preserving existing rows.

    Returns:
        ``(target_markup, needs_update)`` where ``needs_update`` is ``False``
        when the exact subscribe URL button is already present (even if other
        buttons exist in previous rows).
    """
    clean_label = label.strip() or DEFAULT_SUBSCRIBE_LABEL
    target_url_norm = _normalize_url(url)

    rows: list[list[InlineKeyboardButton]] = []
    if existing_markup is not None and getattr(existing_markup, "inline_keyboard", None):
        for row in existing_markup.inline_keyboard:
            copied_row: list[InlineKeyboardButton] = []
            for btn in row:
                if _normalize_url(btn.url) == target_url_norm:
                    # Already contains this subscribe link -> preserve as-is.
                    return existing_markup, False
                copied_row.append(btn.model_copy(deep=True))
            if copied_row:
                rows.append(copied_row)

    rows.append([InlineKeyboardButton(text=clean_label, url=url)])
    merged = InlineKeyboardMarkup(inline_keyboard=rows)
    needs_update = _markup_signature(existing_markup) != _markup_signature(merged)
    return merged, needs_update


def _is_not_modified(detail: str) -> bool:
    """Return True for Telegram 'message is not modified' responses."""
    low = detail.lower()
    return "message is not modified" in low or "message_not_modified" in low


def _is_restricted_or_missing(detail: str) -> bool:
    """Return True when Telegram rejects editing due to missing/restricted/ownership limits."""
    low = detail.lower()
    return any(
        token in low
        for token in (
            "message to edit not found",
            "message_to_edit_not_found",
            "message to forward not found",
            "message_to_forward_not_found",
            "message_id_invalid",
            "message not found",
            "message can't be edited",
            "can't edit",
            "not enough rights",
            "have no rights",
            "chat not found",
            "forbidden",
            "message_edit_time_expired",
            "reply markup",
            "reply_markup",
            "media_group",
        )
    )


async def _call_with_retry(
    factory: Callable[[], Awaitable[object]],
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> object:
    """Run an async Telegram call with safe ``TelegramRetryAfter`` backoff."""
    attempt = 0
    while True:
        try:
            return await factory()
        except TelegramRetryAfter as exc:
            if attempt >= max_retries:
                raise
            attempt += 1
            wait_seconds = max(1, int(exc.retry_after) + 1)
            logger.warning(
                "FloodWait/RetryAfter (attempt %d/%d): sleeping %ss",
                attempt,
                max_retries,
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)


@dataclass
class SubscribeRangeStats:
    """Counters for adding a subscribe button across an archive message range."""

    total: int = 0
    processed: int = 0
    added: int = 0
    unchanged: int = 0
    restricted_or_missing: int = 0
    failed: int = 0
    stopped_reason: str = ""


def render_subscribe_range_summary(
    *,
    channel_id: str,
    start_id: int,
    end_id: int,
    subscribe_url: str,
    stats: SubscribeRangeStats,
    finished: bool = True,
) -> str:
    """Format a concise Arabic/English status summary for the range job."""
    title = (
        "✅ <b>اكتملت إضافة زر الاشتراك | Done</b>"
        if finished
        else "⏳ <b>جارٍ إضافة زر الاشتراك... | Running...</b>"
    )
    if stats.stopped_reason and finished:
        title = "⚠️ <b>توقفت العملية | Stopped</b>"
    lines = [
        title,
        "",
        f"• <b>القناة:</b> <code>{html.escape(channel_id)}</code>",
        f"• <b>النطاق:</b> <code>{start_id}</code> → <code>{end_id}</code> ({stats.processed}/{stats.total})",
        f"• <b>الرابط:</b> <code>{html.escape(subscribe_url)}</code>",
        f"• <b>added (تمت الإضافة/التحديث):</b> {stats.added}",
        f"• <b>unchanged (مطابق مسبقاً):</b> {stats.unchanged}",
        f"• <b>restricted_or_missing (محذوف/غير مملوك/مقيد):</b> {stats.restricted_or_missing}",
        f"• <b>failed (أخطاء غير متوقعة):</b> {stats.failed}",
    ]
    if stats.failed or stats.restricted_or_missing:
        lines.append(
            f"<i>تم حفظ تفاصيل الأخطاء الفعلية في <code>{DEFAULT_ERROR_LOG_PATH}</code></i>"
        )
    if stats.stopped_reason:
        lines.append(f"\n<b>السبب:</b> {html.escape(stats.stopped_reason)}")
    return "\n".join(lines)


async def apply_subscribe_button_range(
    *,
    bot: Bot,
    admin_chat_id: int,
    channel_id: str,
    start_id: int,
    end_id: int,
    subscribe_label: str,
    subscribe_url: str,
    status_message: Message | None = None,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> SubscribeRangeStats:
    """Attach/preserve a Subscribe inline URL button on ``start_id..end_id``.

    Uses ``edit_message_reply_markup`` ONLY — never edits message text or caption.
    """
    validated_url = validate_subscribe_url(subscribe_url)
    if validated_url is None:
        raise ValueError(
            "Invalid subscribe URL: must start with https://t.me/"
        )

    safe_delay = max(0.0, float(delay_seconds))
    stats = SubscribeRangeStats(total=end_id - start_id + 1)

    for idx, msg_id in enumerate(range(start_id, end_id + 1), start=1):
        stats.processed = idx
        temp_msg: Message | None = None
        existing_markup: InlineKeyboardMarkup | None = None

        # Step 1: Silently inspect current reply_markup via temporary forward.
        try:
            temp_msg = await _call_with_retry(
                lambda mid=msg_id: bot.forward_message(
                    chat_id=admin_chat_id,
                    from_chat_id=channel_id,
                    message_id=mid,
                    disable_notification=True,
                ),
                max_retries=max_retries,
            )  # type: ignore[assignment]
            if temp_msg is not None:
                existing_markup = temp_msg.reply_markup
        except TelegramForbiddenError as exc:
            detail = str(exc)
            stats.restricted_or_missing += 1
            _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_forbidden", detail)
            stats.stopped_reason = (
                "البوت لا يملك صلاحية الوصول إلى القناة (تأكد من إضافته كمشرف)."
            )
            break
        except TelegramNotFound as exc:
            stats.restricted_or_missing += 1
            _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_not_found", str(exc))
        except TelegramBadRequest as exc:
            detail = exc.message or str(exc)
            if _is_restricted_or_missing(detail):
                stats.restricted_or_missing += 1
                _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_restricted", detail)
            elif "protected content" in detail.lower() or "can't be forwarded" in detail.lower():
                stats.restricted_or_missing += 1
                _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_protected", detail)
                stats.stopped_reason = "القناة تمنع إعادة التوجيه (Protected Content)."
                break
            else:
                stats.failed += 1
                _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_bad_request", detail)
        except Exception as exc:
            stats.failed += 1
            _log_real_error(channel_id, msg_id, "forward_message", validated_url, "inspect_exception", repr(exc))
        finally:
            if temp_msg is not None:
                try:
                    await bot.delete_message(
                        chat_id=admin_chat_id,
                        message_id=temp_msg.message_id,
                    )
                except Exception:
                    pass

        if temp_msg is None:
            if idx < stats.total and safe_delay > 0:
                await asyncio.sleep(safe_delay)
            continue

        # Step 2: Compare existing vs. desired markup BEFORE sending any edit.
        target_markup, needs_update = merge_subscribe_button(
            existing_markup,
            label=subscribe_label,
            url=validated_url,
        )
        if not needs_update:
            stats.unchanged += 1
        else:
            # Step 3: Call edit_message_reply_markup ONLY.
            try:
                await _call_with_retry(
                    lambda mid=msg_id, markup=target_markup: bot.edit_message_reply_markup(
                        chat_id=channel_id,
                        message_id=mid,
                        reply_markup=markup,
                    ),
                    max_retries=max_retries,
                )
                stats.added += 1
            except TelegramForbiddenError as exc:
                stats.restricted_or_missing += 1
                _log_real_error(channel_id, msg_id, "edit_message_reply_markup", validated_url, "edit_markup_forbidden", str(exc))
            except TelegramNotFound as exc:
                stats.restricted_or_missing += 1
                _log_real_error(channel_id, msg_id, "edit_message_reply_markup", validated_url, "edit_markup_not_found", str(exc))
            except TelegramBadRequest as exc:
                detail = exc.message or str(exc)
                if _is_not_modified(detail):
                    # Treated cleanly as unchanged (NOT logged to edit_errors.log).
                    stats.unchanged += 1
                elif _is_restricted_or_missing(detail):
                    stats.restricted_or_missing += 1
                    _log_real_error(channel_id, msg_id, "edit_message_reply_markup", validated_url, "edit_markup_restricted", detail)
                else:
                    stats.failed += 1
                    _log_real_error(channel_id, msg_id, "edit_message_reply_markup", validated_url, "edit_markup_bad_request", detail)
            except Exception as exc:
                stats.failed += 1
                _log_real_error(channel_id, msg_id, "edit_message_reply_markup", validated_url, "edit_markup_exception", repr(exc))

        if status_message is not None and (
            stats.total >= PROGRESS_INTERVAL and idx % PROGRESS_INTERVAL == 0
        ):
            try:
                await status_message.edit_text(
                    render_subscribe_range_summary(
                        channel_id=channel_id,
                        start_id=start_id,
                        end_id=end_id,
                        subscribe_url=validated_url,
                        stats=stats,
                        finished=False,
                    )
                )
            except TelegramBadRequest:
                pass

        if idx < stats.total and safe_delay > 0:
            await asyncio.sleep(safe_delay)

    return stats
